"""Per-key daily/weekly/monthly spend limits (fixed UTC windows, lazy reset).

Covers the money semantics end to end on the fake Spanner store:
  - settle bumps the window counters in the same release UPDATE (lazy reset
    across a boundary; BYOK gated by include_byok; refund/reaper +0 no-op)
  - authorize rejects when a window is exhausted (approximate: point-read
    before the holds) and passes again after the window rolls over
  - create_api_key seeds window LIMIT config, while later metadata updates never
    reseed the typed row or clobber window USAGE state
"""

from __future__ import annotations

import datetime as dt
import types

import pytest

from tests.fakes.spanner import make_fake_store
from trusted_router import spend_windows
from trusted_router.spend_windows import utcnow, window_floors, window_resets_at
from trusted_router.storage import Workspace
from trusted_router.storage_gcp_authorize import (
    AuthorizeOutcome,
    authorize_atomic,
    check_key_window_limits,
    key_window_limit_decision,
    settle_atomic,
)
from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE
from trusted_router.storage_models import Generation
from trusted_router.types import UsageType


def _floors() -> dict:
    # Recompute at call time, not module import — comparing an import-time
    # capture against settle-time floors flakes across a UTC day/week/month
    # boundary crossed mid-suite (audit finding).
    return window_floors(utcnow())


def _auth(store, ws: str, kh: str, estimate: int, *, is_byok=False):
    return authorize_atomic(
        store._database, store._param_types,
        workspace_id=ws, key_hash=kh, estimate=estimate,
        has_credit_candidate=not is_byok, reservation_usage_type="Credits" if not is_byok else "BYOK",
        idempotency_scope=None, idempotency_fingerprint=None,
        expires_at=utcnow() + dt.timedelta(hours=2),
        build_auth_body=lambda a, r: "{}",
    )


def _check(store, kh: str, estimate: int, window_limits):
    """The lock-free snapshot window check (runs BEFORE authorize_atomic)."""
    return check_key_window_limits(
        store._database, store._param_types,
        key_hash=kh, estimate=estimate, window_limits=window_limits,
    )


def _seed(store, db, ws: str, *, credits: int = 100_000_000, **key_kwargs):
    store._write_entity("workspace", ws, Workspace(id=ws, name="t", owner_user_id="u"))
    db.typed.setdefault("tr_credit_balance", {})[(ws, 0)] = {
        "workspace_id": ws, "shard": 0, "total_credits": credits, "total_usage": 0, "reserved": 0,
    }
    _raw, key = store.api_keys.create(
        workspace_id=ws, name="k", creator_user_id=None, **key_kwargs
    )
    return key


def test_settle_bumps_windows_and_authorize_blocks_then_rolls_over() -> None:
    store, db = make_fake_store()
    key = _seed(store, db, "ws_w", limit_daily_microdollars=1_000)

    # Authorize + settle 700 — window counters land in the current windows.
    assert _check(store, key.hash, 700, {"daily": 1_000}) is None
    res = _auth(store, "ws_w", key.hash, 700)
    assert res["outcome"] == AuthorizeOutcome.ACCEPTED
    out = settle_atomic(
        store._database, store._param_types,
        reservation_id=res["reservation_id"], actual_micro=700,
        settled_usage_type="Credits", success=True,
    )
    assert out["outcome"] == "settled"
    row = db.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    assert row["day_usage"] == 700
    assert row["week_usage"] == 700
    assert row["month_usage"] == 700
    assert row["day_start"] == _floors()["daily"]

    decision = key_window_limit_decision(
        store._database,
        store._param_types,
        key_hash=key.hash,
        estimate=200,
        window_limits={"daily": 1_000},
    )
    assert decision is not None
    assert decision.allowed is True
    assert decision.limit == 1_000
    assert decision.remaining == 300
    assert decision.reset_seconds >= 1

    # 700 + 400 > 1000 -> the snapshot check blocks, naming WHICH window.
    assert _check(store, key.hash, 400, {"daily": 1_000}) == "daily"

    # Roll the stored day window back a day (simulate yesterday's usage):
    # the lazy math treats it as zero and the same request passes.
    row["day_start"] = _floors()["daily"] - dt.timedelta(days=1)
    assert _check(store, key.hash, 400, {"daily": 1_000}) is None  # stale window = zero
    res3 = _auth(store, "ws_w", key.hash, 400)
    assert res3["outcome"] == AuthorizeOutcome.ACCEPTED
    # ... and the next settle REPLACES the stale day counter instead of adding.
    out3 = settle_atomic(
        store._database, store._param_types,
        reservation_id=res3["reservation_id"], actual_micro=400,
        settled_usage_type="Credits", success=True,
    )
    assert out3["outcome"] == "settled"
    row = db.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    assert row["day_usage"] == 400  # replaced (lazy reset), not 1100
    assert row["day_start"] == _floors()["daily"]
    assert row["week_usage"] == 1_100  # same week -> accumulated


