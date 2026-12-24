"""A Sentry error each time a live Pool offer stops being live.

The first tests need no database. Database tests follow
``tests/test_token_auction_book.py``: they run when
``TR_CONFORMANCE_POSTGRES_DSN`` is set and skip otherwise.
"""

from __future__ import annotations

import dataclasses
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
import sentry_sdk
from sentry_sdk.client import NonRecordingClient
from sentry_sdk.transport import Transport

from tests.test_token_auction_book import BookEnv, _create_env, _destroy_env
from trusted_router import sentry_config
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
    ("after", "timed_cooldown", "message"),
    [
        (
            _offer(OfferStatus.PAUSED),
            False,
            "Pool offer turned off: acme-gpu acme/model-1 (professional-open) is paused",
        ),
        (
            # A manual pause is never called a cooldown.
            _offer(OfferStatus.PAUSED),
            True,
            "Pool offer turned off: acme-gpu acme/model-1 (professional-open) is paused",
        ),
        (
            _offer(OfferStatus.PAUSED, OFFER_PAUSED_FOR_ERRORS),
            True,
            "Pool 15-minute cooldown: acme-gpu acme/model-1 (professional-open) "
            "is paused after an upstream error and comes back on by itself",
        ),
        (
            # An error pause with no cooldown deadline does not come back by itself.
            _offer(OfferStatus.PAUSED, OFFER_PAUSED_FOR_ERRORS),
            False,
            "Pool offer turned off: acme-gpu acme/model-1 (professional-open) "
            "is paused by Pool after an upstream error",
        ),
        (
            _offer(OfferStatus.SUSPENDED),
            False,
            "Pool offer turned off: acme-gpu acme/model-1 (professional-open) "
            "is suspended by the exchange",
        ),
        (
            _offer(OfferStatus.WITHDRAWN),
            False,
            "Pool offer turned off: acme-gpu acme/model-1 (professional-open) is withdrawn",
        ),
    ],
)
def test_live_offer_turned_off_sends_one_error_naming_offer_and_cause(
    captured: list[_Captured], after: Offer, timed_cooldown: bool, message: str
) -> None:
    assert (
        alerts.report_offer_turned_off(
            _offer(OfferStatus.LIVE), after, timed_cooldown=timed_cooldown
        )
        is True
    )

    assert len(captured) == 1
    event = captured[0]
    assert event.level == "error"
    assert event.message == message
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


_OFFER_TAGS = (
    "pool_offer_id", "pool_provider", "pool_grade", "pool_offer_status", "pool_paused_for",
)
_CAUSE_TAGS = ("pool_http_statuses", "pool_last_http_status", "pool_provider_account_rejected")


