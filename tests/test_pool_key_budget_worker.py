"""The ledger worker books Pool orders to the placing key's limits.

A real order book (PostgreSQL) and the in-memory store: the key's counters
must follow the order from hold to release, through refusals, partial and
full fills, and closes that fail.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from tests.test_token_auction_ledger import (
    LedgerEnv,
    _create_env,
    _destroy_env,
    _setup_grade_and_offer,
    admin_conn,  # noqa: F401 - fixture
    pg_dsn,  # noqa: F401 - fixture
)
from trusted_router.storage import InMemoryStore
from trusted_router.storage_models import ApiKey
from trusted_router.token_auction import book as book_mod
from trusted_router.token_auction.book import (
    MAX_ORDER_ID_BYTES,
    AuctionBook,
    KeyHoldUnavailable,
    OutboxKind,
    key_hold_idempotency_key,
    key_release_idempotency_key,
)
from trusted_router.token_auction.ledger import (
    AUCTION_HOLD_KIND,
    AuctionLedgerWorker,
    DrainReport,
    HoldOutcome,
    KindReport,
    StoreAuctionLedger,
    _validate_release,
    hold_event_id,
)
from trusted_router.token_auction.lifecycle import OrderStatus
from trusted_router.token_auction.pricing import usage_cost_microdollars
from trusted_router.typed_balance import live_credit_summary


@pytest.fixture()
def env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[LedgerEnv]:  # noqa: F811
    ledger_env = _create_env(pg_dsn, admin_conn)
    try:
        yield ledger_env
    finally:
        _destroy_env(ledger_env)


def _buyer(store: InMemoryStore, **limits: Any) -> tuple[str, ApiKey]:
    user = store.ensure_user("pool-key-buyer", "pool-key-buyer@example.com")
    ws = str(store.create_workspace(str(user.id), "pool-key-ws", trial_credit_microdollars=0).id)
    assert store.credit_workspace_once(ws, 1_000_000, "seed-pool-key") is True
    _, key = store.create_api_key(workspace_id=ws, creator_user_id=None, name="pool", **limits)
    return ws, key


def _seller(store: InMemoryStore) -> str:
    user = store.ensure_user("pool-key-seller", "pool-key-seller@example.com")
    ws = str(store.create_workspace(str(user.id), "pool-seller", trial_credit_microdollars=0).id)
    assert store.credit_workspace_once(ws, 1, "seed-pool-seller") is True
    return ws


def _available(store: InMemoryStore, ws: str) -> int:
    summary = live_credit_summary(ws, store=store)
    assert summary is not None
    return int(summary["available"])


def _key(store: InMemoryStore, key: ApiKey) -> tuple[int, int]:
    """(reserved, usage): a Pool order is booked as usage, never reserved."""
    current = store.api_keys.keys[key.hash]
    return current.reserved_microdollars, current.usage_microdollars


def _settled(store: InMemoryStore, book: AuctionBook, order_id: str) -> int | None:
    """The cost the key side of an order's hold was closed with, if it was."""
    budget = store._pool_holds[hold_event_id(book.book_id(), order_id)]["pool_budget"]
    actual = budget.get("actual")
    assert actual is None or type(actual) is int
    return actual


class _OlderBookRelease:
    """The real book, except that releases read as a book that predates key
    holds names them: release:<order_id>."""

    def __init__(self, book: AuctionBook) -> None:
        self._book = book

    def __getattr__(self, name: str) -> Any:
        return getattr(self._book, name)

    @staticmethod
    def _older(rows: tuple[Any, ...]) -> tuple[Any, ...]:
        return tuple(
            dataclasses.replace(row, idempotency_key=f"release:{row.order_id}")
            if row.kind is OutboxKind.RELEASE else row
            for row in rows
        )

    def pending_ledger_instructions(self, **kwargs: Any) -> tuple[Any, ...]:
        return self._older(self._book.pending_ledger_instructions(**kwargs))

    def list_order_outbox(self, order_id: str) -> tuple[Any, ...]:
        return self._older(self._book.list_order_outbox(order_id))


