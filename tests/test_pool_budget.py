"""The arithmetic of a Pool order booked to its key (pool_budget)."""

from __future__ import annotations

import copy
import datetime as dt
import logging
from typing import Any

import pytest

from trusted_router import pool_budget
from trusted_router.pool_budget import Counter
from trusted_router.storage_models import ApiKey

NOW = dt.datetime(2030, 3, 5, 12, 0, tzinfo=dt.UTC)


def _key(**fields: object) -> ApiKey:
    key = ApiKey(
        hash="kh",
        salt="s",
        secret_hash="sh",  # noqa: S106 - inert test fixture digest.
        lookup_hash="lh",
        name="pool",
        label="pool",
        workspace_id="ws",
        creator_user_id=None,
    )
    for name, value in fields.items():
        setattr(key, name, value)
    return key


def _row(
    shard: int, cap: int | None, *, usage: int = 0, reserved: int = 0,
    windows: dict[str, tuple[dt.datetime | None, int]] | None = None,
) -> Counter:
    return Counter(
        shard, cap, usage, 0, reserved, True,
        {w: (None, 0) for w in pool_budget.WINDOWS} | (windows or {}),
    )


DAY = dt.datetime(2030, 3, 5, tzinfo=dt.UTC)
WEEK = dt.datetime(2030, 3, 4, tzinfo=dt.UTC)
MONTH = dt.datetime(2030, 3, 1, tzinfo=dt.UTC)


def _amounts(budget: dict[str, object]) -> list[tuple[int, int]]:
    return [(part["shard"], part["amount"]) for part in budget["parts"]]  # type: ignore[attr-defined]


def test_lifetime_order_is_spread_over_shard_shares_as_usage() -> None:
    key = _key(limit_microdollars=1_000, usage_shard_count=3)
    rows = [_row(0, 400, usage=300), _row(1, 300), _row(2, 300, reserved=100)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 450, NOW)
    assert budget is not None
    assert _amounts(budget) == [(0, 100), (1, 300), (2, 50)]
    # Booked as usage; the reservations of ordinary requests are untouched.
    assert [(r.usage, r.reserved) for r in rows] == [(400, 0), (300, 0), (50, 100)]
    assert all(r.windows["daily"] == (DAY, r.usage - (300 if r.shard == 0 else 0)) for r in rows)
    assert pool_budget.part_shards(budget) == [0, 1, 2]

    # No shard is over its share: the unused 200 comes off the order's parts
    # in shard order, the lifetime counter and the windows alike.
    assert pool_budget.settle(rows, budget, 450, 250) == {0, 1}
    assert [r.usage for r in rows] == [300, 200, 50]
    assert [r.windows["daily"][1] for r in rows] == [0, 200, 50]


def test_after_a_limit_cut_the_refund_lands_on_the_shard_over_its_share() -> None:
    key = _key(limit_microdollars=1_000, usage_shard_count=2)
    rows = [_row(0, 500), _row(1, 500)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 800, NOW)
    assert budget is not None and _amounts(budget) == [(0, 500), (1, 300)]

    # The limit is cut to 600 while the order is open: the partition takes the
    # 200 deficit off the larger share (storage_gcp_counters.partition_key_limit).
    rows[0].cap, rows[1].cap = 300, 300
    pool_budget.settle(rows, budget, 800, 500)
    # Of the order's own shards, the one 200 over its share gets the 300
    # unused back first, and gains only 100: the key's 600 total less its
    # 500 spent.
    assert [r.usage for r in rows] == [200, 300]
    assert sum(max(0, r.cap - r.consumed()) for r in rows if r.cap is not None) == 100


