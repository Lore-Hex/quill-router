"""The follow-ups' claims on the Spanner emulator, with the DDL that the deploy
scripts run (docs/design/fast-admission-terminals.md, section 4.5)."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from google.cloud.spanner_v1 import KeySet, param_types
from google.cloud.spanner_v1.types import ExecuteSqlRequest

from tests import settle_followup_cases as cases
from tests.conformance.spanner_ddl import DDL
from tests.conformance.spanner_emulator import emulator_store
from tests.settle_followup_cases import EPOCH, NOW, TODAY, TOMORROW, Table
from trusted_router import storage_gcp_settle_followups as followups
from trusted_router.config import Settings
from trusted_router.services import settle_followup_drain
from trusted_router.services.auto_refill import AutoRefillOutcome
from trusted_router.services.settle_followup_drain import drain_settle_followups
from trusted_router.storage_gcp_settle_followups import Due, Key

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")


# CI's lane picks its tests by this name.
@pytest.fixture(params=["spanner-emulator"])
def table(request: pytest.FixtureRequest, native_emulator_resources: tuple[Any, str]) -> Any:
    with emulator_store(native_emulator_resources[1]) as store:
        def emptied(transaction: Any) -> None:
            transaction.delete("tr_settle_followup", KeySet(all_=True))

        # A claim takes whatever is due.
        store._database.run_in_transaction(emptied)
        yield Table(store._database, f"ws-{uuid4().hex}", uuid4().hex)


@pytest.mark.parametrize("case", cases.CASES, ids=lambda case: case.__name__)
def test_the_claims_hold_on_spanner(table: Table, case: Callable[[Table], None]) -> None:
    case(table)


def test_due_shards_matches_schema() -> None:
    """Hold DUE_SHARDS to the schema's due_shard expression and to _DUE_SQL."""
    pattern = (
        r"due_shard\s+INT64\s+NOT\s+NULL\s+AS\s*\(\s*"
        r"MOD\(\s*MOD\(\s*FARM_FINGERPRINT\(CONCAT\(workspace_id,\s*'#',\s*key_hash\)\),\s*(\d+)\s*\)\s*"
        r"\+\s*(\d+),\s*(\d+)\s*\)\s*\)\s+STORED"
    )
    root = Path(__file__).resolve().parents[2]
    schema_sql = (root / "fastpath" / "schema" / "fastpath.sql").read_text()
    schema_match = re.search(pattern, schema_sql)
    assert schema_match is not None
    assert {int(value) for value in schema_match.groups()} == {followups.DUE_SHARDS}

    (followup_ddl,) = [stmt for stmt in DDL if stmt.startswith("CREATE TABLE tr_settle_followup ")]
    migration_match = re.search(pattern, followup_ddl)
    assert migration_match is not None
    assert {int(value) for value in migration_match.groups()} == {followups.DUE_SHARDS}

    # The shard count is written once and interpolated into _DUE_SQL.
    assert followups.__file__ is not None
    source = Path(followups.__file__).read_text()
    assert f"DUE_SHARDS = {followups.DUE_SHARDS}" in source
    assert "GENERATE_ARRAY(0, {DUE_SHARDS - 1})" in source
    assert f"GENERATE_ARRAY(0, {followups.DUE_SHARDS - 1})" in followups._DUE_SQL


def test_due_sql_seeks_each_shard_by_due_at(table: Table) -> None:
    """Plan _DUE_SQL on the emulator and hold its seek structure.

    The Spanner emulator does not emit optimizer plan nodes for QueryMode.PLAN,
    so this test confirms the emulator plans the statement with the expected
    output columns and holds the SQL text to an ordered apply join on due_shard
    with a due_at upper bound.
    """
    with table.database.snapshot() as snapshot:
        result = snapshot.execute_sql(
            followups._DUE_SQL,
            params={"now": table.now, "limit": 10},
            param_types={"now": param_types.TIMESTAMP, "limit": param_types.INT64},
            query_mode=ExecuteSqlRequest.QueryMode.PLAN,
        )
        assert list(result) == []
        assert [field.name for field in result.metadata.row_type.fields] == [
            "workspace_id", "key_hash", "spend_window", "window_start", "due_at", "since",
        ]
        # The emulator exposes no query plan; fail loudly if a future emulator starts returning one.
        plan = result.stats.query_plan if result.stats is not None else None
        assert plan is None or [node.display_name for node in plan.plan_nodes] == ["No query plan"]

    sql = " ".join(followups._DUE_SQL.split())
    assert "FROM tr_settle_followup" not in sql
    assert f"FROM UNNEST(GENERATE_ARRAY(0, {followups.DUE_SHARDS - 1})) AS shard " in sql
    assert (
        "JOIN@{JOIN_METHOD=APPLY_JOIN, FORCE_JOIN_ORDER=TRUE} "
        "tr_settle_followup@{FORCE_INDEX=tr_settle_followup_by_due} AS f "
        "ON f.due_shard = shard "
    ) in sql
    assert "f.due_shard IS NOT NULL" in sql
    assert "f.due_at IS NOT NULL" in sql
    assert "f.due_at <= @now" in sql


