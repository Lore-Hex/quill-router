"""Settle tests keep the whole test in one day.

A settle puts a key's spend in the window of the day, week and month it is
made in, and one that finds a window over rolls it, which takes a step more.
When the day ended while a test ran, a settle took that step and the test
failed, each night for the runs of that second. The fixture stops the clock
that the settle takes its windows from. Import it into a test module to use it
for each of the module's tests.
"""

from __future__ import annotations

import pytest

from trusted_router import storage_gcp_authorize


@pytest.fixture(autouse=True)
def one_settle_day(monkeypatch: pytest.MonkeyPatch) -> None:
    now = storage_gcp_authorize.utcnow()
    monkeypatch.setattr(storage_gcp_authorize, "utcnow", lambda: now)
