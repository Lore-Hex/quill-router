"""What tests/reaper_scan_trace.py takes back, and what it leaves."""
from __future__ import annotations

import pytest

from tests.reaper_scan_trace import CURRENT_SCAN, FROZEN_SCAN, normalize_reaper_scan_trace

OPTIONS = {"params": {"limit": 200}, "param_types": {"limit": "INT64"}}


def test_todays_scan_is_taken_back_with_its_parameters() -> None:
    other = ("_FakeTransaction", "batch_update", ([(CURRENT_SCAN, {}, {})],), {})
    trace = [("_FakeSnapshot", "execute_sql", (CURRENT_SCAN, "more"), OPTIONS), other]
    assert normalize_reaper_scan_trace(trace) == (
        [("_FakeSnapshot", "execute_sql", (FROZEN_SCAN, "more"), OPTIONS), other], 1)


@pytest.mark.parametrize("sql", [
    FROZEN_SCAN,
    CURRENT_SCAN.replace("@{FORCE_INDEX=tr_reservation_by_expiry}", ""),
    CURRENT_SCAN.replace("AND a.lease_id IS NOT NULL", ""),
    CURRENT_SCAN.replace("ORDER BY expires_at, reservation_id ", ""),
    CURRENT_SCAN.replace("'pending', 'dead'", "'pending'"),
    CURRENT_SCAN + " ",
])
def test_any_other_statement_is_left(sql: str) -> None:
    trace = [("_FakeSnapshot", "execute_sql", (sql,), OPTIONS)]
    assert normalize_reaper_scan_trace(trace) == (trace, 0)