def test_due_matches_model_across_shards_and_limits(table: Table) -> None:
    """Compare due() on the emulator against a plain Python model across all shards."""
    # These workspaces map to shards 0 through 15, verified below against due_shard.
    workspaces = (
        "ws-08", "ws-04", "ws-01", "ws-35", "ws-16", "ws-00", "ws-41", "ws-06",
        "ws-109", "ws-19", "ws-05", "ws-25", "ws-09", "ws-03", "ws-11", "ws-02",
    )
    us = dt.timedelta(microseconds=1)
    sec = dt.timedelta(seconds=1)
    minute = dt.timedelta(minutes=1)

    def make_row(
        workspace: str,
        *,
        key_hash: str = "",
        spend_window: str = "",
        window_start: dt.datetime = EPOCH,
        due_at: dt.datetime | None,
        claimed_until: dt.datetime | None = None,
        alerted: bool = False,
    ) -> dict[str, Any]:
        return {
            "workspace_id": workspace,
            "key_hash": key_hash,
            "spend_window": spend_window,
            "window_start": window_start,
            "generation": 1,
            "due_at": due_at,
            "pending_since": due_at,
            "claim_id": "claim-id" if claimed_until is not None else None,
            "claimed_until": claimed_until,
            "refill_generation": None,
            "model": None,
            "provider": None,
            "called_at": None,
            "total": 100 if key_hash else None,
            "alerted": alerted,
        }

    # Populate every shard with due rows, ties, expired claims, active claims,
    # future retries, and finished rows.
    rows: list[dict[str, Any]] = [
        # These rows are due now and never claimed, including the exact due_at == NOW boundary.
        make_row(workspaces[0], due_at=NOW - 90 * sec),
        make_row(workspaces[1], due_at=NOW - 60 * sec),
        make_row(workspaces[2], due_at=NOW - 30 * sec),
        make_row(workspaces[3], due_at=NOW),
        # These rows tie at NOW - 45s to test primary-key ordering across shards.
        make_row(workspaces[4], due_at=NOW - 45 * sec),
        make_row(workspaces[5], due_at=NOW - 45 * sec),
        make_row(workspaces[6], due_at=NOW - 45 * sec),
        make_row(workspaces[7], due_at=NOW - 45 * sec),
        # These rows have expired claims, including a tie with shards 4 to 7,
        # an exact claimed_until == NOW boundary, and claimed_until earlier than due_at.
        make_row(workspaces[8], due_at=NOW - 500 * sec, claimed_until=NOW - 45 * sec),
        make_row(workspaces[9], due_at=NOW - 400 * sec, claimed_until=NOW - 20 * sec),
        make_row(workspaces[10], due_at=NOW - 350 * sec, claimed_until=NOW),
        make_row(workspaces[11], due_at=NOW - 25 * sec, claimed_until=NOW - 40 * sec),
        # These rows fill shards 12 to 15, with shard 15 earliest overall.
        make_row(workspaces[12], due_at=NOW - 80 * sec),
        make_row(workspaces[13], due_at=NOW - 15 * sec),
        make_row(workspaces[14], due_at=NOW - 5 * sec),
        make_row(workspaces[15], due_at=NOW - 120 * sec),
        # These key rows tie at NOW - 45s across key_hash, spend_window, and window_start.
        make_row(workspaces[0], key_hash="kh-b", spend_window="daily", window_start=TODAY, due_at=NOW - 45 * sec),
        make_row(workspaces[0], key_hash="kh-a", spend_window="weekly", window_start=TODAY, due_at=NOW - 45 * sec),
        make_row(workspaces[0], key_hash="kh-a", spend_window="daily", window_start=TOMORROW, due_at=NOW - 45 * sec),
        make_row(workspaces[0], key_hash="kh-a", spend_window="daily", window_start=TODAY, due_at=NOW - 45 * sec),
        # These rows are due later across several shards, including the +1us boundary.
        make_row(workspaces[0], key_hash="kh-future-1", spend_window="daily", window_start=TODAY, due_at=NOW + us),
        make_row(workspaces[4], key_hash="kh-future-2", spend_window="daily", window_start=TODAY, due_at=NOW + 5 * minute),
        make_row(workspaces[8], key_hash="kh-future-3", spend_window="daily", window_start=TODAY, due_at=NOW + 60 * minute),
        make_row(workspaces[15], key_hash="kh-future-4", spend_window="daily", window_start=TODAY, due_at=NOW + 5 * minute),
        # These rows are claimed until later, including the +1us boundary.
        make_row(
            workspaces[1], key_hash="kh-claimed-1", spend_window="daily", window_start=TODAY,
            due_at=NOW - 100 * sec, claimed_until=NOW + us,
        ),
        make_row(
            workspaces[5], key_hash="kh-claimed-2", spend_window="daily", window_start=TODAY,
            due_at=NOW - 200 * sec, claimed_until=NOW + 5 * minute,
        ),
        make_row(
            workspaces[12], key_hash="kh-claimed-3", spend_window="daily", window_start=TODAY,
            due_at=NOW - 150 * sec, claimed_until=NOW + 10 * minute,
        ),
        # Finished rows have no due_at and must never be returned.
        make_row(workspaces[2], key_hash="kh-done", spend_window="daily", window_start=TODAY, due_at=None),
        make_row(workspaces[3], key_hash="kh-told", spend_window="daily", window_start=TODAY, due_at=None, alerted=True),
    ]

    def insert_rows(transaction: Any) -> None:
        transaction.insert_or_update(
            "tr_settle_followup",
            followups._COLUMNS,
            [[row[col] for col in followups._COLUMNS] for row in rows],
        )

    table.database.run_in_transaction(insert_rows)

    with table.database.snapshot(multi_use=True) as snapshot:
        due_shards = {
            int(shard)
            for (shard,) in snapshot.execute_sql(
                "SELECT DISTINCT due_shard FROM tr_settle_followup "
                "WHERE due_at IS NOT NULL AND due_at <= @now",
                params={"now": NOW},
                param_types={"now": param_types.TIMESTAMP},
            )
        }
        future_shards = {
            int(shard)
            for (shard,) in snapshot.execute_sql(
                "SELECT DISTINCT due_shard FROM tr_settle_followup "
                "WHERE due_at IS NOT NULL AND due_at > @now",
                params={"now": NOW},
                param_types={"now": param_types.TIMESTAMP},
            )
        }
    assert due_shards == set(range(followups.DUE_SHARDS))
    assert len(future_shards) >= 3

    def model_due(at: dt.datetime, limit: int) -> list[Due]:
        eligible: list[tuple[dt.datetime, Key, dt.datetime]] = []
        for row in rows:
            due_at = row["due_at"]
            claimed_until = row["claimed_until"]
            if due_at is None or due_at > at:
                continue
            if claimed_until is not None and claimed_until > at:
                continue
            since = due_at if claimed_until is None or claimed_until < due_at else claimed_until
            key: Key = (row["workspace_id"], row["key_hash"], row["spend_window"], row["window_start"])
            eligible.append((since, key, due_at))
        eligible.sort(key=lambda item: (item[0], item[1]))
        return [Due(key, due_at, since, since) for since, key, due_at in eligible[:limit]]

    expected_now = model_due(NOW, len(rows))
    assert len(expected_now) == 20
    for limit in (0, 1, 2, 5, 10, len(expected_now) - 1, len(expected_now), len(expected_now) + 5):
        assert table.queue.due(limit=limit) == model_due(NOW, limit)

    # Advance the injected clock across the +1us and +5m boundaries.
    for at in (NOW + us, NOW + 5 * minute):
        table.now = at
        full = model_due(at, len(rows))
        for limit in (1, 5, len(full), len(full) + 5):
            assert table.queue.due(limit=limit) == model_due(at, limit)