@pytest.mark.parametrize(
    ("after", "timed_cooldown", "cause", "message", "tags", "logged"),
    [
        (
            _offer(OfferStatus.PAUSED, OFFER_PAUSED_FOR_ERRORS),
            True,
            alerts.PauseCause(status_codes=(502,), last_status_code=502, account_reports=0),
            "Pool 15-minute cooldown: acme-gpu acme/model-1 (professional-open) "
            "is paused after an upstream error (HTTP 502) and comes back on by itself",
            {
                "pool_http_statuses": "502",
                "pool_last_http_status": "502",
                "pool_provider_account_rejected": "no",
            },
            "http_statuses=502 last_http_status=502 account_rejected=no",
        ),
        (
            _offer(OfferStatus.PAUSED, OFFER_PAUSED_FOR_ERRORS),
            False,
            alerts.PauseCause(status_codes=(429, 502), last_status_code=429, account_reports=1),
            "Pool offer turned off: acme-gpu acme/model-1 (professional-open) is paused "
            "by Pool after an upstream error (HTTP 429, 502; provider account rejected)",
            {
                "pool_http_statuses": "429,502",
                "pool_last_http_status": "429",
                "pool_provider_account_rejected": "yes",
            },
            "http_statuses=429,502 last_http_status=429 account_rejected=yes",
        ),
        (
            # A cause given for any other stop is not named.
            _offer(OfferStatus.WITHDRAWN),
            False,
            alerts.PauseCause(status_codes=(502,), last_status_code=502, account_reports=0),
            "Pool offer turned off: acme-gpu acme/model-1 (professional-open) is withdrawn",
            {},
            "http_statuses=- last_http_status=- account_rejected=-",
        ),
        (
            # A pause row that lists no statuses names the newest one everywhere.
            _offer(OfferStatus.PAUSED, OFFER_PAUSED_FOR_ERRORS),
            True,
            alerts.PauseCause(status_codes=(), last_status_code=503, account_reports=0),
            "Pool 15-minute cooldown: acme-gpu acme/model-1 (professional-open) "
            "is paused after an upstream error (HTTP 503) and comes back on by itself",
            {
                "pool_http_statuses": "503",
                "pool_last_http_status": "503",
                "pool_provider_account_rejected": "no",
            },
            "http_statuses=503 last_http_status=503 account_rejected=no",
        ),
    ],
)
@pytest.mark.parametrize("sentry_takes", [True, False])
def test_an_error_pause_names_what_the_gateways_reported(
    captured: list[_Captured],
    caplog: pytest.LogCaptureFixture,
    after: Offer,
    timed_cooldown: bool,
    cause: alerts.PauseCause,
    message: str,
    tags: dict[str, str],
    logged: str,
    sentry_takes: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No transport, whatever client an earlier test left bound: a refused
    # error is then logged at INFO.
    monkeypatch.setattr(sentry_sdk, "get_client", NonRecordingClient)
    if not sentry_takes:
        capture = sentry_sdk.capture_message
        monkeypatch.setattr(
            sentry_sdk, "capture_message", lambda *a, **k: capture(*a, **k) and None
        )
    with caplog.at_level(logging.INFO, logger=alerts.log.name):
        sent = alerts.report_offer_turned_off(
            _offer(OfferStatus.LIVE), after, timed_cooldown=timed_cooldown, cause=cause
        )

    assert sent is sentry_takes
    [event] = captured
    assert event.message == message
    assert {k: v for k, v in event.tags.items() if k in _CAUSE_TAGS} == tags
    # Nothing else a gateway reported reaches Sentry's tags.
    assert not {k for k in event.tags if k.startswith("pool_")} - {*_CAUSE_TAGS, *_OFFER_TAGS}
    offer = (
        f"offer_id=offer_abc provider=acme-gpu model=acme/model-1 grade=professional-open "
        f"status={after.status.value} paused_for={after.paused_for or chr(34) * 2} {logged}"
    )
    [record] = [r for r in caplog.records if r.name == alerts.log.name]
    assert (record.levelno, record.getMessage()) == (
        (logging.INFO, f"pool.offer_turned_off {offer} sentry_event=event-id")
        if sentry_takes
        else (logging.INFO, f"pool.offer_turned_off not sent to Sentry {offer}")
    )


@pytest.mark.parametrize(
    ("value", "logged"),
    [
        ("off-1", "off-1"),
        ("acme/model-70b:free", "acme/model-70b:free"),
        ("", '""'),
        ("acme gpu", '"acme gpu"'),
        ("a=b", '"a=b"'),
        ('say "hi"', '"say \\"hi\\""'),
        ("line\nforged=1", '"line\\nforged=1"'),
        ("caf\u00e9", '"caf\\u00e9"'),
    ],
)
def test_log_field_keeps_caller_text_to_one_token(value: str, logged: str) -> None:
    assert alerts.log_field(value) == logged


def test_offer_fields_with_spaces_or_newlines_stay_on_one_line(
    captured: list[_Captured], caplog: pytest.LogCaptureFixture
) -> None:
    after = _offer(
        OfferStatus.PAUSED, OFFER_PAUSED_FOR_ERRORS, offer_id="off 1\nforged=1", provider="acme gpu"
    )
    with caplog.at_level(logging.INFO, logger=alerts.log.name):
        alerts.report_offer_turned_off(_offer(OfferStatus.LIVE), after)

    [record] = [r for r in caplog.records if r.name == alerts.log.name]
    assert "\n" not in record.getMessage()
    assert record.getMessage().startswith(
        'pool.offer_turned_off offer_id="off 1\\nforged=1" provider="acme gpu" model='
    )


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


@contextmanager
def _global_client(client: Any) -> Iterator[None]:
    """Bind ``client`` for the test and put the previous one back after."""
    scope = sentry_sdk.get_global_scope()
    previous = scope.client
    scope.set_client(client)
    try:
        yield
    finally:
        scope.set_client(previous)


@pytest.mark.parametrize("kind", ["no client", "client without a DSN"])
def test_without_anywhere_to_send_the_turn_off_is_logged_at_info_and_not_counted_as_sent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    client = NonRecordingClient() if kind == "no client" else sentry_sdk.Client(dsn="", default_integrations=False)

    with _global_client(client), caplog.at_level(logging.INFO, logger=alerts.log.name):
        # Either way the SDK has no transport to send through.
        assert sentry_sdk.get_client().transport is None
        assert sentry_sdk.get_client().is_active() is (kind == "client without a DSN")
        sent = alerts.report_offer_turned_off(_offer(OfferStatus.LIVE), _offer(OfferStatus.PAUSED))

    assert sent is False
    [record] = [r for r in caplog.records if r.name == alerts.log.name]
    assert record.levelno == logging.INFO
    assert "not sent to Sentry offer_id=offer_abc" in record.getMessage()


class _RaisingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        raise RuntimeError("log sink down")


@pytest.mark.parametrize("event_id", ["event-id", None])
def test_a_failing_log_handler_never_raises(
    monkeypatch: pytest.MonkeyPatch, event_id: str | None
) -> None:
    monkeypatch.setattr(sentry_sdk, "capture_message", lambda *_a, **_k: event_id)
    handler = _RaisingHandler(level=logging.DEBUG)
    monkeypatch.setattr(alerts.log, "level", logging.DEBUG)
    alerts.log.addHandler(handler)
    try:
        sent = alerts.report_offer_turned_off(
            _offer(OfferStatus.LIVE), _offer(OfferStatus.WITHDRAWN)
        )
    finally:
        alerts.log.removeHandler(handler)

    assert sent is False


def test_the_alert_name_has_its_own_budget_in_sentry_config() -> None:
    assert alerts.OFFER_TURNED_OFF_FINGERPRINT in sentry_config.OPERATOR_ALERT_FINGERPRINTS


# --- Through the real Sentry SDK and before_send (no network) ----------------


class _Transport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Any) -> None:
        for item in envelope.items:
            if item.type == "event":
                self.events.append(item.payload.json)


