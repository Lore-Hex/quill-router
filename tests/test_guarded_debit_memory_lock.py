"""The memory store decides a guarded debit and records it under one lock.

The conformance race tests start their callers together, but nothing puts a
second caller between another caller's check of the event id and its write,
so a memory store without the lock passes them almost every time. This test
parks one caller exactly there and shows the second one cannot get past it.
"""

from __future__ import annotations

import threading

from tests.real_time_free import GUARD, WatchingLock
from trusted_router.storage import InMemoryStore


class _PausingEvents(set[str]):
    """A set whose first membership test for one id parks the caller."""

    def __init__(self, watched: str, parked: threading.Event, resume: threading.Event) -> None:
        super().__init__()
        self._watched = watched
        self._parked = parked
        self._resume = resume
        self._parked_once = False

    def __contains__(self, item: object) -> bool:
        if item == self._watched and not self._parked_once:
            self._parked_once = True
            self._parked.set()
            assert self._resume.wait(timeout=GUARD)
        return super().__contains__(item)


def test_second_caller_cannot_decide_while_the_first_is_between_check_and_write() -> None:
    store = InMemoryStore()
    workspace = store.create_workspace(owner_user_id="owner", name="guarded-debit-lock")
    money = store.credit_money[workspace.id]
    money.total_credits_microdollars = 100
    money.total_usage_microdollars = 0
    money.reserved_microdollars = 0
    event_id = "auction_hold:lock"
    parked = threading.Event()
    resume = threading.Event()
    second_done = threading.Event()
    contended = threading.Event()
    arrived = threading.Event()

    def on_contend() -> None:
        contended.set()
        arrived.set()

    store._lock = WatchingLock(store._lock, on_contend)  # type: ignore[assignment]
    events = _PausingEvents(event_id, parked, resume)
    events.update(store.stripe_events)
    store.stripe_events = events
    answers: dict[str, str] = {}

    def first() -> None:
        # Unaffordable: on its own this call remembers a refusal.
        answers["first"] = store.debit_workspace_guarded(
            workspace.id, 101, event_id, kind="auction_hold", remember_refusal=True
        )

    def second() -> None:
        # Affordable: if it could decide now it would be accepted.
        try:
            answers["second"] = store.debit_workspace_guarded(
                workspace.id, 60, event_id, kind="auction_hold", remember_refusal=True
            )
        finally:
            second_done.set()
            arrived.set()

    first_thread = threading.Thread(target=first)
    second_thread = threading.Thread(target=second)
    first_thread.start()
    try:
        assert parked.wait(timeout=GUARD), "the first caller never reached the event-id check"
        second_thread.start()
        assert arrived.wait(timeout=GUARD), "the second caller never reached the lock or finished"
        # The first caller holds the lock while parked, so the second blocks on
        # it. Without the lock it finishes at once, accepted.
        assert contended.is_set() and not second_done.is_set(), (
            "a second guarded debit decided while the first was between its check and its write"
        )
    finally:
        resume.set()
        first_thread.join(timeout=GUARD)
        if second_thread.ident is not None:
            second_thread.join(timeout=GUARD)
    assert not first_thread.is_alive() and not second_thread.is_alive()

    assert answers == {"first": "refused", "second": "refused"}
    assert money.total_credits_microdollars == 100
    assert store.list_credit_movements(workspace.id) == []
    assert event_id in store.refused_debit_events


def test_reset_forgets_remembered_refusals() -> None:
    """F5f: InMemoryStore.reset() clears remembered refusals so the id is fresh afterwards."""
    store = InMemoryStore()
    workspace = store.create_workspace(owner_user_id="owner", name="guarded-debit-reset")
    store.credit_money[workspace.id].total_credits_microdollars = 50
    event_id = "auction_hold:reset-refusal"

    assert (
        store.debit_workspace_guarded(
            workspace.id, 100, event_id, kind="auction_hold", remember_refusal=True
        )
        == "refused"
    )
    assert event_id in store.stripe_events
    assert event_id in store.refused_debit_events

    store.reset()
    assert store.stripe_events == set()
    assert store.refused_debit_events == set()

    workspace_after = store.create_workspace(owner_user_id="owner", name="guarded-debit-after")
    store.credit_money[workspace_after.id].total_credits_microdollars = 200
    assert (
        store.debit_workspace_guarded(
            workspace_after.id, 100, event_id, kind="auction_hold", remember_refusal=True
        )
        == "accepted"
    )
    # Replaying the now-accepted id must answer "duplicate", not a stale "refused".
    assert (
        store.debit_workspace_guarded(
            workspace_after.id, 100, event_id, kind="auction_hold", remember_refusal=True
        )
        == "duplicate"
    )
    assert store.credit_money[workspace_after.id].total_credits_microdollars == 100
    assert [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_after.id)
    ] == [(event_id, -100)]
