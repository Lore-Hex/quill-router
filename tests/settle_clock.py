"""One day for a whole test.

A settle puts a key's spend in the window of the day, week and month it is
made in, and one that finds a window over rolls it, which takes a step more.
When the day ended while a test ran, its settle took that step, or its check
read the next day's empty window, and the test failed: some test each night.
"""

from __future__ import annotations

import datetime as dt
import types

import pytest

from trusted_router import spend_windows


def stay_in_today(patch: pytest.MonkeyPatch) -> None:
    """The clock that every spend window is read by (spend_windows.utcnow) runs
    as ever, and stops at the end of the day it is in now."""
    source = spend_windows.dt
    last = source.datetime.now(dt.UTC).replace(hour=23, minute=59, second=59, microsecond=999_999)

    class OneDay(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:  # type: ignore[override]
            return min(source.datetime.now(dt.UTC), last).astimezone(tz)

    patch.setattr(spend_windows, "dt", types.SimpleNamespace(**{**vars(dt), "datetime": OneDay}))


def unless_it_is_set(patch: pytest.MonkeyPatch) -> None:
    """A fixture that came first may have set the clock: it stays as it is."""
    if spend_windows.dt is dt:
        stay_in_today(patch)


@pytest.fixture(autouse=True)
def one_settle_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test's, by conftest.py; one that sets that clock has its own."""
    unless_it_is_set(monkeypatch)