def test_weekly_and_monthly_windows_block_independently() -> None:
    store, db = make_fake_store()
    key = _seed(store, db, "ws_wm", limit_weekly_microdollars=500)
    res = _auth(store, "ws_wm", key.hash, 300)
    assert res["outcome"] == AuthorizeOutcome.ACCEPTED
    settle_atomic(
        store._database, store._param_types,
        reservation_id=res["reservation_id"], actual_micro=300,
        settled_usage_type="Credits", success=True,
    )
    assert _check(store, key.hash, 300, {"weekly": 500}) == "weekly"
    assert _check(store, key.hash, 100, {"weekly": 500}) is None  # under the cap passes


def test_refund_and_reaper_do_not_book_window_usage() -> None:
    store, db = make_fake_store()
    key = _seed(store, db, "ws_rf", limit_daily_microdollars=1_000)
    res = _auth(store, "ws_rf", key.hash, 900)
    assert res["outcome"] == AuthorizeOutcome.ACCEPTED
    # Refund (success=False books nothing).
    out = settle_atomic(
        store._database, store._param_types,
        reservation_id=res["reservation_id"], actual_micro=0,
        settled_usage_type="Credits", success=False,
    )
    assert out["outcome"] == "settled"
    row = db.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    assert row["day_usage"] == 0
    assert row["reserved"] == 0


def test_byok_settle_counts_only_when_key_includes_byok() -> None:
    store, db = make_fake_store()
    # include_byok=True: BYOK settles count toward windows.
    key_inc = _seed(store, db, "ws_bi", limit_daily_microdollars=10_000)
    res = _auth(store, "ws_bi", key_inc.hash, 600, is_byok=True)
    assert res["outcome"] == AuthorizeOutcome.ACCEPTED
    settle_atomic(
        store._database, store._param_types,
        reservation_id=res["reservation_id"], actual_micro=600,
        settled_usage_type="BYOK", success=True,
    )
    assert db.typed[KEY_LIMIT_TABLE][(key_inc.hash, 0)]["day_usage"] == 600

    # include_byok=False: BYOK settles bump byok_usage but NOT the windows
    # (and the caller omits window_limits per the authorize contract).
    key_exc = _seed(
        store, db, "ws_be",
        limit_daily_microdollars=10_000, include_byok_in_limit=False,
    )
    res2 = _auth(store, "ws_be", key_exc.hash, 600, is_byok=True)
    assert res2["outcome"] == AuthorizeOutcome.ACCEPTED
    settle_atomic(
        store._database, store._param_types,
        reservation_id=res2["reservation_id"], actual_micro=600,
        settled_usage_type="BYOK", success=True,
    )
    row = db.typed[KEY_LIMIT_TABLE][(key_exc.hash, 0)]
    assert row["byok_usage"] == 600
    assert row["day_usage"] == 0  # excluded from the caps


