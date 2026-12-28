"""The fake Spanner's guarded trust event INSERT against a concurrent commit.

The social reward grant tests failed now and then in CI (run 39183750260) with
"dictionary changed size during iteration". Reproduced, they failed mostly in this
INSERT: another claim of the same reward committed while it scanned the trust
events, or it saw half of such a commit and raised AlreadyExists. Since #1860 it
holds the commit lock. test_fake_spanner_concurrent_reads.py covers the reads.

Here the other thread acts at those very moments. Where it would have to wait for
the commit lock it gets _Busy instead, so nothing depends on how fast a thread runs.
"""

from __future__ import annotations

import datetime as dt
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tests.fakes.spanner import (
    FakeAborted,
    FakeSpannerDatabase,
    _FakeTransaction,
    make_fake_store,
)
from tests.patience import HANG
from trusted_router.storage_gcp_trust import insert_credit_trust_event
from trusted_router.storage_models import CreditProvenance
from trusted_router.trust_tiers import payment_or_grant_event

_TABLE = "tr_trust_event"
_GRANT = "social-rewards:github"
_GRANTED_AT = dt.datetime(2026, 10, 19, tzinfo=dt.UTC)


class _Busy(Exception):
    """Another thread holds the commit lock."""


class _NoWaitLock(type(threading.RLock())):
    """A reentrant lock that raises _Busy where a thread would have to wait."""

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if not super().acquire(blocking=False):
            raise _Busy
        return True

    __enter__ = acquire


def _elsewhere(work: Callable[[], Any]) -> Any:
    """What comes of the work on another thread: its result or its exception."""
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append(work())
        except Exception as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(HANG)
    assert outcome, "the other thread hangs"
    return outcome[0]


def _two_claims() -> tuple[FakeSpannerDatabase, Callable[[], bool], Callable[[], bool]]:
    """A database, one claim of a social reward, and the trust event INSERT of a
    second claim of it, whose transaction has already found no receipt."""
    store, db = make_fake_store()
    db._commit_lock = _NoWaitLock()
    user = store.ensure_user(
        "owner@example.com", trial_credit_microdollars=30_000, social_rewards_issuer="primary"
    )
    workspace_id = store.get_social_reward_enrollment(user.id).workspace_id
    system = CreditProvenance(
        source="grant", provider="system", external_ref=None, occurred_at=_GRANTED_AT
    )
    event = payment_or_grant_event(workspace_id, _GRANT, 30_000, system, recorded_at=_GRANTED_AT)
    second = _FakeTransaction(db)
    assert store._read_entity_tx(second, "stripe_event", _GRANT, dict) is None

    def claim() -> bool:
        return store.credit_workspace_once(
            workspace_id, 30_000, _GRANT, required_owner_user_id=user.id
        )

    return db, claim, lambda: insert_credit_trust_event(second, store._param_types, event)


def test_no_claim_commits_while_the_insert_looks_at_the_trust_events() -> None:
    """At every row the INSERT scans, and as it looks up its own key, another claim
    of the same reward starts. Each time it must find the commit lock taken."""
    db, claim, insert = _two_claims()
    here = threading.current_thread()
    outcomes: list[Any] = []

    def other_claim(look: str) -> None:
        if threading.current_thread() is here:  # the other claim looks at them too
            outcomes.append((look, type(_elsewhere(claim))))

    class Table(dict[Any, Any]):
        def values(self) -> Iterator[Any]:
            for row in super().values():
                other_claim("row")
                yield row

        def __contains__(self, pk: object) -> bool:
            other_claim("key")
            return super().__contains__(pk)

    db.typed[_TABLE] = Table(db.typed[_TABLE])

    assert insert() is True
    assert outcomes == [("row", _Busy), ("key", _Busy)]  # one row: the signup grant
    assert _elsewhere(claim) is True  # only the lock was in its way


def test_the_insert_never_sees_half_a_commit() -> None:
    """A commit writes a claim's trust event first and its receipt last. In between,
    an INSERT without the lock raised AlreadyExists. With it, the INSERT comes later
    and aborts, because its own transaction found no receipt."""
    db, claim, insert = _two_claims()
    outcomes: list[Any] = []

    class Table(dict[Any, Any]):
        def __setitem__(self, pk: Any, row: Any) -> None:
            super().__setitem__(pk, row)
            outcomes.append(_elsewhere(insert))

    db.typed[_TABLE] = Table(db.typed[_TABLE])

    assert claim() is True
    assert [type(outcome) for outcome in outcomes] == [_Busy]
    with pytest.raises(FakeAborted):
        insert()
