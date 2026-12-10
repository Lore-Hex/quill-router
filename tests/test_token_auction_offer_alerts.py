"""A Sentry error each time a live Pool offer stops being live.

The first tests need no database. Database tests follow
``tests/test_token_auction_book.py``: they run when
``TR_CONFORMANCE_POSTGRES_DSN`` is set and skip otherwise.
"""

from __future__ import annotations

import dataclasses
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
import sentry_sdk

from tests.test_token_auction_book import BookEnv, _create_env, _destroy_env
from trusted_router.token_auction import alerts
from trusted_router.token_auction.book import AuctionBook, Offer, RuleError
from trusted_router.token_auction.lifecycle import OFFER_PAUSED_FOR_ERRORS, OfferStatus


class _FakeScope:
    def __init__(self) -> None:
        self.fingerprint: list[str] | None = None
        self.tags: dict[str, str] = {}

    def set_tag(self, key: str, value: str) -> None:
        self.tags[key] = value


@dataclasses.dataclass
class _Captured:
    message: str
    level: str
    fingerprint: list[str] | None
    tags: dict[str, str]


@pytest.fixture()
def captured(monkeypatch: pytest.MonkeyPatch) -> list[_Captured]:
    events: list[_Captured] = []
    current: list[_FakeScope] = []

    @contextmanager
    def new_scope() -> Iterator[_FakeScope]:
        scope = _FakeScope()
        current.append(scope)
        try:
            yield scope
        finally:
            current.pop()

    def capture_message(message: str, level: str = "info") -> str:
        scope = current[-1]
        events.append(_Captured(message, level, scope.fingerprint, dict(scope.tags)))
        return "event-id"

    monkeypatch.setattr(sentry_sdk, "new_scope", new_scope)
    monkeypatch.setattr(sentry_sdk, "capture_message", capture_message)
    return events


def _offer(status: OfferStatus, paused_for: str = "", **changes: Any) -> Offer:
    base = Offer(
        offer_id="offer_abc",
        grade="professional-open",
        owner="ws-seller",
        provider="acme-gpu",
        model="acme/model-1",
        status=status,
        paused_for=paused_for,
        limit_price=None,
        limit_bps=5000,
        max_concurrency=128,
        in_flight=0,
        reveal_provider=False,
        sequence=1,
        created_at=datetime(2026, 12, 10, 17, 0, tzinfo=UTC),
        updated_at=datetime(2026, 12, 10, 17, 4, tzinfo=UTC),
    )
    return dataclasses.replace(base, **changes)


@pytest.mark.parametrize(
    ("after", "words"),
    [
        (_offer(OfferStatus.PAUSED), "is paused"),
        (
            _offer(OfferStatus.PAUSED, OFFER_PAUSED_FOR_ERRORS),
            "is paused by Pool after repeated failed requests",
        ),
        (_offer(OfferStatus.SUSPENDED), "is suspended by the exchange"),
        (_offer(OfferStatus.WITHDRAWN), "is withdrawn"),
    ],
)
def test_live_offer_turned_off_sends_one_error_naming_offer_and_cause(
    captured: list[_Captured], after: Offer, words: str
) -> None:
    assert alerts.report_offer_turned_off(_offer(OfferStatus.LIVE), after) is True

    assert len(captured) == 1
    event = captured[0]
    assert event.level == "error"
    assert event.message == (
        f"Pool offer turned off: acme-gpu acme/model-1 (professional-open) {words}"
    )
    assert event.fingerprint == [
        "pool-offer-turned-off",
        "offer_abc",
        after.status.value,
        "2026-12-10T17:04:00+00:00",
    ]
    assert event.tags == {
        "pool_offer_id": "offer_abc",
        "pool_provider": "acme-gpu",
        "pool_grade": "professional-open",
        "pool_offer_status": after.status.value,
        "pool_paused_for": after.paused_for or "none",
    }


def test_each_turn_off_gets_its_own_issue(captured: list[_Captured]) -> None:
    live = _offer(OfferStatus.LIVE)
    first = _offer(OfferStatus.PAUSED)
    second = _offer(OfferStatus.PAUSED, updated_at=datetime(2026, 12, 10, 18, 0, tzinfo=UTC))

    alerts.report_offer_turned_off(live, first)
    alerts.report_offer_turned_off(live, second)

    assert len(captured) == 2
    assert captured[0].fingerprint != captured[1].fingerprint


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (_offer(OfferStatus.PAUSED), _offer(OfferStatus.PAUSED, OFFER_PAUSED_FOR_ERRORS)),
        (_offer(OfferStatus.PAUSED), _offer(OfferStatus.SUSPENDED)),
        (_offer(OfferStatus.PAUSED), _offer(OfferStatus.WITHDRAWN)),
        (_offer(OfferStatus.SUSPENDED), _offer(OfferStatus.WITHDRAWN)),
        (_offer(OfferStatus.PAUSED), _offer(OfferStatus.LIVE)),
        (_offer(OfferStatus.LIVE), _offer(OfferStatus.LIVE)),
    ],
)
def test_no_error_unless_a_live_offer_stops_being_live(
    captured: list[_Captured], before: Offer, after: Offer
) -> None:
    assert alerts.report_offer_turned_off(before, after) is False
    assert captured == []