def test_create_seeds_window_limits_metadata_update_never_reseeds() -> None:
    """C2a: key create seeds config; an update RE-SYNCS the config columns to
    tr_key_limit (typed authorize reads the cap there) WITHOUT clobbering the
    typed-owned spend counters (usage/start/reserved)."""
    store, db = make_fake_store()
    key = _seed(store, db, "ws_pin", limit_daily_microdollars=5_000)
    row = db.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    assert row["day_limit_micro"] == 5_000  # config seeded on create

    # Live typed window state (as if settles happened).
    row["day_usage"] = 4_999
    row["day_start"] = _floors()["daily"]

    store.update_key(key.hash, {"name": "renamed", "limit_daily_microdollars": 7_000})
    row = db.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    # Config column follows the edit; typed-owned counters are preserved.
    assert row["day_limit_micro"] == 7_000
    assert row["day_usage"] == 4_999
    assert row["day_start"] == _floors()["daily"]


def test_update_key_overall_limit_reaches_typed_enforcement() -> None:
    """Regression (C2a P1): editing a key's OVERALL cap must reach typed
    enforcement — reserve_key reads limit_micro from tr_key_limit, so an edit
    that only wrote tr_entities would be a silent spend bypass."""
    store, db = make_fake_store()

    # Lowering a cap takes effect: $10 -> $1, then a $5 authorize is rejected.
    lowered = _seed(store, db, "ws_lower", limit_microdollars=10_000_000)
    assert _auth(store, "ws_lower", lowered.hash, 5_000_000)["outcome"] == AuthorizeOutcome.ACCEPTED
    store.update_key(lowered.hash, {"limit_microdollars": 1_000_000})
    assert db.typed[KEY_LIMIT_TABLE][(lowered.hash, 0)]["limit_micro"] == 1_000_000
    assert (
        _auth(store, "ws_lower", lowered.hash, 5_000_000)["outcome"]
        == AuthorizeOutcome.KEY_LIMIT_EXCEEDED
    )

    # Adding a cap to a previously-uncapped key takes effect.
    uncapped = _seed(store, db, "ws_cap", limit_microdollars=None)
    assert _auth(store, "ws_cap", uncapped.hash, 50_000_000)["outcome"] == AuthorizeOutcome.ACCEPTED
    store.update_key(uncapped.hash, {"limit_microdollars": 1_000_000})
    assert db.typed[KEY_LIMIT_TABLE][(uncapped.hash, 0)]["limit_micro"] == 1_000_000
    assert (
        _auth(store, "ws_cap", uncapped.hash, 50_000_000)["outcome"]
        == AuthorizeOutcome.KEY_LIMIT_EXCEEDED
    )


def test_window_resets_at_is_the_next_boundary() -> None:
    now = dt.datetime(2026, 6, 27, 15, 30, tzinfo=dt.UTC)  # a Saturday
    assert window_resets_at("daily", now) == dt.datetime(2026, 6, 28, tzinfo=dt.UTC)
    assert window_resets_at("weekly", now) == dt.datetime(2026, 6, 29, tzinfo=dt.UTC)  # Monday
    assert window_resets_at("monthly", now) == dt.datetime(2026, 7, 1, tzinfo=dt.UTC)


def test_key_shape_exposes_window_limits_remaining_and_resets() -> None:
    from trusted_router.serialization import key_shape
    from trusted_router.storage import STORE

    STORE.reset()
    user = STORE.ensure_user("shape@example.com")
    ws = STORE.list_workspaces_for_user(user.id)[0]
    _raw, key = STORE.create_api_key(
        workspace_id=ws.id, name="k", creator_user_id=user.id,
        limit_daily_microdollars=2_000_000,  # $2/day
    )
    shape = key_shape(key, window_usage={"daily": 500_000, "weekly": 500_000, "monthly": 500_000})
    assert shape["limit_daily"] == 2.0
    assert shape["limit_daily_microdollars"] == 2_000_000
    assert shape["limit_daily_remaining_microdollars"] == 1_500_000
    assert shape["limit_daily_resets_at"].endswith("Z")
    assert shape["usage_daily_microdollars"] == 500_000  # real window value
    # Unset windows expose null limits and no remaining/resets fields.
    assert shape["limit_weekly"] is None
    assert "limit_weekly_resets_at" not in shape


