"""The fake transaction must give every statement ONE consistent row view.

Real Spanner read-write transactions are serializable: a concurrent commit
that invalidates what a transaction already read surfaces as Aborted at
commit time — never as a row changing value between two statements of the
same transaction. The fake models that with version validation at commit
plus row snapshots pinned at first read.

Without the pinned snapshots, a commit landing between a plan read and its
guarded DML made the guard evaluate against FRESHER state than the plan —
a mid-transaction inconsistency real Spanner cannot produce. Production's
rebalance turned exactly that into a phantom _RebalanceInvariantError
("credit shard changed or disappeared during rebalance"), seen as a rare
credit-shard stress flake under coverage on CI.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.fakes.spanner import make_fake_store

_DONOR_TRANSFER_SQL = (
    "UPDATE tr_credit_balance SET total_credits=total_credits-@move "
    "WHERE workspace_id=@ws AND shard=@donor "
    "AND (total_credits-total_usage-reserved)>=@move"
)


def _seed_shard(db, ws: str, shard: int, credits: int, usage: int) -> None:
    db.typed.setdefault("tr_credit_balance", {})[(ws, shard)] = {
        "workspace_id": ws,
        "shard": shard,
        "total_credits": credits,
        "total_usage": usage,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }


def test_guarded_dml_sees_the_txn_pinned_view_and_conflict_aborts() -> None:
    store, db = make_fake_store()
    ws = "ws-txn-consistency"
    _seed_shard(db, ws, 0, credits=1_000, usage=0)

    pk = (ws, 0)
    attempts: list[int] = []

    def txn_body(txn):
        attempt = len(attempts)
        attempts.append(attempt)
        # Statement 1: the "plan read" pins the row (headroom 1000).
        rec = txn._typed_current("tr_credit_balance", pk)
        assert rec is not None
        if attempt == 0:
            assert rec["total_usage"] == 0
            # A concurrent transaction commits a usage bump between the plan
            # read and the guarded DML (headroom drops to 400).
            committed = db.typed["tr_credit_balance"][pk]
            committed["total_usage"] = 600
            db.typed_versions[("tr_credit_balance", pk)] = (
                db.typed_versions.get(("tr_credit_balance", pk), 0) + 1
            )
        # Statement 2: guarded DML planned against the FIRST read. On attempt 0
        # it must evaluate against the pinned view (headroom 1000) and succeed
        # in-txn; the external commit then surfaces as an ABORT at commit, not
        # as a mid-txn guard failure. On the retry the fresh read sees usage
        # 600 and a smaller move still fits.
        move = 500 if attempt == 0 else 300
        updated = txn.execute_update(
            _DONOR_TRANSFER_SQL,
            params={"move": move, "ws": ws, "donor": 0},
            param_types=None,
        )
        assert updated == 1, (
            f"attempt {attempt}: guarded DML must see the transaction's pinned "
            "view; a mid-txn guard failure is a phantom real Spanner cannot "
            "produce"
        )
        return updated

    assert db.run_in_transaction(txn_body) == 1
    # The conflict was surfaced as serializable abort-and-retry.
    assert len(attempts) == 2
    assert db.aborts == 1
    # Final state composes BOTH writes: the concurrent usage bump and the
    # retry's smaller transfer, with no lost update in either direction.
    final = db.typed["tr_credit_balance"][pk]
    assert final["total_usage"] == 600
    assert final["total_credits"] == 700


def test_repeat_read_in_one_txn_is_stable_despite_concurrent_commit() -> None:
    store, db = make_fake_store()
    ws = "ws-repeat-read"
    _seed_shard(db, ws, 0, credits=1_000, usage=0)
    pk = (ws, 0)
    ran = {"n": 0}

    def txn_body(txn):
        ran["n"] += 1
        if ran["n"] > 1:
            # Retry after the abort: fresh view, no further interference.
            return txn._typed_current("tr_credit_balance", pk)["total_usage"]
        first = txn._typed_current("tr_credit_balance", pk)
        committed = db.typed["tr_credit_balance"][pk]
        committed["total_usage"] = 999
        db.typed_versions[("tr_credit_balance", pk)] = (
            db.typed_versions.get(("tr_credit_balance", pk), 0) + 1
        )
        second = txn._typed_current("tr_credit_balance", pk)
        assert second["total_usage"] == first["total_usage"] == 0, (
            "repeatable read violated: one transaction observed two states"
        )
        return second["total_usage"]

    # The read-only body still aborts at commit (version drift) and retries.
    assert db.run_in_transaction(txn_body) == 999
    assert db.aborts == 1


def test_mf2_guard_zero_count_aborts_when_enqueue_commits_before_claim() -> None:
    """The MF2 lost-charge interlock's actual serialization race.

    settle_atomic's in-txn guard count reads an authorization's outbox rows —
    including their ABSENCE. If an enqueue commits between the zero-count and
    the claim commit, real Spanner aborts the claim; per-row versions cannot
    express "no row existed", so the fake tracks a per-authorization range
    version. Without it, the claim committed against a guard it never saw."""
    from trusted_router.storage_gcp_settle_outbox import GUARD_COUNT_SQL

    store, db = make_fake_store()
    aid = "gwa-mf2-race"
    counts: list[int] = []

    def txn_body(txn):
        attempt = len(counts)
        rows = list(
            txn.execute_sql(GUARD_COUNT_SQL, params={"aid": aid}, param_types=None)
        )
        counts.append(int(rows[0][0]))
        if attempt == 0:
            assert counts[0] == 0, "precondition: no guard row at first read"
            # Concurrent enqueue commits AFTER the zero-count, BEFORE our commit.
            pk = (aid, "settle")
            db.settle_outbox[pk] = {
                "authorization_id": aid,
                "intent_kind": "settle",
                "status": "pending",
            }
            db._global_version += 1
            db.settle_outbox_versions[pk] = db._global_version
            db.settle_outbox_auth_versions[aid] = db._global_version
        # Stand-in for the reservation claim write: any buffered write makes
        # this a read-write commit subject to validation.
        txn.pending_writes.append(
            (
                "update_typed",
                "tr_credit_balance",
                ("ws-mf2", 0),
                {
                    "workspace_id": "ws-mf2",
                    "shard": 0,
                    "total_credits": 1,
                    "total_usage": 0,
                    "reserved": 0,
                },
            )
        )
        return counts[-1]

    # The retry must OBSERVE the enqueue the first attempt raced with.
    assert db.run_in_transaction(txn_body) == 1
    assert counts == [0, 1]
    assert db.aborts == 1


def test_concurrent_grant_after_receipt_read_retries_without_double_credit(monkeypatch) -> None:
    from trusted_router import storage_gcp
    from trusted_router.typed_balance import live_credit_summary

    store, db = make_fake_store()
    user = store.ensure_user('grant-race@example.com', trial_credit_microdollars=30_000,
                             social_rewards_issuer='primary')
    enrollment = store.get_social_reward_enrollment(user.id)
    assert enrollment is not None
    workspace_id = enrollment.workspace_id
    event_id = 'grant-race:github'
    original = storage_gcp.insert_credit_trust_event
    raced = False

    def insert_with_competing_commit(transaction, param_types, event):
        nonlocal raced
        if event.event_id == event_id and not raced:
            raced = True
            assert store.credit_workspace_once(
                workspace_id, 30_000, event_id, required_owner_user_id=user.id,
            )
        return original(transaction, param_types, event)

    monkeypatch.setattr(storage_gcp, 'insert_credit_trust_event', insert_with_competing_commit)
    aborts_before = db.aborts
    assert not store.credit_workspace_once(
        workspace_id, 30_000, event_id, required_owner_user_id=user.id,
    )
    assert raced
    assert db.aborts == aborts_before + 1
    assert store.has_credit_grant(workspace_id, event_id)
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None and summary['total_credits'] == 60_000

    # A genuinely duplicate insert on a fresh transaction must still fail.
    import pytest

    from tests.fakes.spanner import FakeAlreadyExists

    record = db.typed['tr_trust_event'][(workspace_id, event_id)]
    with pytest.raises(FakeAlreadyExists):
        db.run_in_transaction(lambda txn: txn.execute_update(
            'INSERT INTO tr_trust_event', params=record, param_types=None,
        ))


def test_concurrent_credit_movement_after_marker_read_retries_without_already_exists(
    monkeypatch,
) -> None:
    """Stale absent-marker read + concurrent movement insert aborts; fresh duplicate raises."""
    import pytest

    from tests.fakes.spanner import FakeAlreadyExists
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.typed_balance import live_credit_summary

    store, db = make_fake_store()
    workspace = store.create_workspace(owner_user_id="owner", name="movement-race")
    assert store.credit_workspace_once(workspace.id, 200, "evt-movement-race-fund")
    event_id = "auction_hold:movement-race"
    original = SpannerStore._insert_credit_movement_tx
    raced = False

    def insert_with_competing_debit(self, transaction, *args, **kwargs):
        nonlocal raced
        if kwargs.get("movement_id") == event_id and not raced:
            raced = True
            assert (
                store.debit_workspace_guarded(
                    workspace.id,
                    60,
                    event_id,
                    kind="auction_hold",
                    remember_refusal=True,
                )
                == "accepted"
            )
        return original(self, transaction, *args, **kwargs)

    monkeypatch.setattr(SpannerStore, "_insert_credit_movement_tx", insert_with_competing_debit)

    aborts_before = db.aborts
    answer = store.debit_workspace_guarded(
        workspace.id,
        60,
        event_id,
        kind="auction_hold",
        remember_refusal=True,
    )

    assert raced
    assert answer == "duplicate"
    assert db.aborts == aborts_before + 1
    summary = live_credit_summary(workspace.id, store=store)
    assert summary is not None and summary["available"] == 140
    movements = store.list_credit_movements(workspace.id)
    assert [(m.movement_id, m.amount_microdollars) for m in movements] == [(event_id, -60)]

    # Genuine duplicate inserts on a fresh read must still raise FakeAlreadyExists:
    # both when the transaction did not read the marker and when it read the committed marker.
    existing = db.typed["tr_credit_movement"][(workspace.id, event_id)]
    dup_params = {
        "account_id": existing["account_id"],
        "movement_id": existing["movement_id"],
        "kind": existing["kind"],
        "amount": existing["amount_microdollars"],
        "counterparty": existing["counterparty_account_id"],
        "custom_model_id": existing["custom_model_id"],
        "authorization_id": existing["authorization_id"],
        "created_at": existing["created_at"],
    }
    with pytest.raises(FakeAlreadyExists):
        db.run_in_transaction(
            lambda txn: txn.execute_update(
                "INSERT INTO tr_credit_movement",
                params=dup_params,
                param_types=None,
            )
        )

    def fresh_read_then_duplicate_insert(txn):
        assert store._read_entity_tx(txn, "stripe_event", event_id, dict) is not None
        return txn.execute_update(
            "INSERT INTO tr_credit_movement",
            params=dup_params,
            param_types=None,
        )

    with pytest.raises(FakeAlreadyExists):
        db.run_in_transaction(fresh_read_then_duplicate_insert)


def test_commit_observers_receive_nested_commits_in_sequence_order() -> None:
    """Nested commits triggered inside an observer queue behind the current delivery."""
    _store, db = make_fake_store()
    seen_first: list[int] = []
    seen_second: list[int] = []

    def obs_first(event) -> None:
        seen_first.append(event.seq)
        if event.seq == 1:
            with db.batch() as batch:
                batch.insert_or_update(
                    table="tr_entities",
                    columns=("kind", "id", "body"),
                    values=[("note", "n2", "{}")],
                )
        elif event.seq == 2:
            def nested_txn(txn) -> None:
                txn.insert_or_update(
                    table="tr_entities",
                    columns=("kind", "id", "body"),
                    values=[("note", "n3", "{}")],
                )

            db.run_in_transaction(nested_txn)

    def obs_second(event) -> None:
        seen_second.append(event.seq)

    with db.observe_commits(obs_first), db.observe_commits(obs_second):
        with db.batch() as batch:
            batch.insert_or_update(
                table="tr_entities",
                columns=("kind", "id", "body"),
                values=[("note", "n1", "{}")],
            )

    assert seen_first == [1, 2, 3]
    assert seen_second == [1, 2, 3]


def test_throwing_commit_observer_does_not_hide_commit_from_other_observers() -> None:
    """An exception in an earlier observer still lets later observers see committed rows."""
    import pytest

    _store, db = make_fake_store()
    seen_second: list[int] = []
    seen_third: list[int] = []
    should_fail = [True]

    def obs_fail(event) -> None:
        if should_fail[0] and event.seq == 1:
            raise RuntimeError("observer failure")

    def obs_second(event) -> None:
        seen_second.append(event.seq)
        if event.seq == 1:
            with db.batch() as batch:
                batch.insert_or_update(
                    table="tr_entities",
                    columns=("kind", "id", "body"),
                    values=[("note", "n2", "{}")],
                )

    def obs_third(event) -> None:
        seen_third.append(event.seq)

    with db.observe_commits(obs_fail), db.observe_commits(obs_second), db.observe_commits(obs_third):
        with pytest.raises(RuntimeError, match="observer failure"):
            with db.batch() as batch:
                batch.insert_or_update(
                    table="tr_entities",
                    columns=("kind", "id", "body"),
                    values=[("note", "n1", "{}")],
                )
        should_fail[0] = False
        with db.batch() as batch:
            batch.insert_or_update(
                table="tr_entities",
                columns=("kind", "id", "body"),
                values=[("note", "n3", "{}")],
            )

    assert ("note", "n1") in db.rows and ("note", "n2") in db.rows and ("note", "n3") in db.rows
    assert seen_second == [1, 2, 3]
    assert seen_third == [1, 2, 3]


def test_fake_mutations_accept_one_shot_iterables_with_updated_at() -> None:
    """Mutation helpers materialize one-shot iterables once so rows and updated_at writes are both kept."""
    import datetime as dt

    _store, db = make_fake_store()
    ts1 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    ts2 = dt.datetime(2026, 10, 6, 0, 0, 2, tzinfo=dt.UTC)
    events: list = []
    with db.observe_commits(events.append):
        with db.batch() as batch:
            batch.insert_or_update(
                table="tr_entities",
                columns=("kind", "id", "body", "updated_at"),
                values=iter([("workspace", "ws-iter", "{}", ts1)]),
            )
            batch.insert(
                table="tr_credit_balance",
                columns=("workspace_id", "shard", "total_credits", "total_usage", "reserved", "updated_at"),
                values=(row for row in [("ws-iter", 0, 10, 0, 0, ts1)]),
            )

        def txn_ops(txn) -> None:
            txn.insert_or_update(
                table="tr_entities",
                columns=("kind", "id", "body", "updated_at"),
                values=iter([("workspace", "ws-iter-2", "{}", ts2)]),
            )
            txn.insert(
                table="tr_credit_balance",
                columns=("workspace_id", "shard", "total_credits", "total_usage", "reserved", "updated_at"),
                values=iter([("ws-iter-2", 0, 20, 0, 0, ts2)]),
            )
            txn.update(
                table="tr_credit_balance",
                columns=("workspace_id", "shard", "total_credits", "updated_at"),
                values=iter([("ws-iter", 0, 15, ts2)]),
            )

        db.run_in_transaction(txn_ops)

    assert ("workspace", "ws-iter") in db.rows and ("workspace", "ws-iter-2") in db.rows
    assert db.typed["tr_credit_balance"][("ws-iter", 0)]["total_credits"] == 15
    assert db.typed["tr_credit_balance"][("ws-iter-2", 0)]["total_credits"] == 20
    assert len(events) == 2
    assert events[0].updated_at_writes == (
        ("tr_entities", ("workspace", "ws-iter"), ts1),
        ("tr_credit_balance", ("ws-iter", 0), ts1),
    )
    assert events[1].updated_at_writes == (
        ("tr_entities", ("workspace", "ws-iter-2"), ts2),
        ("tr_credit_balance", ("ws-iter-2", 0), ts2),
        ("tr_credit_balance", ("ws-iter", 0), ts2),
    )


def test_commit_observer_capture_runs_at_boundary_and_isolates_events() -> None:
    """Capture runs synchronously at commit before queuing, isolates metadata, and copies staged writes."""
    import threading

    import pytest

    _store, db = make_fake_store()
    tls = threading.local()
    tls.label = "initial"

    def _commit_note(name: str, payload: dict[str, list[int]] | None = None) -> None:
        def _txn(txn) -> None:
            txn.insert_or_update(table="tr_entities", columns=("kind", "id", "body"), values=[("note", name, "{}")])
            if payload is not None:
                txn.pending_writes.append(("insert_analytics_outbox", payload))
                payload["items"].append(99)  # mutated before commit

        db.run_in_transaction(_txn)

    # 1. Reentrant observer and reentrant capture preserve FIFO order and commit-boundary metadata.
    delivered: list[tuple[str, int, object, list[int] | None]] = []
    staged: dict[str, list[int]] = {"items": [1]}

    def _trigger_obs(event) -> None:
        delivered.append(("trigger", event.seq, event.metadata, None))
        if event.seq == 1:
            prev = tls.label
            tls.label = "nested-from-observer"
            try:
                _commit_note("n2")
            finally:
                tls.label = prev
            # Mutate the staged dict before queued delivery reaches _late_obs.
            staged["items"].append(222)
        elif event.seq == 2:
            prev = tls.label
            tls.label = "after-nested"
            try:
                pass
            finally:
                tls.label = prev

    def _cap_with_reentry(event) -> str:
        val = str(tls.label)
        if event.seq == 2:
            prev = tls.label
            tls.label = "nested-from-capture"
            try:
                _commit_note("n3")
            finally:
                tls.label = prev
        return val

    def _late_obs(event) -> None:
        items = None
        for op in event.writes:
            if op[0] == "insert_analytics_outbox":
                items = list(op[1]["items"])
        delivered.append(("late", event.seq, event.metadata, items))

    with db.observe_commits(_trigger_obs, capture=lambda _ev: f"t:{tls.label}"):
        with db.observe_commits(_late_obs, capture=_cap_with_reentry):
            tls.label = "outer-1"
            _commit_note("n1", staged)
            tls.label = "after-outer"

    assert [d[:3] for d in delivered if d[0] == "trigger"] == [
        ("trigger", 1, "t:outer-1"),
        ("trigger", 2, "t:nested-from-observer"),
        ("trigger", 3, "t:nested-from-capture"),
    ]
    assert [d for d in delivered if d[0] == "late"] == [
        ("late", 1, "outer-1", [1, 99]),
        ("late", 2, "nested-from-observer", None),
        ("late", 3, "nested-from-capture", None),
    ]

    # 2. Duplicate observer registrations isolate metadata, including capture=None nested inside capture=cap1.
    dup_seen: list[tuple[int, object]] = []

    def _same_obs(event) -> None:
        dup_seen.append((event.seq, event.metadata))

    with db.observe_commits(_same_obs, capture=lambda _ev: "cap1"):
        with db.observe_commits(_same_obs, capture=lambda _ev: "cap2"):
            with db.observe_commits(_same_obs):
                _commit_note("n4")
        # Exiting the capture=None inner registration must not drop cap1 on the outer one.
        _commit_note("n5")

    assert dup_seen == [(4, "cap1"), (4, "cap2"), (4, None), (5, "cap1")]

    # 3. A throwing capture does not deprive later observers of the commit or nested commits.
    after_err: list[tuple[int, object]] = []
    fail_once = [True]

    def _bad_cap(event) -> object:
        if fail_once[0]:
            fail_once[0] = False
            raise RuntimeError("capture failure")
        return f"ok:{event.seq}"

    with db.observe_commits(lambda _ev: after_err.append((-1, None)), capture=_bad_cap):
        with db.observe_commits(lambda ev: after_err.append((ev.seq, ev.metadata)), capture=lambda ev: f"good:{ev.seq}"):
            with pytest.raises(RuntimeError, match="capture failure"):
                _commit_note("n6")
            _commit_note("n7")

    assert after_err == [(6, "good:6"), (-1, None), (7, "good:7")]

    # 4. Bound methods (distinct instances comparing equal) and custom __eq__ callables remove by token only.
    class _Recorder:
        def __init__(self) -> None:
            self.seen: list[tuple[str, object]] = []

        def on_commit(self, event) -> None:
            key = next(op[3] for op in event.writes if op[0] == "upsert")
            self.seen.append((key, event.metadata))

    rec = _Recorder()
    assert rec.on_commit == rec.on_commit and rec.on_commit is not rec.on_commit
    with db.observe_commits(rec.on_commit, capture=lambda _ev: "outer"):
        _commit_note("bm1")
        with db.observe_commits(rec.on_commit, capture=lambda _ev: "inner"):
            _commit_note("bm2")
        _commit_note("bm3")
    assert rec.seen == [("bm1", "outer"), ("bm2", "outer"), ("bm2", "inner"), ("bm3", "outer")]

    class _AlwaysEqualCallable:
        def __init__(self, label: str) -> None:
            self.label = label

        def __eq__(self, other: object) -> bool:
            return isinstance(other, _AlwaysEqualCallable)

        def __call__(self, *_args: object) -> str:
            return self.label

    outer_res = _AlwaysEqualCallable("outer-owner")
    inner_res = _AlwaysEqualCallable("inner-owner")
    owners_seen: list[tuple[str, object]] = []
    with db.observe_commits(lambda ev: owners_seen.append((ev.writes[0][3], ev.owner))):
        with db.transaction_owners(outer_res):
            _commit_note("ow1")
            with db.transaction_owners(inner_res):
                _commit_note("ow2")
            _commit_note("ow3")
    assert owners_seen == [("ow1", "outer-owner"), ("ow2", "inner-owner"), ("ow3", "outer-owner")]

    hooks_seen: list[str] = []

    class _EqualHook:
        def __init__(self, label: str) -> None:
            self.label = label

        def __eq__(self, other: object) -> bool:
            return isinstance(other, _EqualHook)

        def __call__(self, _run_id: object, _fn: object, _tag: object) -> None:
            hooks_seen.append(self.label)

    with db.on_transaction_run(_EqualHook("h-outer")):
        with db.on_transaction_run(_EqualHook("h-inner")):
            db.run_in_transaction(lambda _tx: None)
        db.run_in_transaction(lambda _tx: None)
    assert hooks_seen == ["h-outer", "h-inner", "h-outer"]

    # 5. prepend=True hooks enter ahead of earlier hooks, and run hooks enter before owner resolvers.
    order: list[str] = []
    with db.on_transaction_run(lambda _rid, _fn, _tag: order.append("earlier-hook")):
        with db.transaction_owners(lambda _fn, _tag: order.append("resolver") or None):
            with db.on_transaction_run(lambda _rid, _fn, _tag: order.append("prepended-hook"), prepend=True):
                db.run_in_transaction(lambda _tx: order.append("fn"))
    assert order == ["prepended-hook", "earlier-hook", "resolver", "fn"]

    # 6. phase="capture" hooks enter FIFO ahead of any phase="run" hook (even later prepend=True) and reject prepend=True.
    cap_order: list[str] = []
    with (
        db.on_transaction_run(lambda _rid, _fn, _tag: cap_order.append("run-early")),
        db.on_transaction_run(lambda _rid, _fn, _tag: cap_order.append("cap-1"), phase="capture"),
        db.on_transaction_run(lambda _rid, _fn, _tag: cap_order.append("cap-2"), phase="capture"),
        db.on_transaction_run(lambda _rid, _fn, _tag: cap_order.append("run-prepend-late"), prepend=True),
        db.transaction_owners(lambda _fn, _tag: cap_order.append("resolver") or None),
    ):
        db.run_in_transaction(lambda _tx: cap_order.append("fn"))
        with db.batch():
            cap_order.append("batch")
    assert cap_order == [
        "cap-1", "cap-2", "run-prepend-late", "run-early", "resolver", "fn",
        "cap-1", "cap-2", "run-prepend-late", "run-early", "batch",
    ]
    with pytest.raises(ValueError, match="capture"):
        with db.on_transaction_run(lambda *_a: None, phase="capture", prepend=True):
            pass
    with pytest.raises(ValueError, match="phase"):
        with db.on_transaction_run(lambda *_a: None, phase="unknown"):  # type: ignore[arg-type]
            pass


def test_capture_phase_depth_tracks_nested_capture_entries() -> None:
    """capture_phase_depth distinguishes outermost capture hooks (1) from nested runs started inside them (>=2)."""
    from contextlib import contextmanager

    from tests.fakes.spanner import FakeSpannerDatabase

    db = FakeSpannerDatabase()
    assert db.capture_phase_depth() == 0
    seen: list[tuple[str, int]] = []
    fired = [False]

    @contextmanager
    def _cap_outer(_rid: object, _fn: Any, _tag: str | None) -> Any:
        seen.append(("cap1", db.capture_phase_depth()))
        if not fired[0]:
            fired[0] = True
            db.run_in_transaction(lambda _tx: seen.append(("nested_fn", db.capture_phase_depth())))
            with db.batch():
                seen.append(("nested_batch", db.capture_phase_depth()))
        yield

    def _resolver(_fn: Any, _tag: str | None) -> str | None:
        seen.append(("resolver", db.capture_phase_depth()))
        return None

    with (
        db.on_transaction_run(_cap_outer, phase="capture"),
        db.on_transaction_run(lambda _rid, _fn, _tag: seen.append(("cap2", db.capture_phase_depth())), phase="capture"),
        db.on_transaction_run(lambda _rid, _fn, _tag: seen.append(("run", db.capture_phase_depth()))),
        db.transaction_owners(_resolver),
    ):
        db.run_in_transaction(lambda _tx: seen.append(("outer_fn", db.capture_phase_depth())))
    assert db.capture_phase_depth() == 0
    assert seen == [
        ("cap1", 1),
        ("cap1", 2), ("cap2", 2), ("run", 1), ("resolver", 1), ("nested_fn", 1),
        ("cap1", 2), ("cap2", 2), ("run", 1), ("nested_batch", 1),
        ("cap2", 1), ("run", 0), ("resolver", 0), ("outer_fn", 0),
    ], seen

    # Depth is restored if a capture hook raises.
    def _boom(_rid: object, _fn: Any, _tag: str | None) -> None:
        assert db.capture_phase_depth() == 1
        raise RuntimeError("capture boom")

    with db.on_transaction_run(_boom, phase="capture"):
        with pytest.raises(RuntimeError, match="capture boom"):
            db.run_in_transaction(lambda _tx: None)
    assert db.capture_phase_depth() == 0