def test_a_refund_after_a_limit_cut_stays_on_the_orders_shard() -> None:
    """Another shard over its share keeps its usage: the order's refund
    comes back where the order was booked, as an ordinary request's does
    (tests/test_pool_key_sharded.py compares the two)."""
    key = _key(limit_microdollars=1_000, usage_shard_count=2)
    rows = [_row(0, 500, usage=500), _row(1, 500)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None and _amounts(budget) == [(1, 300)]
    rows[0].cap, rows[1].cap = 300, 300  # cut to 600 (partition_key_limit)
    assert pool_budget.settle(rows, budget, 300, 0) == {1}
    assert [r.usage for r in rows] == [500, 0]


def test_an_excess_held_by_an_open_request_stays_where_it_is() -> None:
    """A shard over its share only through an open request's hold cannot give
    any of it back; the order's own shard gets its part back, exactly as it
    would if that part were an ordinary request settling below its hold."""
    key = _key(limit_microdollars=1_000, usage_shard_count=2)
    rows = [_row(0, 500, reserved=500), _row(1, 500)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None and _amounts(budget) == [(1, 300)]
    rows[0].cap, rows[1].cap = 300, 300  # cut to 600, below the 800 held
    assert pool_budget.settle(rows, budget, 300, 0) == {1}
    assert [(r.usage, r.reserved) for r in rows] == [(0, 500), (0, 0)]


def test_a_refund_after_a_reshard_comes_off_wherever_the_usage_went() -> None:
    key = _key(limit_microdollars=1_000, usage_shard_count=1)
    one = [_row(0, 1_000)]
    budget = pool_budget.reserve(key, one, "ws", "kh", 800, NOW)
    assert budget is not None and budget["shards"] == 1
    # Resharded to two: usage and the windows split between the rows.
    rows = [
        _row(0, 500, usage=400, windows={w: (one[0].windows[w][0], 400) for w in pool_budget.WINDOWS}),
        _row(1, 500, usage=400, windows={w: (one[0].windows[w][0], 400) for w in pool_budget.WINDOWS}),
    ]
    assert pool_budget.settle(rows, budget, 800, 100) == {0, 1}
    assert sum(r.usage for r in rows) == 100
    assert sum(r.windows["monthly"][1] for r in rows) == 100


def test_lifetime_order_beyond_the_key_or_the_shards_is_refused() -> None:
    key = _key(limit_microdollars=1_000, usage_shard_count=2)
    rows = [_row(0, 500, usage=400), _row(1, 500, reserved=450)]
    assert pool_budget.reserve(key, rows, "ws", "kh", 151, NOW) is None
    assert [(r.usage, r.reserved) for r in rows] == [(400, 0), (0, 450)]
    assert pool_budget.reserve(key, rows, "ws", "kh", 150, NOW) is not None

    # A shard over its share after a cut does not hide behind another's room.
    key = _key(limit_microdollars=600, usage_shard_count=2)
    rows = [_row(0, 300, usage=500), _row(1, 300)]
    assert pool_budget.reserve(key, rows, "ws", "kh", 101, NOW) is None
    assert pool_budget.reserve(key, rows, "ws", "kh", 100, NOW) is not None


def test_counters_that_do_not_match_the_key_refuse(caplog: pytest.LogCaptureFixture) -> None:
    key = _key(limit_microdollars=1_000, usage_shard_count=2)
    with caplog.at_level(logging.ERROR):
        assert pool_budget.reserve(key, [_row(0, 500)], "ws", "kh", 1, NOW) is None
        assert pool_budget.reserve(key, [_row(0, 500), _row(1, 400)], "ws", "kh", 1, NOW) is None
    assert "pool_budget.counters_mismatch" in caplog.text


def test_strict_windows_count_outstanding_reservations() -> None:
    key = _key(limit_daily_microdollars=1_000, budget_strict=True)
    rows = [_row(0, None, reserved=700)]
    assert pool_budget.reserve(key, rows, "ws", "kh", 301, NOW) is None
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None and _amounts(budget) == [(0, 300)]
    assert (rows[0].usage, rows[0].reserved, rows[0].windows["daily"]) == (300, 700, (DAY, 300))


def test_a_window_a_faster_clock_turned_keeps_its_start() -> None:
    tomorrow = DAY + dt.timedelta(days=1)
    late = dt.datetime(2030, 3, 5, 23, 30, tzinfo=dt.UTC)
    key = _key(limit_daily_microdollars=1_000)
    rows = [_row(0, None, windows={"daily": (tomorrow, 200), "weekly": (WEEK, 50)})]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, late)
    assert budget is not None
    # Booked into the newer day, and that start is what the refund matches.
    assert rows[0].windows == {
        "daily": (tomorrow, 500), "weekly": (WEEK, 350), "monthly": (MONTH, 300),
    }
    pool_budget.settle(rows, budget, 300, 100)
    assert rows[0].windows == {
        "daily": (tomorrow, 300), "weekly": (WEEK, 150), "monthly": (MONTH, 100),
    }


@pytest.mark.parametrize("start", [
    DAY + dt.timedelta(days=1),  # a day that begins twelve hours from now
    DAY + dt.timedelta(hours=1),  # not the start of any day
])
def test_a_window_start_no_clock_could_have_written_refuses_the_order(
    start: dt.datetime, caplog: pytest.LogCaptureFixture,
) -> None:
    key = _key(limit_daily_microdollars=1_000)
    rows = [_row(0, None, windows={"daily": (start, 200)})]
    with caplog.at_level(logging.ERROR):
        assert pool_budget.reserve(key, rows, "ws", "kh", 300, NOW) is None
    assert "pool_budget.window_start_unexpected" in caplog.text
    assert rows[0].windows["daily"] == (start, 200)


def test_a_window_start_between_microseconds_refuses_the_order() -> None:
    from google.api_core.datetime_helpers import DatetimeWithNanoseconds

    odd = DatetimeWithNanoseconds(2030, 3, 5, nanosecond=1, tzinfo=dt.UTC)
    assert odd == DAY  # what a comparison alone would accept
    key = _key(limit_daily_microdollars=1_000)
    rows = [_row(0, None, windows={"daily": (odd, 200)})]
    assert pool_budget.reserve(key, rows, "ws", "kh", 300, NOW) is None


@pytest.mark.parametrize("name, start", [
    ("daily", DAY + dt.timedelta(days=1)),  # a later day than the order's
    ("daily", DAY - dt.timedelta(days=1)),  # an earlier one
    ("daily", DAY + dt.timedelta(hours=1)),  # not the start of a day
    ("weekly", DAY),  # a Tuesday
    ("monthly", WEEK),  # not the first of the month
])
def test_a_marker_naming_a_period_the_order_was_not_booked_to_is_a_mismatch(
    name: str, start: dt.datetime,
) -> None:
    key = _key(limit_daily_microdollars=1_000)
    rows = [_row(0, None)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None
    budget["parts"][0]["starts"][name] = start.isoformat()
    marker = {"workspace_id": "ws", "pool_budget": budget}
    with pytest.raises(ValueError, match="Pool key hold mismatch"):
        pool_budget.pending(marker, "ws", "kh", 300, 0)


def test_settle_never_moves_a_window_start_back() -> None:
    key = _key(limit_daily_microdollars=1_000)
    rows = [_row(0, None)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None
    later = DAY + dt.timedelta(days=1)
    rows[0].windows["daily"] = (later, 40)  # the next day's usage, booked by a request
    pool_budget.settle(rows, budget, 300, 100)
    assert rows[0].windows["daily"] == (later, 40)
    assert rows[0].windows["weekly"] == (WEEK, 100)


def test_a_period_that_ended_on_the_orders_shard_takes_nothing_from_another() -> None:
    """A faster clock rolled the order's shard into the next day, which
    dropped the order's usage for its day with it. Another shard still in
    that day counts only other requests' usage, which the refund leaves."""
    key = _key(limit_daily_microdollars=1_000, usage_shard_count=2)
    rows = [_row(0, None), _row(1, None)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 500, NOW)
    assert budget is not None and pool_budget.part_shards(budget) == [0]
    later = DAY + dt.timedelta(days=1)
    rows[0].windows["daily"] = (later, 100)  # the next day's, booked by another order
    rows[1].windows["daily"] = (DAY, 500)  # this day's, another request's
    pool_budget.settle(rows, budget, 500, 0)
    assert [r.windows["daily"] for r in rows] == [(later, 100), (DAY, 500)]
    # The week has not ended on the order's shard: its part comes back there.
    assert rows[0].windows["weekly"] == (WEEK, 0)


def test_after_a_reshard_a_period_ended_on_the_orders_shard_keeps_what_moved() -> None:
    """A reshard spread the order's day over two rows; then a faster clock
    rolled the order's own row into the next day. The other row's part of
    that day cannot be told from other requests' usage, so it stays: the key
    counts too much for the rest of that day (a refusal too early, never a
    spend past its limit). The lifetime refund still comes back in full.
    Only a key whose windows are not strict can be resharded."""
    key = _key(limit_daily_microdollars=1_000, limit_microdollars=10_000)
    one = [_row(0, 10_000)]
    budget = pool_budget.reserve(key, one, "ws", "kh", 800, NOW)
    assert budget is not None and pool_budget.part_shards(budget) == [0]
    later = DAY + dt.timedelta(days=1)
    rows = [
        _row(0, 5_000, usage=400, windows={"daily": (later, 50)}),
        _row(1, 5_000, usage=400, windows={"daily": (DAY, 400)}),
    ]
    pool_budget.settle(rows, budget, 800, 0)
    assert [r.windows["daily"] for r in rows] == [(later, 50), (DAY, 400)]
    assert [r.usage for r in rows] == [0, 0]


def test_settle_logs_what_a_lost_or_short_row_cannot_take(caplog: pytest.LogCaptureFixture) -> None:
    key = _key(limit_microdollars=1_000, usage_shard_count=2)
    rows = [_row(0, 100), _row(1, 900)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None and _amounts(budget) == [(0, 100), (1, 200)]
    rows[0].usage = 30  # a repair or a reshard moved most of it
    with caplog.at_level(logging.ERROR):
        assert pool_budget.settle([rows[0]], budget, 300, 0) == {0}
    assert rows[0].usage == 0
    assert "pool_budget.refund_short key_hash=kh refund=300 left=270" in caplog.text


def test_pending_validates_the_marker() -> None:
    key = _key(limit_microdollars=1_000)
    budget = pool_budget.reserve(key, [_row(0, 1_000)], "ws", "kh", 100, NOW)
    assert budget is not None
    marker = {"workspace_id": "ws", "pool_budget": budget}
    assert pool_budget.pending(marker, "ws", "kh", 100, 40) is budget
    for args in (("ws2", "kh", 100, 40), ("ws", "other", 100, 40), ("ws", "kh", 90, 40),
                 ("ws", "kh", 100, 101), ("ws", "kh", 100, -1), ("ws", "kh", 100, 4.0)):
        with pytest.raises(ValueError):
            pool_budget.pending(marker, *args)  # type: ignore[arg-type]
    budget["actual"] = 40
    assert pool_budget.pending(marker, "ws", "kh", 100, 40) is None
    with pytest.raises(ValueError):
        pool_budget.pending(marker, "ws", "kh", 100, 41)
    budget["actual"] = 40.0
    with pytest.raises(ValueError):
        pool_budget.pending(marker, "ws", "kh", 100, 40)
    unlimited = {"workspace_id": "ws", "pool_budget": {"key": "kh", "parts": [], "booked": 0,
                                                       "at": NOW.isoformat()}}
    assert pool_budget.pending(unlimited, "ws", "kh", 100, 40) is not None
    with pytest.raises(ValueError):
        pool_budget.pending({"workspace_id": "ws", "outcome": "refused"}, "ws", "kh", 100, 0)


def _booked_marker() -> dict[str, Any]:
    """A marker as a hold writes it: 300 booked to two shards of a key."""
    key = _key(limit_microdollars=1_000, limit_daily_microdollars=1_000, usage_shard_count=2)
    budget = pool_budget.reserve(key, [_row(0, 100), _row(1, 900)], "ws", "kh", 300, NOW)
    assert budget is not None and _amounts(budget) == [(0, 100), (1, 200)]
    marker = {"workspace_id": "ws", "pool_budget": budget}
    assert pool_budget.pending(copy.deepcopy(marker), "ws", "kh", 300, 0) is not None
    return marker


@pytest.mark.parametrize("damage", [
    lambda b: b["parts"][0].update(amount="100"),
    lambda b: b["parts"][0].update(amount=0),
    lambda b: b["parts"][0].update(amount=True),
    lambda b: b["parts"][0].update(shard=-1),
    lambda b: b["parts"][0].update(shard=True),
    lambda b: b["parts"][0].update(shard=2),  # the key had two shards
    lambda b: b["parts"][0].update(shard=1),  # two parts on one shard
    lambda b: b["parts"][0].update(starts=None),
    lambda b: b["parts"][0]["starts"].update(daily="x"),
    lambda b: b["parts"][0]["starts"].update(daily=1),
    lambda b: b["parts"][0]["starts"].pop("monthly"),
    lambda b: b["parts"][0]["starts"].update(daily=DAY.replace(tzinfo=None).isoformat()),
    lambda b: b["parts"].append("part"),
    lambda b: b["parts"].append(None),
    lambda b: b.update(booked=301),
    lambda b: b.update(booked=300.0),
    lambda b: b.update(shards=0),
    lambda b: b.update(shards=pool_budget.MAX_KEY_USAGE_SHARDS + 1),
    lambda b: b.update(shards=10**18),
    lambda b: b.update(at="x"),
    lambda b: b.update(at=NOW.replace(tzinfo=None).isoformat()),
    lambda b: b.update(at=dt.datetime.max.replace(tzinfo=dt.UTC).isoformat()),
    lambda b: b.pop("at"),
    lambda b: b.update(parts=[]),  # a booking whose parts were lost
])
def test_a_damaged_marker_is_a_mismatch_never_a_crash(damage: Any) -> None:
    marker = _booked_marker()
    damage(marker["pool_budget"])
    with pytest.raises(ValueError, match="Pool key hold mismatch"):
        pool_budget.pending(marker, "ws", "kh", 300, 0)


@pytest.mark.parametrize("marker", [["damaged"], "damaged", 7, True])
def test_a_marker_that_is_not_an_object_is_a_mismatch(marker: Any) -> None:
    with pytest.raises(ValueError, match="Pool key hold mismatch"):
        pool_budget.pending(marker, "ws", "kh", 300, 0)


@pytest.mark.parametrize("budget", [
    {"parts": [], "booked": 0, "shards": 1},  # nothing booked has no shard count
    {"parts": [], "booked": 50},
    {"parts": []},
])
def test_a_marker_that_booked_nothing_must_say_so_exactly(budget: dict[str, object]) -> None:
    marker = {"workspace_id": "ws", "pool_budget": {"key": "kh", "at": NOW.isoformat(), **budget}}
    with pytest.raises(ValueError, match="Pool key hold mismatch"):
        pool_budget.pending(marker, "ws", "kh", 100, 0)


def test_room_refusal_names_the_limit_that_binds() -> None:
    life = _key(limit_microdollars=1_000)
    usage = {"usage": 600, "byok_usage": 0, "reserved": 100, "windows": {}}
    assert pool_budget.room_refusal(life, usage, 300, NOW) is None
    assert pool_budget.room_refusal(life, usage, 301, NOW) == ("lifetime", 300, None)
    assert pool_budget.room_refusal(life, None, 10_000, NOW) is None

    daily = _key(limit_daily_microdollars=1_000, budget_strict=True)
    usage = {"usage": 0, "byok_usage": 0, "reserved": 400, "windows": {"daily": 500}}
    window, room, decision = pool_budget.room_refusal(daily, usage, 101, NOW) or ("", 0, None)
    assert (window, room) == ("daily", 100)
    assert decision is not None and decision.window == "daily" and not decision.allowed

    alert = _key(limit_daily_microdollars=1_000, budget_alert_only=True)
    assert pool_budget.room_refusal(alert, usage, 10_000, NOW) is None