def test_inmemory_window_enforcement_and_snapshot() -> None:
    from trusted_router.spend_windows import KeyWindowLimitExceeded
    from trusted_router.storage import STORE

    STORE.reset()
    user = STORE.ensure_user("inmem@example.com")
    ws = STORE.list_workspaces_for_user(user.id)[0]
    _raw, key = STORE.create_api_key(
        workspace_id=ws.id, name="k", creator_user_id=user.id,
        limit_daily_microdollars=1_000, budget_alert_only=False,  # limit mode: window blocks
    )
    # Book usage via the InMemory settle path, then the window blocks.
    STORE.api_keys.add_usage(key.hash, 800, is_byok=False)
    assert STORE.typed_key_usage(key.hash)["windows"]["daily"] == 800
    try:
        STORE.reserve_key_limit(key.hash, 300, usage_type="Credits")
        raise AssertionError("expected KeyWindowLimitExceeded")
    except KeyWindowLimitExceeded as exc:
        assert exc.window == "daily"
    # Under the limit passes (window check is approximate: usage only).
    STORE.reserve_key_limit(key.hash, 100, usage_type="Credits")


def test_window_check_passes_through_idempotent_replay() -> None:
    """A retry of an ALREADY-COMMITTED authorize must replay, never 429 — the
    snapshot check defers to the txn when a same-fingerprint reservation exists."""
    store, db = make_fake_store()
    key = _seed(store, db, "ws_replay", limit_daily_microdollars=1_000)
    # First authorize commits with an idempotency scope.
    res = authorize_atomic(
        store._database, store._param_types,
        workspace_id="ws_replay", key_hash=key.hash, estimate=900,
        has_credit_candidate=True, reservation_usage_type="Credits",
        idempotency_scope="scope-1", idempotency_fingerprint="fp-1",
        expires_at=utcnow() + dt.timedelta(hours=2),
        build_auth_body=lambda a, r: "{}",
    )
    assert res["outcome"] == AuthorizeOutcome.ACCEPTED
    # The window is now effectively exhausted for a NEW request...
    blocked = check_key_window_limits(
        store._database, store._param_types,
        key_hash=key.hash, estimate=900, window_limits={"daily": 1_000},
    )
    assert blocked is None  # reserved isn't counted; settle first
    settle_atomic(
        store._database, store._param_types,
        reservation_id=res["reservation_id"], actual_micro=900,
        settled_usage_type="Credits", success=True,
    )
    assert check_key_window_limits(
        store._database, store._param_types,
        key_hash=key.hash, estimate=900, window_limits={"daily": 1_000},
    ) == "daily"  # a new request IS blocked
    # ...but the same-scope same-fingerprint retry passes through to replay.
    assert check_key_window_limits(
        store._database, store._param_types,
        key_hash=key.hash, estimate=900, window_limits={"daily": 1_000},
        idempotency_scope="scope-1", idempotency_fingerprint="fp-1",
    ) is None