@pytest.fixture()
def real_sentry() -> Iterator[_Transport]:
    """A test-owned client with the production before_send and no network."""
    sentry_config.reset_sentry_floodgate_for_tests()
    transport = _Transport()
    client = sentry_sdk.Client(
        dsn="https://public@sentry.invalid/1",
        transport=transport,
        default_integrations=False,
        before_send=sentry_config.before_send,  # type: ignore[arg-type]
    )
    try:
        with _global_client(client):
            assert sentry_sdk.get_client() is client
            yield transport
            client.flush()
    finally:
        client.close()
        sentry_config.reset_sentry_floodgate_for_tests()


def _turn_off(n: int) -> bool:
    after = _offer(
        OfferStatus.PAUSED,
        offer_id=f"offer_{n}",
        updated_at=datetime(2026, 12, 10, 17, 4, n % 60, tzinfo=UTC),
    )
    return alerts.report_offer_turned_off(_offer(OfferStatus.LIVE), after)


def test_real_sdk_delivers_the_alert_after_other_errors_spent_the_shared_budget(
    real_sentry: _Transport,
) -> None:
    accepted = [
        sentry_sdk.capture_message(f"unrelated failure {n}", level="error") for n in range(60)
    ]
    assert sum(event_id is not None for event_id in accepted) == 50  # shared budget spent
    assert sentry_sdk.capture_message("one more unrelated", level="error") is None

    assert _turn_off(1) is True

    sentry_sdk.get_client().flush()
    [alert] = [e for e in real_sentry.events if e.get("fingerprint", [None])[0] == "pool-offer-turned-off"]
    assert alert["level"] == "error"
    assert alert["message"] == (
        "Pool offer turned off: acme-gpu acme/model-1 (professional-open) is paused"
    )
    assert alert["tags"]["pool_offer_id"] == "offer_1"


def test_real_sdk_alerts_have_a_bounded_budget_that_leaves_the_shared_one_alone(
    real_sentry: _Transport, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger=alerts.log.name):
        sent = [_turn_off(n) for n in range(sentry_config.OPERATOR_ALERTS_PER_WINDOW + 5)]

    assert sent == [True] * sentry_config.OPERATOR_ALERTS_PER_WINDOW + [False] * 5
    dropped = [r for r in caplog.records if "not sent to Sentry" in r.getMessage()]
    assert [r.levelno for r in dropped] == [logging.WARNING] * 5
    # The alerts spent none of the shared budget.
    assert all(
        sentry_sdk.capture_message(f"unrelated failure {n}", level="error") is not None
        for n in range(50)
    )
    sentry_sdk.get_client().flush()
    assert len(real_sentry.events) == sentry_config.OPERATOR_ALERTS_PER_WINDOW + 50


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

    def reading_report(
        before: Offer,
        after: Offer,
        *,
        timed_cooldown: bool = False,
        cause: alerts.PauseCause | None = None,
    ) -> bool:
        with env.open_raw_connection(autocommit=True) as other:
            row = other.execute(
                "SELECT status FROM auction_offers WHERE offer_id = %s", [after.offer_id]
            ).fetchone()
        assert row is not None
        seen_by_others.append(OfferStatus(row[0]))
        return original(before, after, timed_cooldown=timed_cooldown, cause=cause)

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
        # No cooldown row: a bare error pause is not a timed cooldown.
        "Pool offer turned off: acme-gpu acme/off-b (advanced) "
        "is paused by Pool after an upstream error"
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
