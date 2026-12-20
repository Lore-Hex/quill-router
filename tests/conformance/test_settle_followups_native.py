"""The follow-ups' claims on the Spanner emulator, with the DDL that the deploy
scripts run (docs/design/fast-admission-terminals.md, section 4.5)."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from google.cloud.spanner_v1 import KeySet

from tests import settle_followup_cases as cases
from tests.conformance.spanner_emulator import emulator_store
from tests.settle_followup_cases import Table
from trusted_router.config import Settings
from trusted_router.services import settle_followup_drain
from trusted_router.services.auto_refill import AutoRefillOutcome
from trusted_router.services.settle_followup_drain import drain_settle_followups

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