def _place(book: AuctionBook, order_id: str, ws: str, key: ApiKey, hold: int, **kw: Any) -> None:
    book.place_order(
        order_id=order_id,
        grade="pro",
        owner=ws,
        batch_id=f"b-{order_id}",
        limit_price=kw.pop("limit_price", 50_000_000),
        quantity=kw.pop("quantity", 1),
        hold_microdollars=hold,
        lifetime_seconds=3600,
        api_key_hash=kw.pop("api_key_hash", key.hash),
        **kw,
    )


def _fill(book: AuctionBook, *, input_tokens: int, output_tokens: int) -> None:
    book.run_round("pro")
    grant = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        fee_bps=1000,
    )


def _release_log(caplog: pytest.LogCaptureFixture, order_id: str) -> str:
    [line] = [
        r.getMessage() for r in caplog.records
        if r.getMessage().startswith("auction_ledger.applied kind=release ")
        and f" order_id={order_id} " in r.getMessage()
    ]
    return line


def test_key_hold_refusal_partial_and_full_fill(
    env: LedgerEnv, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.token_auction.ledger")
    store = InMemoryStore()
    ws, key = _buyer(store, limit_microdollars=100_000)
    book = AuctionBook(env.pool, key_budgets=True)
    _setup_grade_and_offer(
        book, limit_price=30_000_000, max_concurrency=1, seller=_seller(store)
    )
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))

    _place(book, "ord-a", ws, key, 50_000, quantity=2)
    [hold_row] = book.list_order_outbox("ord-a")
    assert hold_row.idempotency_key == key_hold_idempotency_key("ord-a")
    assert worker.drain() == DrainReport(hold=KindReport(applied=1))
    assert _key(store, key) == (0, 50_000)
    assert _available(store, ws) == 950_000

    # The key has 50,000 left: a 60,000 order is refused and moves no money.
    _place(book, "ord-b", ws, key, 60_000)
    assert worker.drain() == DrainReport(hold=KindReport(refused=1), release=KindReport(applied=1))
    refused = book.get_order("ord-b")
    assert refused is not None and refused.state.status is OrderStatus.REJECTED
    assert _key(store, key) == (0, 50_000)
    assert _available(store, ws) == 950_000
    # A refused hold booked nothing to the key, so its release closes nothing.
    assert "ledger_called=False key_settled=False" in _release_log(caplog, "ord-b")

    # Part of ord-a sells, the rest is canceled: the key keeps only the cost.
    _fill(book, input_tokens=10_000, output_tokens=1_000)
    book.cancel_order("ord-a")
    cost = usage_cost_microdollars(30_000_000, input_tokens=10_000, output_tokens=1_000)
    assert 0 < cost < 50_000
    release = [r for r in book.list_order_outbox("ord-a") if r.kind is OutboxKind.RELEASE]
    assert [r.idempotency_key for r in release] == [key_release_idempotency_key("ord-a")]
    assert worker.drain() == DrainReport(charge=KindReport(applied=1), release=KindReport(applied=1))
    assert _key(store, key) == (0, cost)
    assert _available(store, ws) == 1_000_000 - cost
    assert _settled(store, book, "ord-a") == cost
    assert "ledger_called=True key_settled=True" in _release_log(caplog, "ord-a")

    # A hold the fill uses up entirely: no wallet release, the key still closes.
    _place(book, "ord-c", ws, key, cost, limit_price=30_000_000)
    assert worker.drain().hold.applied == 1
    assert _key(store, key) == (0, 2 * cost)
    _fill(book, input_tokens=10_000, output_tokens=1_000)
    assert worker.drain() == DrainReport(charge=KindReport(applied=1), release=KindReport(applied=1))
    assert _key(store, key) == (0, 2 * cost)
    assert _available(store, ws) == 1_000_000 - 2 * cost
    # Nothing came back, and the key side still closed (once).
    assert _settled(store, book, "ord-c") == cost
    assert "ledger_called=False key_settled=True" in _release_log(caplog, "ord-c")