@pytest.mark.parametrize("path", ["unleased", "leased"])
@pytest.mark.parametrize(
    ("before_iso", "after_iso", "turned"),
    [
        ("2026-12-16T23:59:59+00:00", "2026-12-17T00:00:00+00:00", {"daily"}),
        ("2026-12-20T23:59:59+00:00", "2026-12-21T00:00:00+00:00", {"daily", "weekly"}),
        ("2026-11-30T23:59:59+00:00", "2026-12-01T00:00:00+00:00", {"daily", "monthly"}),
    ],
    ids=["day", "week", "month"],
)
def test_open_hold_settled_after_window_turn_books_in_new_window(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    before_iso: str,
    after_iso: str,
    turned: set[str],
) -> None:
    """A hold admitted before a daily, weekly, or monthly turn and settled after
    it books in the booking time's window, leaves the old window untouched, and
    turns stale counters without summing old usage."""
    before = dt.datetime.fromisoformat(before_iso)
    after = dt.datetime.fromisoformat(after_iso)
    now = [before]

    class InjectedDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:  # type: ignore[override]
            return now[0].astimezone(tz) if tz is not None else now[0].replace(tzinfo=None)

    monkeypatch.setattr(
        spend_windows,
        "dt",
        types.SimpleNamespace(**{**vars(dt), "datetime": InjectedDatetime}),
    )
    store, db = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
    )
    ws = f"ws_turn_{path}"
    key = _seed(store, db, ws, limit_daily_microdollars=10_000, limit_weekly_microdollars=10_000,
                limit_monthly_microdollars=10_000)
    old_floors = window_floors(before)
    new_floors = window_floors(after)

    def admit_and_settle_leased(auth_id: str, charge: int, *, settle_now: bool) -> object:
        outcome, auth = store.authorize_gateway_typed(
            workspace_id=ws, key_hash=key.hash, estimate=charge, has_credit_candidate=True,
            reservation_usage_type="Credits", model_id="m", provider="p", requested_model_id=None,
            candidate_model_ids=["m"], region="us-central1", endpoint_id="m@p/prepaid",
            candidate_endpoint_ids=["m@p/prepaid"], idempotency_key=None, idempotency_fingerprint=None,
            authorization_id=auth_id, fastpath_envelope=f"env-{auth_id}",
            expires_at=(before + dt.timedelta(hours=2)).isoformat(),
        )
        assert outcome == AuthorizeOutcome.ACCEPTED and auth is not None
        if settle_now:
            finish_leased(auth, charge)
        return auth

    def finish_leased(auth: object, charge: int) -> None:
        gen = Generation(
            id=f"gen-{auth.id}", request_id=auth.id, workspace_id=ws, key_hash=key.hash,
            model="m", provider_name="p", app="", tokens_prompt=10, tokens_completion=10,
            total_cost_microdollars=charge, usage_type=UsageType.CREDITS,
            speed_tokens_per_second=1.0, finish_reason="stop", status="success",
            streamed=False, provider="p", region="us-central1",
        )
        finalized = store.typed_finalize_leased_result(
            auth.id, success=True, actual_microdollars=charge, selected_usage_type="Credits",
            generation=gen, authorization_snapshot=auth, mark_intent=None,
        )
        assert finalized is not None and finalized[0].finalized

    # Seed old-window usage and open the in-flight hold before the turn.
    if path == "unleased":
        first = _auth(store, ws, key.hash, 600)
        assert first["outcome"] == AuthorizeOutcome.ACCEPTED
        out1 = settle_atomic(
            store._database, store._param_types, reservation_id=first["reservation_id"],
            actual_micro=600, settled_usage_type="Credits", success=True,
        )
        assert out1["outcome"] == "settled"
        second = _auth(store, ws, key.hash, 400)
        assert second["outcome"] == AuthorizeOutcome.ACCEPTED
    else:
        admit_and_settle_leased("auth-before-1", 600, settle_now=True)
        second_auth = admit_and_settle_leased("auth-before-2", 400, settle_now=False)

    row_before = db.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    for col, window in (("day", "daily"), ("week", "weekly"), ("month", "monthly")):
        assert row_before[f"{col}_start"] == old_floors[window]
        assert row_before[f"{col}_usage"] == 600

    # Advance across the turn while the second hold is open, then settle it.
    now[0] = after
    if path == "unleased":
        out2 = settle_atomic(
            store._database, store._param_types, reservation_id=second["reservation_id"],
            actual_micro=400, settled_usage_type="Credits", success=True,
        )
        assert out2["outcome"] == "settled"
    else:
        finish_leased(second_auth, 400)

    row_after = db.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    assert row_after["usage"] == 1_000
    for col, window in (("day", "daily"), ("week", "weekly"), ("month", "monthly")):
        expected_usage = 400 if window in turned else 1_000
        assert row_after[f"{col}_start"] == new_floors[window]
        assert row_after[f"{col}_usage"] == expected_usage

    viewed = store.typed_key_usage(key.hash)
    assert viewed is not None
    assert viewed["window_starts"] == new_floors
    for window in ("daily", "weekly", "monthly"):
        assert viewed["windows"][window] == (400 if window in turned else 1_000)
