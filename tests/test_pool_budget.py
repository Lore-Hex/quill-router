"""The arithmetic of a Pool order booked to its key (pool_budget)."""

from __future__ import annotations

import datetime as dt
import logging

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
    # The order's cost stays where there is room; the 300 unused comes off
    # the shard that was 200 over, which gains only 100: the key's 600 total
    # less its 500 spent.
    assert [r.usage for r in rows] == [200, 300]
    assert sum(max(0, r.cap - r.consumed()) for r in rows if r.cap is not None) == 100


def test_a_refund_after_a_limit_cut_fixes_a_shard_outside_the_order_first() -> None:
    key = _key(limit_microdollars=1_000, usage_shard_count=2)
    rows = [_row(0, 500, usage=500), _row(1, 500)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None and _amounts(budget) == [(1, 300)]
    rows[0].cap, rows[1].cap = 300, 300  # cut to 600 (partition_key_limit)
    assert pool_budget.settle(rows, budget, 300, 0) == {0, 1}
    # 500 spent of 600: 100 of headroom, and no shard has more.
    assert [r.usage for r in rows] == [300, 200]
    assert [r.cap - r.consumed() for r in rows if r.cap is not None] == [0, 100]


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


@pytest.mark.parametrize("damage", [
    {"amount": "100"}, {"amount": 0}, {"shard": -1}, {"shard": True}, {"shard": 2},
    {"starts": None}, {"starts": {"daily": "x", "weekly": "x", "monthly": "x"}},
    {"starts": {"daily": 1}},
])
def test_a_damaged_marker_is_a_mismatch_never_a_crash(damage: dict[str, object]) -> None:
    good = {"shard": 0, "amount": 100, "starts": {w: DAY.isoformat() for w in pool_budget.WINDOWS}}
    for parts in ([good | damage], [good, good], ["part"], [None]):
        booked = 100 * len(parts)
        marker = {"workspace_id": "ws", "pool_budget": {
            "key": "kh", "parts": parts, "booked": booked, "shards": 2}}
        with pytest.raises(ValueError, match="Pool key hold mismatch"):
            pool_budget.pending(marker, "ws", "kh", booked, 0)


@pytest.mark.parametrize("budget", [
    {"parts": [], "booked": 100, "shards": 1},  # a booking whose parts were lost
    {"parts": [], "booked": 0, "shards": 1},
    {"parts": [], "booked": 50},
    {"parts": [], "booked": 100.0},
    {"parts": []},
    {"parts": [{"shard": 0, "amount": 100, "starts": {}}], "booked": 100, "shards": 0},
])
def test_a_marker_that_does_not_add_up_is_a_mismatch(budget: dict[str, object]) -> None:
    marker = {"workspace_id": "ws", "pool_budget": {"key": "kh", **budget}}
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
