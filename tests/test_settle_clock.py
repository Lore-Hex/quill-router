"""The suite's own day (tests/settle_clock.py)."""

from __future__ import annotations

import datetime as dt
import types

import pytest

from tests import settle_clock
from trusted_router import spend_windows, storage_gcp_authorize


def test_every_test_has_it_unless_it_has_its_own_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    assert spend_windows.dt is not dt, "conftest.py no longer gives each test its day"
    own = types.SimpleNamespace(**vars(dt))
    monkeypatch.setattr(spend_windows, "dt", own)
    settle_clock.unless_it_is_set(monkeypatch)
    assert spend_windows.dt is own


def test_the_window_clock_runs_to_the_end_of_the_tests_day_and_no_further(monkeypatch: pytest.MonkeyPatch) -> None:
    last = dt.datetime(2026, 12, 31, 23, 59, 59, 999_999, tzinfo=dt.UTC)
    readings = [last - dt.timedelta(seconds=2), last - dt.timedelta(seconds=1), last, last + dt.timedelta(seconds=1)]
    left = iter(readings)

    class Read(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:  # type: ignore[override]
            return next(left).astimezone(tz)

    with monkeypatch.context() as patch:
        patch.setattr(spend_windows, "dt", types.SimpleNamespace(**{**vars(dt), "datetime": Read}))
        settle_clock.stay_in_today(patch)
        # As the settle's module reads it, whose name for it was bound long ago.
        seen = [storage_gcp_authorize.utcnow() for _ in readings[1:]]
    assert seen == [readings[1], last, last]
    assert spend_windows.window_floors(seen[-1])["monthly"] == dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