def test_a_failing_sentry_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("sentry down")

    monkeypatch.setattr(sentry_sdk, "capture_message", broken)

    sent = alerts.report_offer_turned_off(_offer(OfferStatus.LIVE), _offer(OfferStatus.PAUSED))

    assert sent is False


# --- Through the order book (PostgreSQL) -------------------------------------


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test AuctionBook against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[BookEnv]:
    book_env = _create_env(pg_dsn, admin_conn)
    try:
        yield book_env
    finally:
        _destroy_env(book_env)


def _place_offer(book: AuctionBook, offer_id: str, *, live: bool) -> Offer:
    if book.get_grade("advanced") is None:
        book.add_grade("advanced")
    offer = book.place_offer(
        offer_id=offer_id,
        grade="advanced",
        owner="acct-seller",
        provider="acme-gpu",
        model=f"acme/{offer_id}",
        max_concurrency=10,
        limit_price=30_000_000,
    )
    return book.resume_offer(offer_id) if live else offer


def test_pg_pausing_a_live_offer_sends_one_error_after_commit(
    env: BookEnv, captured: list[_Captured]
) -> None:
    live = _place_offer(env.book, "off-a", live=True)
    assert captured == []

    paused = env.book.pause_offer(live.offer_id)

    assert paused.status is OfferStatus.PAUSED
    assert env.book.get_offer(live.offer_id) == paused
    assert [c.message for c in captured] == [
        "Pool offer turned off: acme-gpu acme/off-a (advanced) is paused"
    ]
    env.assert_invariants()


def test_pg_the_error_is_sent_only_once_the_change_is_visible_to_others(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trusted_router.token_auction import book as book_module

    live = _place_offer(env.book, "off-commit", live=True)
    seen_by_others: list[OfferStatus] = []
    original = book_module.report_offer_turned_off

    def reading_report(before: Offer, after: Offer) -> bool:
        with env.open_raw_connection(autocommit=True) as other:
            row = other.execute(
                "SELECT status FROM auction_offers WHERE offer_id = %s", [after.offer_id]
            ).fetchone()
        assert row is not None
        seen_by_others.append(OfferStatus(row[0]))
        return original(before, after)

    monkeypatch.setattr(book_module, "report_offer_turned_off", reading_report)

    env.book.pause_offer(live.offer_id)
    env.book.resume_offer(live.offer_id)
    env.book.suspend_offer(live.offer_id)
    second = _place_offer(env.book, "off-commit-2", live=True)
    env.book.withdraw_offer(second.offer_id)

    assert seen_by_others == [OfferStatus.PAUSED, OfferStatus.SUSPENDED, OfferStatus.WITHDRAWN]


def test_pg_pool_pausing_for_errors_names_the_failures(
    env: BookEnv, captured: list[_Captured]
) -> None:
    live = _place_offer(env.book, "off-b", live=True)

    env.book.pause_offer(live.offer_id, paused_for=OFFER_PAUSED_FOR_ERRORS)

    assert [c.message for c in captured] == [
        "Pool offer turned off: acme-gpu acme/off-b (advanced) "
        "is paused by Pool after repeated failed requests"
    ]
    assert captured[0].tags["pool_paused_for"] == OFFER_PAUSED_FOR_ERRORS


def test_pg_suspending_and_withdrawing_live_offers_each_send_one_error(
    env: BookEnv, captured: list[_Captured]
) -> None:
    to_suspend = _place_offer(env.book, "off-c", live=True)
    to_withdraw = _place_offer(env.book, "off-d", live=True)

    env.book.suspend_offer(to_suspend.offer_id)
    env.book.withdraw_offer(to_withdraw.offer_id)

    assert [c.message for c in captured] == [
        "Pool offer turned off: acme-gpu acme/off-c (advanced) is suspended by the exchange",
        "Pool offer turned off: acme-gpu acme/off-d (advanced) is withdrawn",
    ]
    env.assert_invariants()


def test_pg_offers_that_were_not_live_send_nothing(
    env: BookEnv, captured: list[_Captured]
) -> None:
    paused = _place_offer(env.book, "off-e", live=False)
    env.book.pause_offer(paused.offer_id, paused_for=OFFER_PAUSED_FOR_ERRORS)
    env.book.suspend_offer(paused.offer_id)
    env.book.withdraw_offer(paused.offer_id)

    other = _place_offer(env.book, "off-f", live=False)
    env.book.resume_offer(other.offer_id)
    env.book.resume_offer(other.offer_id)

    assert captured == []


def test_pg_a_pause_that_does_not_happen_sends_nothing(
    env: BookEnv, captured: list[_Captured]
) -> None:
    live = _place_offer(env.book, "off-g", live=True)

    env.book.pause_offer(live.offer_id, only_if=lambda _conn, _offer: False)

    def fail(_conn: psycopg.Connection[Any], _offer: Offer) -> bool:
        raise RuleError("guard refused")

    with pytest.raises(RuleError):
        env.book.pause_offer(live.offer_id, only_if=fail)

    assert env.book.get_offer(live.offer_id) == live
    assert captured == []


def test_pg_a_failing_sentry_leaves_the_pause_in_place(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = _place_offer(env.book, "off-h", live=True)

    def broken(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("sentry down")

    monkeypatch.setattr(sentry_sdk, "capture_message", broken)

    paused = env.book.pause_offer(live.offer_id)

    assert paused.status is OfferStatus.PAUSED
    assert env.book.get_offer(live.offer_id) == paused
