"""The arithmetic of a Pool order held against its key (pool_budget)."""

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


def _row(shard: int, cap: int | None, *, usage: int = 0, reserved: int = 0) -> Counter:
    return Counter(
        shard, cap, usage, 0, reserved, True, {w: (None, 0) for w in pool_budget.WINDOWS}
    )


def test_lifetime_hold_is_escrowed_across_shards_and_settled_per_shard() -> None:
    key = _key(limit_microdollars=1_000, usage_shard_count=3)
    rows = [_row(0, 400, usage=300), _row(1, 300), _row(2, 300, reserved=100)]
    budget = pool_budget.reserve(key, rows, "ws", "kh", 450, NOW)
    assert budget is not None
    assert budget["parts"] == [100, 300, 50]
    assert [r.reserved for r in rows] == [100, 300, 150]
    # The cost is booked to the shards in order of their parts.
    assert pool_budget.settle(rows, budget, 250, NOW) == {0, 1, 2}
    assert [(r.reserved, r.usage) for r in rows] == [(0, 400), (0, 150), (100, 0)]


def test_lifetime_hold_beyond_the_shards_room_is_refused() -> None:
    key = _key(limit_microdollars=1_000, usage_shard_count=2)
    rows = [_row(0, 500, usage=400), _row(1, 500, reserved=450)]
    assert pool_budget.reserve(key, rows, "ws", "kh", 151, NOW) is None
    assert [r.reserved for r in rows] == [0, 450]
    assert pool_budget.reserve(key, rows, "ws", "kh", 150, NOW) is not None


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
    assert budget is not None and budget["strict"] is True
    assert rows[0].windows["daily"] == (None, 0)


def test_settle_skips_a_shard_that_lost_its_reservation(caplog: pytest.LogCaptureFixture) -> None:
    budget = {"key": "kh", "parts": [100, 50], "strict": True, "at": NOW.isoformat()}
    rows = [_row(0, None, reserved=100)]  # shard 1 is gone
    with caplog.at_level(logging.ERROR):
        assert pool_budget.settle(rows, budget, 120, NOW) == {0}
    assert (rows[0].reserved, rows[0].usage) == (0, 100)
    assert "pool_budget.reservation_missing" in caplog.text


def test_pending_validates_the_marker() -> None:
    budget = {"key": "kh", "parts": [100], "strict": False, "at": NOW.isoformat()}
    marker = {"workspace_id": "ws", "pool_budget": budget}
    assert pool_budget.pending(marker, "ws", "kh", 100, 40) is budget
    for args in (("ws2", "kh", 100, 40), ("ws", "other", 100, 40), ("ws", "kh", 90, 40),
                 ("ws", "kh", 100, 101), ("ws", "kh", 100, -1)):
        with pytest.raises(ValueError):
            pool_budget.pending(marker, *args)
    budget["actual"] = 40
    assert pool_budget.pending(marker, "ws", "kh", 100, 40) is None
    with pytest.raises(ValueError):
        pool_budget.pending(marker, "ws", "kh", 100, 41)
    unlimited = {"workspace_id": "ws", "pool_budget": {"key": "kh", "parts": [], "strict": False,
                                                       "at": NOW.isoformat()}}
    assert pool_budget.pending(unlimited, "ws", "kh", 100, 40) is not None
    with pytest.raises(ValueError):
        pool_budget.pending({"workspace_id": "ws", "outcome": "refused"}, "ws", "kh", 100, 0)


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
