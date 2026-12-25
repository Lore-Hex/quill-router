"""Durable settle outbox — Increment 1: native-table storage layer.

Exercises the SpannerSettleOutbox primitives against the in-process Spanner fake
(which models tr_settle_outbox explicitly, so a guard/status/column mistake fails
here rather than silently passing). The reaper-guard wiring, enqueue-at-settle,
drain worker, and frozen-cost finalize primitive land in later increments.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import pytest

from tests.fakes.spanner import _execute_settle_outbox_sql, _FakeTransaction, make_fake_store
from trusted_router.storage_gcp_settle_outbox import (
    _GUARD_STATUS_SQL,
    ENQ_EXISTS_TERMINAL,
    ENQ_INSERTED,
    ENQ_LEASED,
    ENQ_REFRESHED,
    OUTBOX_COLUMNS,
    SpannerSettleOutbox,
)
from trusted_router.storage_models import SettleOutboxRow


def _outbox(store) -> SpannerSettleOutbox:
    return SpannerSettleOutbox(store._database, store._param_types)


def _row(aid: str, *, kind: str = "settle", cost: int = 1000, origin: str = "typed") -> SettleOutboxRow:
    return SettleOutboxRow(
        authorization_id=aid,
        intent_kind=kind,
        settle_origin=origin,
        actual_cost_micro=cost,
        reservation_id=f"res-{aid}",
        selected_endpoint_id="openai/gpt-4o@openai",
        model_id="openai/gpt-4o",
        selected_usage_type="Credits",
        settle_body=f'{{"authorization_id":"{aid}"}}',
    )


def test_enqueue_inserts_and_get_returns_frozen_inputs() -> None:
    store, database = make_fake_store()
    ob = _outbox(store)
    assert ob.enqueue(_row("gwa-1", cost=4200)) == ENQ_INSERTED
    got = ob.get("gwa-1", "settle")
    assert got is not None
    assert got.status == "pending"
    assert got.actual_cost_micro == 4200  # frozen
    assert got.settle_origin == "typed"
    assert got.reservation_id == "res-gwa-1"
    assert got.selected_usage_type == "Credits"
    assert 0 <= database.settle_outbox[("gwa-1", "settle")]["queue_shard"] < 16


def test_enqueue_is_idempotent_and_refreshes_a_pending_row() -> None:
    store, _db = make_fake_store()
    ob = _outbox(store)
    assert ob.enqueue(_row("gwa-2", cost=1000)) == ENQ_INSERTED
    # A retry with corrected actuals updates the still-pending row (SF9), one row.
    assert ob.enqueue(_row("gwa-2", cost=1750)) == ENQ_REFRESHED
    got = ob.get("gwa-2", "settle")
    assert got is not None and got.actual_cost_micro == 1750


def test_enqueue_does_not_clobber_a_terminal_row() -> None:
    store, _db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-3", cost=1000))
    assert ob.mark("gwa-3", "settle", done=True) == "done"
    # Re-enqueue after the charge applied must NOT reopen or overwrite it.
    assert ob.enqueue(_row("gwa-3", cost=9999)) == ENQ_EXISTS_TERMINAL
    got = ob.get("gwa-3", "settle")
    assert got is not None and got.status == "done" and got.actual_cost_micro == 1000


def test_settle_and_refund_are_separate_rows_same_authorization() -> None:
    store, _db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-4", kind="settle", cost=500))
    ob.enqueue(_row("gwa-4", kind="refund", cost=0))
    assert ob.get("gwa-4", "settle").actual_cost_micro == 500
    assert ob.get("gwa-4", "refund").actual_cost_micro == 0


def test_due_then_claim_leases_and_second_claim_skips() -> None:
    store, _db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-5"))
    assert [r.authorization_id for r in ob.due()] == ["gwa-5"]
    claimed = ob.claim(lease_seconds=300)
    assert [r.authorization_id for r in claimed] == ["gwa-5"]
    # The lease is live -> a second claimer gets nothing (no double-drain).
    assert ob.claim(lease_seconds=300) == []


def test_mark_done_settles_and_drops_out_of_due() -> None:
    store, _db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-6"))
    [job] = ob.claim(lease_seconds=300)
    assert ob.mark("gwa-6", "settle", done=True, lease_owner=job.lease_owner) == "done"
    assert ob.due() == []
    done = ob.get("gwa-6", "settle")
    assert done is not None
    assert done.status == "done"
    assert done.next_attempt_at is None


def test_mark_failure_backs_off_then_dies_at_max_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    import trusted_router.storage_gcp_settle_outbox as outbox_module

    now = datetime(2026, 1, 1, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now.replace(tzinfo=None) if tz is None else now.astimezone(tz)

    # Exercise the retry boundaries without racing the runner's wall clock.
    monkeypatch.setattr(outbox_module, "datetime", FrozenDatetime)
    store, _db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-7"))
    # First failure -> pending, attempts=1, next_attempt in the future (not due now).
    assert ob.mark("gwa-7", "settle", done=False, error="boom", max_attempts=3) == "pending"
    got = ob.get("gwa-7", "settle")
    assert got.status == "pending" and got.attempts == 1 and got.last_error == "boom"
    assert got.next_attempt_at == "2026-01-01T00:00:01Z"
    assert ob.due() == []  # backed off
    now += timedelta(seconds=1)
    assert [row.authorization_id for row in ob.due()] == ["gwa-7"]
    # Drive to max_attempts -> dead (which FREEZES the hold for a human).
    assert ob.mark("gwa-7", "settle", done=False, max_attempts=3) == "pending"
    assert ob.get("gwa-7", "settle").next_attempt_at == "2026-01-01T00:00:03Z"
    now += timedelta(seconds=1)
    assert ob.due() == []
    now += timedelta(seconds=1)
    assert [row.authorization_id for row in ob.due()] == ["gwa-7"]
    assert ob.mark("gwa-7", "settle", done=False, max_attempts=3) == "dead"
    assert ob.get("gwa-7", "settle").status == "dead"
    assert ob.due() == []


def test_mark_rejects_a_lost_lease() -> None:
    store, _db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-8"))
    ob.claim(lease_seconds=300)  # owned by worker A
    # Worker B (wrong owner) cannot mark it.
    assert ob.mark("gwa-8", "settle", done=True, lease_owner="soworker_intruder") is None
    assert ob.get("gwa-8", "settle").status == "pending"


def test_stale_mark_after_reclaim_and_park_is_rejected() -> None:
    store, db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-stale-mark"))
    [job] = ob.claim(lease_seconds=300)
    record = db.settle_outbox[("gwa-stale-mark", "settle")]
    record["lease_owner"] = None
    record["leased_until"] = None

    assert (
        ob.mark(
            "gwa-stale-mark",
            "settle",
            done=False,
            error="stale terminal outcome",
            lease_owner=job.lease_owner,
            force_dead=True,
        )
        is None
    )
    pending = ob.get("gwa-stale-mark", "settle")
    assert pending is not None
    assert pending.status == "pending"
    assert pending.last_error is None


def test_stale_park_after_reclaim_and_park_is_rejected() -> None:
    store, db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-stale-park"))
    [job] = ob.claim(lease_seconds=300)
    record = db.settle_outbox[("gwa-stale-park", "settle")]
    record["lease_owner"] = None
    record["leased_until"] = None
    attempts_before = record["attempts"]
    next_attempt_before = record["next_attempt_at"]

    assert (
        ob.park(
            "gwa-stale-park",
            "settle",
            lease_owner=job.lease_owner,
            retry_after_seconds=120,
            note="stale park",
        )
        is False
    )
    pending = ob.get("gwa-stale-park", "settle")
    assert pending is not None
    assert pending.status == "pending"
    assert pending.attempts == attempts_before
    assert pending.next_attempt_at == next_attempt_before
    assert pending.last_error is None


def test_anonymous_mark_requires_an_unleased_row() -> None:
    store, db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-anonymous-fence"))
    [job] = ob.claim(lease_seconds=300)

    assert ob.mark("gwa-anonymous-fence", "settle", done=True) is None
    fenced = ob.get("gwa-anonymous-fence", "settle")
    assert fenced is not None
    assert fenced.status == "pending"
    assert fenced.lease_owner == job.lease_owner

    record = db.settle_outbox[("gwa-anonymous-fence", "settle")]
    record["lease_owner"] = None
    record["leased_until"] = None
    assert ob.mark("gwa-anonymous-fence", "settle", done=True) == "done"


def test_release_claim_hands_the_row_back_at_once() -> None:
    store, db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-release"))
    [job] = ob.claim(lease_seconds=300)
    assert ob.claim(lease_seconds=300) == []  # the claim's lease holds the row
    record = db.settle_outbox[("gwa-release", "settle")]
    attempts, next_attempt_at = record["attempts"], record["next_attempt_at"]

    assert ob.release_claim(job) is True
    record = db.settle_outbox[("gwa-release", "settle")]
    assert record["status"] == "pending"
    assert record["lease_owner"] is None and record["leased_until"] is None
    assert (record["attempts"], record["next_attempt_at"]) == (attempts, next_attempt_at)
    [again] = ob.claim(lease_seconds=300)  # due without waiting out the lease
    assert again.authorization_id == "gwa-release"
    assert again.lease_owner != job.lease_owner


def test_release_claim_frees_only_its_own_live_claim() -> None:
    store, db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-release-fence"))
    [job_a] = ob.claim(lease_seconds=300)
    # A's lease lapses and worker B claims the row.
    db.settle_outbox[("gwa-release-fence", "settle")]["leased_until"] = "2000-01-01T00:00:00Z"
    [job_b] = ob.claim(lease_seconds=300)

    assert ob.release_claim(job_a) is False  # A's late release leaves B's claim alone
    record = db.settle_outbox[("gwa-release-fence", "settle")]
    assert (record["lease_owner"], record["leased_until"]) == (job_b.lease_owner, job_b.leased_until)
    # A resolved row stays resolved, even for the owner that resolved it.
    assert ob.mark("gwa-release-fence", "settle", done=True, lease_owner=job_b.lease_owner) == "done"
    assert ob.release_claim(job_b) is False
    assert ob.get("gwa-release-fence", "settle").status == "done"


def test_release_claim_without_an_owner_changes_nothing() -> None:
    store, db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-release-none"))
    row = ob.get("gwa-release-none", "settle")
    assert row is not None and row.lease_owner is None
    before = dict(db.settle_outbox[("gwa-release-none", "settle")])
    assert ob.release_claim(row) is False
    assert db.settle_outbox[("gwa-release-none", "settle")] == before


def test_release_claim_frees_only_the_claimed_intent() -> None:
    store, db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-release-kind"))
    ob.enqueue(_row("gwa-release-kind", kind="refund"))
    claims = {job.intent_kind: job for job in ob.claim(lease_seconds=300)}
    assert set(claims) == {"settle", "refund"}

    assert ob.release_claim(claims["refund"]) is True
    refund = db.settle_outbox[("gwa-release-kind", "refund")]
    settle = db.settle_outbox[("gwa-release-kind", "settle")]
    assert refund["lease_owner"] is None and refund["leased_until"] is None
    # The settle intent of the same authorization keeps its claim.
    assert (settle["lease_owner"], settle["leased_until"]) == (
        claims["settle"].lease_owner, claims["settle"].leased_until)


def test_release_claim_uses_a_short_transaction_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router import storage_gcp_settle_outbox as adapter
    seen: dict[str, object] = {}

    def run(database, func, **kwargs):
        seen.update(kwargs)
        return 1

    monkeypatch.setattr(adapter, "run_in_transaction_with_retry", run)
    store, _db = make_fake_store()
    row = _row("gwa-release-budget")
    row.lease_owner = "soworker_" + "c" * 32
    assert _outbox(store).release_claim(row) is True
    # The pass waits for its slots, so a slow release would hold every other
    # row; it gives up quickly and leaves the lease to run out instead.
    assert seen == {"total_budget_seconds": adapter.RELEASE_BUDGET_SECONDS}
    assert adapter.RELEASE_BUDGET_SECONDS <= 1.0


def test_enqueue_initial_delay_defers_claim_until_default_row_is_due() -> None:
    store, _db = make_fake_store()
    ob = _outbox(store)
    assert ob.enqueue(_row("gwa-delayed"), initial_delay_seconds=60) == ENQ_INSERTED
    assert ob.claim() == []

    assert ob.enqueue(_row("gwa-now")) == ENQ_INSERTED
    claimed = ob.claim()
    assert [row.authorization_id for row in claimed] == ["gwa-now"]
    delayed = ob.get("gwa-delayed", "settle")
    assert delayed is not None
    assert delayed.status == "pending"
    assert delayed.lease_owner is None


def test_enqueue_refresh_does_not_overwrite_an_actively_leased_row() -> None:
    """codex #113 finding 2: a claimed row stays status='pending' while a drain
    applies it, so a retry-enqueue must NOT overwrite its frozen inputs mid-drain."""
    store, _db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-11", cost=1000))
    [job] = ob.claim(lease_seconds=300)  # a drain worker now owns it
    # The enclave re-delivers with corrected actuals while the drain holds the lease.
    assert ob.enqueue(_row("gwa-11", cost=8888)) == ENQ_LEASED  # deferred, not terminal
    got = ob.get("gwa-11", "settle")
    assert got.actual_cost_micro == 1000  # unchanged under the active lease
    assert got.lease_owner == job.lease_owner


def test_fake_is_sql_sensitive_dropped_predicate_fails() -> None:
    """MF6 / codex #113 finding 1: the fake must FAIL when a load-bearing SQL
    predicate is dropped, not silently enforce the intended behavior in Python."""
    store, db = make_fake_store()
    _outbox(store).enqueue(_row("gwa-12"))
    # A has_intent query missing `authorization_id=@aid` must FAIL (not count).
    with pytest.raises(AssertionError, match="has_intent"):
        _execute_settle_outbox_sql(
            db, None,
            f"SELECT COUNT(*) FROM tr_settle_outbox WHERE status IN ({_GUARD_STATUS_SQL})",  # noqa: S608
            {"aid": "gwa-12"},
        )
    # A claim query missing its `leased_until` lease fence must likewise FAIL.
    with pytest.raises(AssertionError, match="claim"):
        _FakeTransaction(db).execute_update(
            "UPDATE tr_settle_outbox SET lease_owner=@owner, leased_until=@lease, "
            "updated_at=@now WHERE authorization_id=@aid AND intent_kind=@kind "
            "AND status='pending'",  # dropped the leased_until fence
            params={"owner": "x", "lease": "z", "now": "z", "aid": "gwa-12", "kind": "settle"},
        )
    # A due query must stay pinned to the sparse sharded index. Accidentally
    # dropping the hint can silently restore the production moving-edge scan.
    with pytest.raises(AssertionError, match="due-scan-index"):
        _execute_settle_outbox_sql(
            db,
            None,
            f"SELECT {', '.join(OUTBOX_COLUMNS)} FROM tr_settle_outbox "  # noqa: S608
            "WHERE queue_shard IS NOT NULL AND next_attempt_at IS NOT NULL "
            "AND status='pending' AND next_attempt_at <= @now "
            "ORDER BY next_attempt_at LIMIT @limit",
            {"now": "z", "limit": 10},
        )
    # A mark query missing the PK key predicate must FAIL — real Spanner would
    # update every matching pending row, not the single pk (codex #113 re-review).
    with pytest.raises(AssertionError, match="mark"):
        _FakeTransaction(db).execute_update(
            "UPDATE tr_settle_outbox SET status=@status, attempts=@attempts, "
            "last_error=@err, next_attempt_at=@next_at, lease_owner=NULL, "
            "leased_until=NULL, updated_at=@now WHERE status='pending'",  # dropped the PK
            params={"status": "done", "attempts": 1, "err": None, "next_at": None,
                    "now": "z", "aid": "gwa-12", "kind": "settle"},
        )
    # Symmetric coverage for the other two UPDATE handlers missing the PK filter.
    with pytest.raises(AssertionError, match="refresh"):
        _FakeTransaction(db).execute_update(
            "UPDATE tr_settle_outbox SET settle_origin=@settle_origin, "
            "reservation_id=@reservation_id, actual_cost_micro=@actual_cost_micro, "
            "selected_endpoint_id=@selected_endpoint_id, model_id=@model_id, "
            "selected_usage_type=@selected_usage_type, settle_body=@settle_body, "
            "updated_at=@now WHERE status='pending' "
            "AND (leased_until IS NULL OR leased_until < @now)",  # dropped the PK
            params={"settle_origin": "typed", "reservation_id": None,
                    "actual_cost_micro": 1, "selected_endpoint_id": None, "model_id": None,
                    "selected_usage_type": None, "settle_body": None, "now": "z",
                    "authorization_id": "gwa-12", "intent_kind": "settle"},
        )
    with pytest.raises(AssertionError, match="claim"):
        _FakeTransaction(db).execute_update(
            "UPDATE tr_settle_outbox SET lease_owner=@owner, leased_until=@lease, "
            "updated_at=@now WHERE status='pending' "
            "AND (leased_until IS NULL OR leased_until < @now)",  # dropped the PK
            params={"owner": "x", "lease": "z", "now": "z", "aid": "gwa-12", "kind": "settle"},
        )
    # A release without its owner fence would free another worker's live claim.
    with pytest.raises(AssertionError, match="release"):
        _FakeTransaction(db).execute_update(
            "UPDATE tr_settle_outbox SET lease_owner=NULL, leased_until=NULL, "
            "updated_at=@now WHERE authorization_id=@aid AND intent_kind=@kind "
            "AND status='pending'",  # dropped the owner fence
            params={"now": "z", "aid": "gwa-12", "kind": "settle", "owner": "x"},
        )
    with pytest.raises(AssertionError, match="release"):
        _FakeTransaction(db).execute_update(
            "UPDATE tr_settle_outbox SET lease_owner=NULL, leased_until=NULL, "
            "updated_at=@now WHERE status='pending' AND lease_owner=@owner",  # dropped the PK
            params={"now": "z", "aid": "gwa-12", "kind": "settle", "owner": "x"},
        )
    with pytest.raises(AssertionError, match="release"):
        _FakeTransaction(db).execute_update(
            "UPDATE tr_settle_outbox SET lease_owner=NULL, leased_until=NULL, "
            "updated_at=@now WHERE authorization_id=@aid AND intent_kind=@kind "
            "AND lease_owner=@owner",  # dropped the pending-only guard
            params={"now": "z", "aid": "gwa-12", "kind": "settle", "owner": "x"},
        )


def test_has_intent_freezes_on_pending_and_dead_only() -> None:
    store, db = make_fake_store()
    ob = _outbox(store)
    assert ob.has_intent("absent") is False
    ob.enqueue(_row("gwa-9"))
    assert ob.has_intent("gwa-9") is True  # pending freezes
    ob.mark("gwa-9", "settle", done=True)
    assert ob.has_intent("gwa-9") is False  # done does NOT freeze (charge applied)
    # dead freezes (drain gave up, human must resolve).
    ob.enqueue(_row("gwa-10"))
    for _ in range(8):
        ob.mark("gwa-10", "settle", done=False, max_attempts=8)
    assert ob.get("gwa-10", "settle").status == "dead"
    assert ob.has_intent("gwa-10") is True
    # release_approved (human ok'd freeing) does NOT freeze.
    db.settle_outbox[("gwa-10", "settle")]["status"] = "release_approved"
    assert ob.has_intent("gwa-10") is False


def test_outbox_schema_uses_generated_shard_and_sparse_due_index() -> None:
    root = Path(__file__).parents[1]
    migration = (root / "scripts/deploy/migrate_typed_counters.sh").read_text()
    retirement = (
        root / "scripts/deploy/retire_settle_outbox_hot_index.sh"
    ).read_text()
    workflow = (root / ".github/workflows/deploy-production.yml").read_text()

    assert "queue_shard INT64 NOT NULL AS (" in migration
    assert "FARM_FINGERPRINT(CONCAT(authorization_id, '#', intent_kind))" in migration
    assert "CREATE NULL_FILTERED INDEX tr_settle_outbox_due_v2" in migration
    assert "ON tr_settle_outbox (queue_shard, next_attempt_at)" in migration
    assert "CREATE INDEX tr_settle_outbox_due ON" not in migration
    assert migration.index(
        "wait_generated_column_committed tr_settle_outbox queue_shard"
    ) < migration.index("CREATE NULL_FILTERED INDEX tr_settle_outbox_due_v2")
    assert migration.index("wait_index_read_write tr_settle_outbox_due_v2") > (
        migration.index("CREATE NULL_FILTERED INDEX tr_settle_outbox_due_v2")
    )
    assert "index_state='READ_WRITE'" in retirement
    assert retirement.index("tr_settle_outbox_due_v2") < retirement.index(
        "DROP INDEX tr_settle_outbox_due"
    )
    assert retirement.index("queue_shard IS NULL") < retirement.index(
        "DROP INDEX tr_settle_outbox_due"
    )
    assert workflow.index("Smoke test prod") < workflow.index(
        "Retire legacy settle-outbox hotspot index"
    )


def test_expired_lease_with_stale_owner_is_stolen_and_stale_worker_fenced() -> None:
    """Crash recovery under the strict fence (#355): reclamation depends on
    lease EXPIRY, not owner nullability. A crashed worker's row (owner still
    set, lease expired) must be re-claimable, the steal must rewrite the owner,
    and the stale worker's late mark must then lose the exact-match fence."""
    store, db = make_fake_store()
    ob = _outbox(store)
    ob.enqueue(_row("gwa-crash", cost=100))
    [job_a] = ob.claim(lease_seconds=300)
    stale_owner = job_a.lease_owner
    assert stale_owner is not None

    # Worker A "crashes": its lease expires with the owner still on the row.
    db.settle_outbox[("gwa-crash", "settle")]["leased_until"] = (
        "2000-01-01T00:00:00Z"
    )

    [job_b] = ob.claim(lease_seconds=300)
    assert job_b.lease_owner is not None
    assert job_b.lease_owner != stale_owner

    # A wakes up late: exact-match fence rejects it against B's ownership.
    assert ob.mark("gwa-crash", "settle", done=True, lease_owner=stale_owner) is None
    assert ob.get("gwa-crash", "settle").status == "pending"

    # B, the legitimate owner, resolves normally.
    assert (
        ob.mark("gwa-crash", "settle", done=True, lease_owner=job_b.lease_owner)
        == "done"
    )


