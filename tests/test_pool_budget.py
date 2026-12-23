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


def test_a_key_with_limits_on_several_shards_is_refused() -> None:
    """Only a key on one counter shard is held (pool_budget.holdable),
    window limits alone included: such a key may get a lifetime limit while
    its order is open."""
    for fields in ({"limit_microdollars": 1_000}, {"limit_daily_microdollars": 1_000}):
        key = _key(usage_shard_count=3, **fields)
        assert not pool_budget.holdable(key)
        assert pool_budget.counters_needed(key, "ws", "kh") == 0
        assert pool_budget.reserve(key, [], "ws", "kh", 1, NOW) is None
    assert pool_budget.holdable(_key(limit_microdollars=1_000))


@pytest.mark.parametrize("count", [None, 1.5, 1.0, True, "1", 0, -1])
def test_a_shard_count_that_is_not_one_plain_integer_is_refused(count: object) -> None:
    """A stored count that is null, fractional, boolean or text is not read
    as one shard, and refusing it is an answer, never an exception."""
    key = _key(limit_microdollars=1_000, usage_shard_count=count)
    assert not pool_budget.holdable(key)
    assert pool_budget.counters_needed(key, "ws", "kh") == 0
    assert pool_budget.reserve(key, [_row(0, 1_000)], "ws", "kh", 1, NOW) is None


def test_lifetime_order_is_booked_as_usage() -> None:
    key = _key(limit_microdollars=1_000)
    rows = [_row(0, 1_000, usage=300, reserved=100)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 450, NOW)
    assert budget is not None
    assert _amounts(budget) == [(0, 450)]
    # Booked as usage; the reservations of ordinary requests are untouched.
    assert (rows[0].usage, rows[0].reserved) == (750, 100)
    assert rows[0].windows["daily"] == (DAY, 450)
    assert pool_budget.part_shards(budget) == [0]

    # The unused 200 comes off the lifetime counter and the windows alike.
    assert pool_budget.settle(rows, budget, 450, 250) == {0}
    assert rows[0].usage == 550
    assert rows[0].windows["daily"][1] == 250


def test_after_a_limit_cut_the_refund_leaves_the_room_the_key_has() -> None:
    key = _key(limit_microdollars=1_000)
    rows = [_row(0, 1_000)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 800, NOW)
    assert budget is not None
    rows[0].cap = 600  # the limit is cut while the order is open
    pool_budget.settle(rows, budget, 800, 500)
    assert rows[0].usage == 500
    assert rows[0].cap - rows[0].consumed() == 100