def test_release_names_follow_the_hold(env: LedgerEnv) -> None:
    """A key hold's release is a key release, so a worker that predates key
    holds leaves it pending rather than return the money without closing the
    key. A release a predating book named release: still closes the key."""
    store = InMemoryStore()
    ws, key = _buyer(store, limit_microdollars=100_000)
    book = AuctionBook(env.pool, key_budgets=True)
    _setup_grade_and_offer(book)
    _place(book, "ord-n", ws, key, 10_000)
    assert AuctionLedgerWorker(book, StoreAuctionLedger(store)).drain().hold.applied == 1
    book.cancel_order("ord-n")
    hold, release = book.list_order_outbox("ord-n")
    order = book.get_order("ord-n")
    assert release.idempotency_key == key_release_idempotency_key("ord-n")
    assert _validate_release("ord-n", release, (hold, release), order) == (hold, None)

    plain = dataclasses.replace(hold, idempotency_key="hold:ord-n")
    assert _validate_release("ord-n", release, (plain, release), order)[1] == "idempotency_key_mismatch"

    # A release:<order_id> that a predating book wrote is applied, with the
    # wallet credit under its usual id, and the key side closes.
    worker = AuctionLedgerWorker(_OlderBookRelease(book), StoreAuctionLedger(store))  # type: ignore[arg-type]
    assert worker.drain() == DrainReport(release=KindReport(applied=1))
    assert _key(store, key) == (0, 0)
    assert _settled(store, book, "ord-n") == 0
    assert _available(store, ws) == 1_000_000

    # Switching key budgets off later does not rename an open order's release,
    # and a worker beside the switched-off book still closes the key side.
    off = AuctionBook(env.pool)
    on_worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
    _place(book, "ord-m", ws, key, 10_000)
    assert on_worker.drain().hold.applied == 1
    assert _key(store, key) == (0, 10_000)
    off.cancel_order("ord-m")
    names = [r.idempotency_key for r in off.list_order_outbox("ord-m")]
    assert names == [key_hold_idempotency_key("ord-m"), key_release_idempotency_key("ord-m")]
    assert AuctionLedgerWorker(off, StoreAuctionLedger(store)).drain().release.applied == 1
    assert _key(store, key) == (0, 0)
    assert _available(store, ws) == 1_000_000

    # And the reverse: an order placed as a plain hold while the setting was
    # off is closed as one by a book and worker with it on. Its key is
    # untouched throughout.
    _place(off, "ord-p", ws, key, 10_000)
    assert [r.idempotency_key for r in book.list_order_outbox("ord-p")] == ["hold:ord-p"]
    assert on_worker.drain().hold.applied == 1
    assert (_key(store, key), _available(store, ws)) == ((0, 0), 990_000)
    book.cancel_order("ord-p")
    assert [r.idempotency_key for r in book.list_order_outbox("ord-p")] == ["hold:ord-p", "release:ord-p"]
    assert on_worker.drain().release.applied == 1
    assert (_key(store, key), _available(store, ws)) == ((0, 0), 1_000_000)