def test_mark_with_park_seconds_preserves_attempts_and_distinguishes_supersession(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mark(done=False, park_seconds=...) leaves attempts unchanged, schedules
    next_attempt_at ahead, and returns 'parked', while superseded inputs still
    release the claim and return 'pending'."""
    from trusted_router import storage_gcp_settle_outbox as mod

    store, db = make_fake_store()
    ob = _outbox(store)
    monkeypatch.setattr(mod, "_iso_now", lambda: "2026-10-06T04:00:00Z")

    ob.enqueue(_row("gwa-park-mark"))
    db.settle_outbox[("gwa-park-mark", "settle")]["attempts"] = 7
    [job] = ob.claim(lease_seconds=300)
    assert job.lease_owner is not None

    with pytest.raises(ValueError, match="park_seconds"):
        ob.mark("gwa-park-mark", "settle", done=True, lease_owner=job.lease_owner, park_seconds=300)
    with pytest.raises(ValueError, match="park_seconds"):
        ob.mark(
            "gwa-park-mark", "settle", done=False, force_dead=True,
            lease_owner=job.lease_owner, park_seconds=300,
        )

    status = ob.mark(
        "gwa-park-mark",
        "settle",
        done=False,
        error="fast path undecided for over three hours",
        lease_owner=job.lease_owner,
        expected_intent_inputs=mod.frozen_intent_inputs(job),
        park_seconds=300,
    )
    assert status == "parked"
    live = ob.get("gwa-park-mark", "settle")
    assert live is not None
    assert live.status == "pending"
    assert live.attempts == 7
    assert live.lease_owner is None
    assert live.leased_until is None
    assert live.last_error == "fast path undecided for over three hours"
    assert live.next_attempt_at == "2026-10-06T04:05:00Z"

    # Superseded frozen inputs release as 'pending' and preserve the live note.
    db.settle_outbox[("gwa-park-mark", "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [job_b] = ob.claim(lease_seconds=300)
    assert job_b.lease_owner is not None
    db.settle_outbox[("gwa-park-mark", "settle")]["last_error"] = "replacement note"
    superseded_status = ob.mark(
        "gwa-park-mark",
        "settle",
        done=False,
        error="fast path undecided for over three hours",
        lease_owner=job_b.lease_owner,
        expected_intent_inputs=("stale",),
        park_seconds=300,
    )
    assert superseded_status == "pending"
    after = ob.get("gwa-park-mark", "settle")
    assert after is not None
    assert after.status == "pending"
    assert after.attempts == 7
    assert after.lease_owner is None
    assert after.last_error == "replacement note"
    assert after.next_attempt_at == "2020-01-01T00:00:00Z"