def test_an_open_requests_hold_stays_where_it_is() -> None:
    """The refund comes off usage only: an open request's hold is the
    request's to settle, exactly as if the order were an ordinary request
    settling below its hold."""
    key = _key(limit_microdollars=1_000)
    rows = [_row(0, 1_000, reserved=500)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None
    rows[0].cap = 600  # cut to 600, below the 800 held
    assert pool_budget.settle(rows, budget, 300, 0) == {0}
    assert (rows[0].usage, rows[0].reserved) == (0, 500)


def test_lifetime_order_beyond_the_key_is_refused() -> None:
    key = _key(limit_microdollars=1_000)
    rows = [_row(0, 1_000, usage=400, reserved=450)]
    assert pool_budget.reserve(key, rows, "ws", "kh", 151, NOW) is None
    assert (rows[0].usage, rows[0].reserved) == (400, 450)
    assert pool_budget.reserve(key, rows, "ws", "kh", 150, NOW) is not None

    # After a cut below what is spent, nothing more is held.
    key = _key(limit_microdollars=600)
    rows = [_row(0, 600, usage=500)]
    assert pool_budget.reserve(key, rows, "ws", "kh", 101, NOW) is None
    assert pool_budget.reserve(key, rows, "ws", "kh", 100, NOW) is not None


def test_counters_that_do_not_match_the_key_refuse(caplog: pytest.LogCaptureFixture) -> None:
    key = _key(limit_microdollars=1_000)
    with caplog.at_level(logging.ERROR):
        assert pool_budget.reserve(key, [], "ws", "kh", 1, NOW) is None
        assert pool_budget.reserve(key, [_row(0, 400)], "ws", "kh", 1, NOW) is None
        assert pool_budget.reserve(key, [_row(0, 500), _row(1, 500)], "ws", "kh", 1, NOW) is None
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


def test_a_period_that_ended_on_the_orders_shard_gives_nothing_back() -> None:
    """A faster clock rolled the order's shard into the next day, which
    dropped the order's usage for its day with it: what the shard counts now
    is the next day's, which the refund leaves."""
    key = _key(limit_daily_microdollars=1_000)
    rows = [_row(0, None)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 500, NOW)
    assert budget is not None and pool_budget.part_shards(budget) == [0]
    later = DAY + dt.timedelta(days=1)
    rows[0].windows["daily"] = (later, 100)  # the next day's, booked by another order
    pool_budget.settle(rows, budget, 500, 0)
    assert rows[0].windows["daily"] == (later, 100)
    # The week has not ended: its part comes back.
    assert rows[0].windows["weekly"] == (WEEK, 0)


def test_settle_logs_what_a_lost_or_short_row_cannot_take(caplog: pytest.LogCaptureFixture) -> None:
    key = _key(limit_microdollars=1_000)
    rows = [_row(0, 1_000)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None and _amounts(budget) == [(0, 300)]
    rows[0].usage = 30  # a repair took most of it
    with caplog.at_level(logging.ERROR):
        assert pool_budget.settle(rows, budget, 300, 0) == {0}  # the window still gives back
    assert rows[0].usage == 30
    assert "pool_budget.counter_below_booking key_hash=kh shard=0 field=usage" in caplog.text
    assert "pool_budget.refund_short key_hash=kh refund=300 left=300" in caplog.text
    # A row that is gone takes nothing and changes nothing.
    rows = [_row(0, 1_000)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None
    assert pool_budget.settle([], budget, 300, 0) == set()


@pytest.mark.parametrize("field", ["usage", "daily"])
def test_a_counter_a_repair_lowered_keeps_what_the_order_spent(
    field: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """Round 10: a 300 hold that cost 200, its counter lowered to 220 by a
    repair. Taking the 100 unused off would leave 120, less than the order
    spent; nothing comes off that counter and it is logged. The other
    counters give their part back as usual."""
    key = _key(limit_microdollars=1_000, limit_daily_microdollars=1_000)
    rows = [_row(0, 1_000)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 300, NOW)
    assert budget is not None
    if field == "usage":
        rows[0].usage = 220
    else:
        rows[0].windows["daily"] = (DAY, 220)
    with caplog.at_level(logging.ERROR):
        pool_budget.settle(rows, budget, 300, 200)
    assert f"pool_budget.counter_below_booking key_hash=kh shard=0 field={field}" in caplog.text
    if field == "usage":
        assert rows[0].usage == 220 and rows[0].windows["daily"] == (DAY, 200)
    else:
        assert rows[0].usage == 200 and rows[0].windows["daily"] == (DAY, 220)
    assert rows[0].windows["weekly"] == (WEEK, 200)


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
    """A marker as a hold writes it: 300 booked to a key's one shard."""
    key = _key(limit_microdollars=1_000, limit_daily_microdollars=1_000)
    budget = pool_budget.reserve(key, [_row(0, 1_000)], "ws", "kh", 300, NOW)
    assert budget is not None and _amounts(budget) == [(0, 300)]
    marker = {"workspace_id": "ws", "pool_budget": budget}
    assert pool_budget.pending(copy.deepcopy(marker), "ws", "kh", 300, 0) is not None
    return marker


@pytest.mark.parametrize("damage", [
    lambda b: b["parts"][0].update(amount="100"),
    lambda b: b["parts"][0].update(amount=0),
    lambda b: b["parts"][0].update(amount=True),
    lambda b: b["parts"][0].update(shard=-1),
    lambda b: b["parts"][0].update(shard=True),
    lambda b: b["parts"][0].update(shard=1),  # the key had one shard
    lambda b: b.update(parts=[dict(b["parts"][0], amount=100),  # two parts on one shard
                              dict(b["parts"][0], amount=200)]),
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