def test_key_holds_wait_for_the_release_guard(env: LedgerEnv, caplog: pytest.LogCaptureFixture) -> None:
    """A release does not install the schema. Until the exchange database has
    the guard, a book with key budgets on holds orders against the workspace
    only, and says it is not ready, so the control plane refuses keys with
    limits; once the schema job has run, it holds against the key."""
    store = InMemoryStore()
    ws, key = _buyer(store, limit_microdollars=100_000)
    with env.pool.connection() as conn:
        conn.execute(
            "DROP TRIGGER auction_ledger_outbox_release_names_its_hold ON auction_ledger_outbox"
        )
    book = AuctionBook(env.pool, key_budgets=True)
    _setup_grade_and_offer(book)
    assert book.key_holds_ready() is False
    assert "auction_book.key_holds_waiting_for_schema" in caplog.text
    _place(book, "ord-unguarded", ws, key, 10_000)
    assert [r.idempotency_key for r in book.list_order_outbox("ord-unguarded")] == [
        "hold:ord-unguarded"
    ]
    # An order whose key has limits is never held against the workspace only:
    # the placement is rolled back, here and with the setting off. This is
    # the case of a trigger that changed after the control plane checked it.
    for unready in (book, AuctionBook(env.pool)):
        with pytest.raises(KeyHoldUnavailable):
            _place(unready, "ord-capped-unguarded", ws, key, 10_000, key_limits=True)
        assert book.get_order("ord-capped-unguarded") is None
    assert AuctionBook(env.pool).key_holds_ready() is False  # setting off
    book.apply_schema()
    assert book.key_holds_ready() is True
    _place(book, "ord-guarded", ws, key, 10_000, key_limits=True)
    assert [r.idempotency_key for r in book.list_order_outbox("ord-guarded")] == [
        key_hold_idempotency_key("ord-guarded")
    ]
    # A trigger kept for replication sessions only, or disabled after it was
    # seen, guards nothing the book writes: new orders go back to plain holds.
    for mode in ("ENABLE REPLICA", "DISABLE"):
        with env.pool.connection() as conn:
            conn.execute(
                f"ALTER TABLE auction_ledger_outbox {mode} TRIGGER "
                "auction_ledger_outbox_release_names_its_hold"
            )
        assert book.key_holds_ready() is False
        order_id = f"ord-{mode.split()[-1].lower()}"
        _place(book, order_id, ws, key, 10_000)
        assert [r.idempotency_key for r in book.list_order_outbox(order_id)] == [f"hold:{order_id}"]
    with env.pool.connection() as conn:
        conn.execute(
            "ALTER TABLE auction_ledger_outbox ENABLE ALWAYS TRIGGER "
            "auction_ledger_outbox_release_names_its_hold"
        )
    assert book.key_holds_ready() is True