def test_burst_followups_drain_through_worker_on_spanner(
    table: Table, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Python follow-up worker drains the Go burst fixture's two days on
    Spanner, makes each refill, milestone and budget check the expected number
    of times, and leaves no pending rows."""
    fixture = cases.load_burst_fixture()
    bursts = fixture["bursts"]
    assert len(bursts) == 2
    fixture_ws, fixture_key = fixture["workspace_id"], fixture["key_hash"]

    settings = Settings(environment="test", service_surface="control")
    refills: list[tuple[str, str]] = []
    milestones: list[tuple[str, str, str, str]] = []
    budgets: list[tuple[str, str, str, dt.datetime, int]] = []

    def fake_refill(workspace_id: str, *, settings: Settings, idempotency_key: str) -> AutoRefillOutcome:
        assert settings.service_surface == "control"
        refills.append((workspace_id, idempotency_key))
        return AutoRefillOutcome(fired=True, reason="charged")

    def fake_milestone(workspace_id: str, *, model: str, provider: str, occurred_at: str) -> None:
        milestones.append((workspace_id, model, provider, occurred_at))

    def fake_budget(
        *,
        api_key_hash: str,
        workspace_id: str,
        window: str,
        start: dt.datetime,
        used: int,
        settings: Settings,
        before_dispatch: Callable[[], bool],
    ) -> bool:
        assert settings.service_surface == "control"
        assert before_dispatch() is True
        budgets.append((api_key_hash, workspace_id, window, start, used))
        return (window == "daily" and used >= 1_500) or (window == "monthly" and used >= 2_500)

    monkeypatch.setattr(settle_followup_drain, "maybe_charge_after_settle", fake_refill)
    monkeypatch.setattr(settle_followup_drain, "record_successful_api_call", fake_milestone)
    monkeypatch.setattr(settle_followup_drain, "tell_of_window_total", fake_budget)

    day1_floor = dt.datetime(2026, 11, 29, tzinfo=dt.UTC)
    week1_floor = dt.datetime(2026, 11, 23, tzinfo=dt.UTC)
    month1_floor = dt.datetime(2026, 11, 1, tzinfo=dt.UTC)
    day2_floor = dt.datetime(2026, 11, 30, tzinfo=dt.UTC)
    week2_floor = dt.datetime(2026, 11, 30, tzinfo=dt.UTC)

    # Burst 1 (Sunday 2026-11-29).
    burst1_at = cases.parse_fixture_timestamp(bursts[0]["at"])
    assert burst1_at == dt.datetime(2026, 11, 29, 12, 0, tzinfo=dt.UTC)
    table.now = burst1_at
    cases.apply_burst_fixture_rows(
        table, bursts[0]["rows"], fixture_workspace=fixture_ws, fixture_key=fixture_key,
    )
    assert drain_settle_followups(settings, queue=table.queue) == {"finished": 4}
    assert drain_settle_followups(settings, queue=table.queue) == {}
    assert not table.queue.due(limit=50)
    assert refills == [(table.workspace, f"auto-refill-followup:{table.workspace}:2")]
    assert milestones == [(table.workspace, "fixture-lab/model-v1", "fixture-provider", "2026-11-29T12:00:03+00:00")]
    assert set(budgets) == {
        (table.key, table.workspace, "daily", day1_floor, 1500),
        (table.key, table.workspace, "weekly", week1_floor, 1500),
        (table.key, table.workspace, "monthly", month1_floor, 1500),
    }
    assert len(budgets) == 3
    for row in table.rows().values():
        assert [row[name] for name in cases._WORK] == cases._NONE
    daily1_row = table.row("daily", day1_floor)
    monthly_row = table.row("monthly", month1_floor)
    assert daily1_row is not None and daily1_row["alerted"] is True
    assert monthly_row is not None and monthly_row["alerted"] is False

    # Burst 2 (Monday 2026-11-30).
    burst2_at = cases.parse_fixture_timestamp(bursts[1]["at"])
    assert burst2_at == dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.UTC)
    table.now = burst2_at
    cases.apply_burst_fixture_rows(
        table, bursts[1]["rows"], fixture_workspace=fixture_ws, fixture_key=fixture_key,
    )
    assert drain_settle_followups(settings, queue=table.queue) == {"finished": 4}
    assert drain_settle_followups(settings, queue=table.queue) == {}
    assert not table.queue.due(limit=50)
    assert refills == [
        (table.workspace, f"auto-refill-followup:{table.workspace}:2"),
        (table.workspace, f"auto-refill-followup:{table.workspace}:4"),
    ]
    assert milestones == [
        (table.workspace, "fixture-lab/model-v1", "fixture-provider", "2026-11-29T12:00:03+00:00"),
        (table.workspace, "fixture-lab/model-v1", "fixture-provider", "2026-11-30T12:00:03+00:00"),
    ]
    assert len(budgets) == 6
    assert set(budgets) == {
        (table.key, table.workspace, "daily", day1_floor, 1500),
        (table.key, table.workspace, "weekly", week1_floor, 1500),
        (table.key, table.workspace, "monthly", month1_floor, 1500),
        (table.key, table.workspace, "daily", day2_floor, 1700),
        (table.key, table.workspace, "weekly", week2_floor, 1700),
        (table.key, table.workspace, "monthly", month1_floor, 3200),
    }
    persisted = table.rows()
    assert len(persisted) == 6
    for row in persisted.values():
        assert [row[name] for name in cases._WORK] == cases._NONE
    assert {
        (row["spend_window"], row["window_start"]): row["alerted"]
        for row in persisted.values()
    } == {
        ("", cases.EPOCH): False,
        ("daily", day1_floor): True,
        ("daily", day2_floor): True,
        ("weekly", week1_floor): False,
        ("weekly", week2_floor): False,
        ("monthly", month1_floor): True,
    }