def test_no_trigger_change_lands_between_the_check_and_the_hold(
    env: LedgerEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Placement checks the trigger holding the outbox lock its insert
    takes, so a trigger change (which needs a conflicting lock) cannot commit
    in between: a second connection asking for that lock is refused while
    the placement is open."""
    store = InMemoryStore()
    ws, key = _buyer(store, limit_microdollars=100_000)
    book = AuctionBook(env.pool, key_budgets=True)
    _setup_grade_and_offer(book)
    real = AuctionBook._has_release_guard
    tried: list[str] = []

    def checked_then_raced(self: AuctionBook, conn: Any, **kw: Any) -> bool:
        ready = real(self, conn, **kw)
        with psycopg.connect(env.dsn, autocommit=True) as other:
            try:
                with other.transaction():
                    # What ALTER TABLE ... DISABLE TRIGGER needs, without waiting.
                    other.execute(
                        f"SET LOCAL search_path TO {env.schema}; "
                        "LOCK TABLE auction_ledger_outbox IN SHARE ROW EXCLUSIVE MODE NOWAIT"
                    )
            except psycopg.errors.LockNotAvailable:
                tried.append("refused")
            else:
                tried.append("granted")
        return ready

    monkeypatch.setattr(AuctionBook, "_has_release_guard", checked_then_raced)
    _place(book, "ord-locked", ws, key, 10_000, key_limits=True)
    assert tried == ["refused"]
    assert book.list_order_outbox("ord-locked")[0].idempotency_key == key_hold_idempotency_key("ord-locked")


def test_a_book_predating_key_holds_cannot_release_a_keyed_order(
    env: LedgerEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exchange database refuses a release:<order_id> for an order held
    against its key, so a book that predates key holds fails its cancel
    instead of writing a release that would skip the key side."""
    store = InMemoryStore()
    ws, key = _buyer(store, limit_microdollars=100_000)
    book = AuctionBook(env.pool, key_budgets=True)
    _setup_grade_and_offer(book)
    _place(book, "ord-old", ws, key, 10_000)
    assert AuctionLedgerWorker(book, StoreAuctionLedger(store)).drain().hold.applied == 1
    monkeypatch.setattr(book_mod, "_RELEASE_NAME_SQL", "'release:' || {oid}")
    with pytest.raises(psycopg.errors.CheckViolation, match="key-release"):
        book.cancel_order("ord-old")
    assert [r.idempotency_key for r in book.list_order_outbox("ord-old")] == [
        key_hold_idempotency_key("ord-old")
    ]
    # A plain order's release keeps its plain name.
    _place(book, "ord-plain-old", ws, key, 10_000, api_key_hash="")
    book.cancel_order("ord-plain-old")
    monkeypatch.undo()
    # The order is released properly once the book knows key holds.
    book.cancel_order("ord-old")
    assert book.list_order_outbox("ord-old")[1].idempotency_key == key_release_idempotency_key("ord-old")


def test_the_longest_order_id_closes_its_key_hold(env: LedgerEnv) -> None:
    """A key release's wallet credit uses the order's usual release id, so
    the longest order id the book takes still gets its money back."""
    store = InMemoryStore()
    ws, key = _buyer(store, limit_microdollars=100_000)
    book = AuctionBook(env.pool, key_budgets=True)
    _setup_grade_and_offer(book)
    order_id = "o" * MAX_ORDER_ID_BYTES
    _place(book, order_id, ws, key, 10_000)
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
    assert worker.drain().hold.applied == 1
    assert _key(store, key) == (0, 10_000)
    book.cancel_order(order_id)
    assert book.list_order_outbox(order_id)[1].idempotency_key == key_release_idempotency_key(order_id)
    assert worker.drain() == DrainReport(release=KindReport(applied=1))
    assert _key(store, key) == (0, 0)
    assert _settled(store, book, order_id) == 0
    assert _available(store, ws) == 1_000_000
    # An applied release is not drained again (a release retried before it
    # was marked is test_failed_key_close_leaves_the_release_pending_then_completes).
    assert worker.drain() == DrainReport()
    assert _available(store, ws) == 1_000_000


def test_switched_off_book_keeps_the_plain_hold(env: LedgerEnv) -> None:
    store = InMemoryStore()
    ws, key = _buyer(store, limit_microdollars=100)
    book = env.book  # key_budgets off
    _setup_grade_and_offer(book)
    _place(book, "ord-plain", ws, key, 50_000)
    [hold_row] = book.list_order_outbox("ord-plain")
    assert hold_row.idempotency_key == "hold:ord-plain"
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
    assert worker.drain() == DrainReport(hold=KindReport(applied=1))
    assert _key(store, key) == (0, 0)
    book.cancel_order("ord-plain")
    release = [r for r in book.list_order_outbox("ord-plain") if r.kind is OutboxKind.RELEASE]
    assert [r.idempotency_key for r in release] == ["release:ord-plain"]
    assert worker.drain() == DrainReport(release=KindReport(applied=1))
    assert _key(store, key) == (0, 0)
    assert _available(store, ws) == 1_000_000


@pytest.mark.parametrize("failure", ["timeout_before", "timeout_after_commit", "damaged"])
def test_failed_key_close_leaves_the_release_pending_then_completes(
    env: LedgerEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    store = InMemoryStore()
    ws, key = _buyer(store, limit_microdollars=100_000)
    book = AuctionBook(env.pool, key_budgets=True)
    _setup_grade_and_offer(book)
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
    _place(book, "ord-f", ws, key, 40_000)
    assert worker.drain().hold.applied == 1
    book.cancel_order("ord-f")

    real = store.settle_pool_key

    def failing(*args: Any, **kwargs: Any) -> None:
        # Raw store failures, as the store raises them: the ledger translates.
        if failure == "timeout_after_commit":
            real(*args, **kwargs)
        if failure == "damaged":
            raise ValueError("Pool key hold mismatch")
        raise TimeoutError("deadline exceeded")

    monkeypatch.setattr(store, "settle_pool_key", failing)
    with caplog.at_level(logging.WARNING):
        assert worker.drain() == DrainReport(release=KindReport(failed=1))
    release = [r for r in book.list_order_outbox("ord-f") if r.kind is OutboxKind.RELEASE]
    assert release[0].applied_at is None
    # The wallet credit already landed once and is not repeated.
    assert _available(store, ws) == 1_000_000
    assert _key(store, key) == (0, 0 if failure == "timeout_after_commit" else 40_000)
    mismatch = [r for r in caplog.records if "key_settle_mismatch" in r.getMessage()]
    if failure == "damaged":
        [record] = mismatch
        assert record.levelno == logging.ERROR
        assert hold_event_id(book.book_id(), "ord-f") in record.getMessage()
    else:
        assert mismatch == []

    monkeypatch.setattr(store, "settle_pool_key", real)
    assert worker.drain() == DrainReport(release=KindReport(applied=1))
    assert _available(store, ws) == 1_000_000
    assert _key(store, key) == (0, 0)


def test_key_disabled_before_the_hold_refuses_the_order(env: LedgerEnv) -> None:
    store = InMemoryStore()
    ws, key = _buyer(store)
    book = AuctionBook(env.pool, key_budgets=True)
    _setup_grade_and_offer(book)
    _place(book, "ord-d", ws, key, 10_000)
    store.update_key(key.hash, {"disabled": True})
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
    assert worker.drain() == DrainReport(hold=KindReport(refused=1), release=KindReport(applied=1))
    assert _available(store, ws) == 1_000_000


def test_a_key_booking_runs_the_budget_alert_check(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Pool usage counts toward an alert-only key's budget, so booking an
    order to the key runs the same alert check an ordinary settle does:
    after the hold commits, and again on each retry of it (the first answer
    may have been lost before the check ran), never for a refusal. The
    check itself tells of each window once."""
    store = InMemoryStore()
    ws, key = _buyer(store, limit_daily_microdollars=5_000, budget_alert_only=True)
    calls: list[tuple[str, str]] = []
    ledger = StoreAuctionLedger(store, on_key_booked=lambda w, k: calls.append((w, k)))
    event = hold_event_id("0123456789ab", "ord-alert")
    for _ in range(2):
        assert ledger.hold(
            workspace_id=ws, amount_microdollars=6_000, event_id=event, pool_key_hash=key.hash
        ) is HoldOutcome.ACCEPTED
    assert calls == [(ws, key.hash)] * 2
    calls.clear()
    # A plain hold (no key), a refused key hold and a failing check change nothing.
    assert ledger.hold(
        workspace_id=ws, amount_microdollars=1, event_id=hold_event_id("0123456789ab", "ord-plain")
    ) is HoldOutcome.ACCEPTED
    _, capped = store.create_api_key(
        workspace_id=ws, creator_user_id=None, name="capped", limit_microdollars=100
    )
    assert ledger.hold(
        workspace_id=ws, amount_microdollars=1_000,
        event_id=hold_event_id("0123456789ab", "ord-refused"), pool_key_hash=capped.hash,
    ) is HoldOutcome.REFUSED
    assert calls == []

    def broken(_w: str, _k: str) -> None:
        raise RuntimeError("mail down at smtp-sentinel-8231")

    failing = StoreAuctionLedger(store, on_key_booked=broken)
    with caplog.at_level(logging.ERROR, logger="trusted_router.token_auction.ledger"):
        assert failing.hold(
            workspace_id=ws, amount_microdollars=1_000,
            event_id=hold_event_id("0123456789ab", "ord-mail"), pool_key_hash=key.hash,
        ) is HoldOutcome.ACCEPTED
    [line] = [r for r in caplog.records if "key_booked_hook_failed" in r.getMessage()]
    assert "error_class=RuntimeError" in line.getMessage() and line.exc_info is None
    assert "smtp-sentinel-8231" not in caplog.text

    # The service's hook is the budget alert check itself: the order's
    # 6_000 crossed the key's 5_000 daily alert, so the owner hears once.
    from trusted_router.config import Settings
    from trusted_router.storage import STORE
    from trusted_router.token_auction import service as service_mod

    class _Mail:
        def __init__(self) -> None:
            self.sent: list[Any] = []

        def send(self, message: Any) -> bool:
            self.sent.append(message)
            return True

    mail = _Mail()
    monkeypatch.setattr("trusted_router.services.budget_alerts.get_email_service", lambda _s: mail)
    STORE.reset()
    owner = STORE.ensure_user("pool-alert-owner@example.com")
    owner_ws = STORE.list_workspaces_for_user(owner.id)[0].id
    assert STORE.credit_workspace_once(owner_ws, 1_000_000, "seed-pool-alert") is True
    _, alert_key = STORE.create_api_key(
        workspace_id=owner_ws, name="k", creator_user_id=owner.id,
        limit_daily_microdollars=5_000, budget_alert_only=True,
    )
    hooked = StoreAuctionLedger(STORE, on_key_booked=service_mod._budget_alerts(Settings(environment="test")))
    # The first hold commits but its answer is lost before the check runs
    # (the store is called as the ledger would, and nothing follows); the
    # worker's retry finds it held and runs the check then.
    lost = hold_event_id("0123456789ab", "ord-alert-1")
    assert STORE.debit_workspace_guarded(
        owner_ws, 6_000, lost, kind=AUCTION_HOLD_KIND, remember_refusal=True,
        pool_key_hash=alert_key.hash,
    ) == "accepted"
    assert mail.sent == []
    for order_id in ("ord-alert-1", "ord-alert-1", "ord-alert-2"):
        assert hooked.hold(
            workspace_id=owner_ws, amount_microdollars=6_000,
            event_id=hold_event_id("0123456789ab", order_id), pool_key_hash=alert_key.hash,
        ) is HoldOutcome.ACCEPTED
    assert [message.to for message in mail.sent] == ["pool-alert-owner@example.com"]
    assert "daily" in mail.sent[0].subject

    # A store that cannot read typed counters (Postgres) sends nothing, as
    # for ordinary requests, and says nothing louder than debug.
    def unsupported(_self: Any, _key_hash: str, **_kw: Any) -> Any:
        raise NotImplementedError("typed_key_usage")

    monkeypatch.setattr(InMemoryStore, "typed_key_usage", unsupported)
    service_mod._budget_alerts(Settings(environment="test"))(owner_ws, alert_key.hash)


def test_the_budget_alert_check_does_not_hold_up_the_hold(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The service's hook only submits the check to the post-commit runner,
    so the hold answers without waiting for it (here the runner holds the
    check until the test runs it). A failure in the check is logged in
    fixed text."""
    from collections.abc import Callable

    from trusted_router import post_commit
    from trusted_router.config import Settings
    from trusted_router.services import budget_alerts
    from trusted_router.token_auction import service as service_mod

    queued: list[tuple[str, Callable[[], None]]] = []

    class Deferred(post_commit.PostCommitExecutor):
        def _dispatch(self, kind: str, task: Callable[[], None]) -> None:
            queued.append((kind, task))

    runner = Deferred()
    monkeypatch.setattr(post_commit, "POST_COMMIT", runner)
    checked: list[tuple[str, str]] = []

    def check(*, api_key_hash: str, workspace_id: str, settings: Any) -> None:
        checked.append((workspace_id, api_key_hash))

    monkeypatch.setattr(budget_alerts, "maybe_send_budget_alerts", check)
    store = InMemoryStore()
    ws, key = _buyer(store, limit_daily_microdollars=5_000, budget_alert_only=True)
    ledger = StoreAuctionLedger(store, on_key_booked=service_mod._budget_alerts(Settings(environment="test")))
    assert ledger.hold(
        workspace_id=ws, amount_microdollars=6_000,
        event_id=hold_event_id("0123456789ab", "ord-later"), pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    assert checked == [] and [kind for kind, _task in queued] == ["pool_budget_alert_check"]
    kind, task = queued.pop()
    runner._run(kind, task)
    assert checked == [(ws, key.hash)] and runner.in_flight == 0

    def broken(**_kw: Any) -> None:
        raise RuntimeError("mail down at smtp-sentinel-4417")

    monkeypatch.setattr(budget_alerts, "maybe_send_budget_alerts", broken)
    assert ledger.hold(
        workspace_id=ws, amount_microdollars=1_000,
        event_id=hold_event_id("0123456789ab", "ord-later-2"), pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    with caplog.at_level(logging.DEBUG):
        runner._run(*queued.pop())
    [line] = [r for r in caplog.records if "budget_alert_check_failed" in r.getMessage()]
    assert "error_class=RuntimeError" in line.getMessage() and line.exc_info is None
    assert "smtp-sentinel-4417" not in caplog.text
    assert "post_commit_task_failed" not in caplog.text
    assert runner.in_flight == 0
