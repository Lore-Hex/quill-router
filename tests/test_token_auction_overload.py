"""Tests for switching a failing Pool offer off and emailing its provider.

Email formatting, recipient selection, and constructor validation run without a
database. Database-backed ``OverloadWatch`` tests follow
``tests/test_token_auction_book.py``: they run when
``TR_CONFORMANCE_POSTGRES_DSN`` is set and skip otherwise. Each database test
creates its own scratch schema, applies ``schema.sql`` via
``AuctionBook.apply_schema()``, and drops the schema on exit.
"""

from __future__ import annotations

import ast
import logging
import os
import pathlib
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg_pool import ConnectionPool

import trusted_router.routes.internal.auction as auction_routes_mod
import trusted_router.token_auction.overload as overload_mod
from trusted_router.config import Settings
from trusted_router.services.email import EmailMessage
from trusted_router.storage import InMemoryStore
from trusted_router.token_auction.book import AuctionBook, Grant, NotFoundError, Offer, RuleError
from trusted_router.token_auction.lifecycle import (
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    OfferStatus,
    OnDeadline,
)
from trusted_router.token_auction.overload import (
    ANNOUNCE_CLAIM_SECONDS,
    ANNOUNCE_SEND_SECONDS,
    DEFAULT_COUNTED_STATUSES,
    PROVIDER_ACCOUNT_PREFIX,
    AnnounceOutcome,
    AnnounceProgress,
    OverloadOutcome,
    OverloadPause,
    OverloadWatch,
    announce_for,
    build_overload_pause_email,
    email_delivery_available,
    email_overload_pause,
    watch_for,
)

# --- Helpers for non-database tests -----------------------------------------


def _make_offer(
    *,
    offer_id: str = "off-42",
    grade: str = "advanced",
    provider: str = "acme-gpu",
    model: str = "acme/model-70b",
    status: OfferStatus = OfferStatus.PAUSED,
    paused_for: str = OFFER_PAUSED_FOR_ERRORS,
) -> Offer:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    return Offer(
        offer_id=offer_id,
        grade=grade,
        owner="acct-seller",
        provider=provider,
        model=model,
        status=status,
        paused_for=paused_for,
        limit_price=30_000_000,
        limit_bps=None,
        max_concurrency=16,
        in_flight=0,
        reveal_provider=False,
        sequence=1,
        created_at=now,
        updated_at=now,
    )


def _make_pause(
    *,
    pause_id: int = 7,
    offer_id: str = "off-42",
    report_count: int = 3,
    window_seconds: int = 300,
    status_codes: tuple[int, ...] = (401, 404),
    last_status_code: int = 404,
    account_reports: int = 0,
) -> OverloadPause:
    return OverloadPause(
        pause_id=pause_id,
        offer_id=offer_id,
        report_count=report_count,
        window_seconds=window_seconds,
        status_codes=status_codes,
        last_status_code=last_status_code,
        created_at=datetime(2026, 6, 1, 12, 5, 0, tzinfo=UTC),
        account_reports=account_reports,
    )


class _ForbidPool:
    """Pool stand-in that fails if SQL runs when validation should reject first."""

    def connection(self) -> Any:
        raise AssertionError("SQL must not run when input validation should fail")


class _FakeEmailService:
    enabled = True

    def __init__(
        self,
        *,
        enabled: bool = True,
        fail_for: set[str] | None = None,
        fail_message: str | None = None,
        return_false_for: set[str] | None = None,
        suppressed: set[str] | None = None,
    ) -> None:
        self.enabled = enabled
        self.sent: list[EmailMessage] = []
        self._fail_for = fail_for or set()
        self._fail_message = fail_message
        self._return_false_for = return_false_for or set()
        self._suppressed = {addr.lower() for addr in (suppressed or set())}

    def can_receive_product_email(self, email: str) -> bool:
        return email.strip().lower() not in self._suppressed

    def send(self, message: EmailMessage) -> bool:
        self.sent.append(message)
        if message.to in self._fail_for:
            msg = (
                self._fail_message.format(address=message.to)
                if self._fail_message is not None
                else "simulated delivery failure"
            )
            raise RuntimeError(msg)
        if message.to in self._return_false_for:
            return False
        return True


class _FakeProgress:
    def __init__(
        self,
        *,
        already: frozenset[str] = frozenset(),
        out_of_time: bool | Callable[[], bool] = False,
        still_owed: bool | Callable[[], bool] = True,
    ) -> None:
        self._already = already
        self._out_of_time = out_of_time
        self._still_owed = still_owed
        self.recorded: list[str] = []

    def already_sent(self) -> frozenset[str]:
        return self._already

    def record_sent(self, user_id: str) -> None:
        self.recorded.append(user_id)

    def out_of_time(self) -> bool:
        if callable(self._out_of_time):
            return self._out_of_time()
        return self._out_of_time

    def still_owed(self) -> bool:
        if callable(self._still_owed):
            return self._still_owed()
        return self._still_owed


def _assert_no_pii_in_logs(
    caplog: pytest.LogCaptureFixture,
    *,
    emails: tuple[str, ...] = (),
    user_ids: tuple[str, ...] = (),
) -> None:
    formatter = logging.Formatter()
    for record in caplog.records:
        message = record.getMessage()
        formatted = formatter.format(record)
        for surface in (message, formatted):
            lower = surface.lower()
            for email in emails:
                assert email.lower() not in lower
            for user_id in user_ids:
                assert user_id not in surface


# --- Non-database tests -----------------------------------------------------


def test_overload_module_does_not_import_config_at_runtime() -> None:
    source = pathlib.Path(overload_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "trusted_router.config"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "trusted_router.config"


@pytest.mark.parametrize(
    ("threshold", "window_seconds", "counted_statuses"),
    [
        (0, 300, DEFAULT_COUNTED_STATUSES),
        (-1, 300, DEFAULT_COUNTED_STATUSES),
        (True, 300, DEFAULT_COUNTED_STATUSES),
        (3, 0, DEFAULT_COUNTED_STATUSES),
        (3, -10, DEFAULT_COUNTED_STATUSES),
        (3, True, DEFAULT_COUNTED_STATUSES),
        (3, 300, frozenset()),
        (3, 300, frozenset({99})),
        (3, 300, frozenset({600})),
    ],
)
def test_watch_constructor_rejects_invalid_arguments(
    threshold: Any,
    window_seconds: Any,
    counted_statuses: frozenset[int],
) -> None:
    pool: Any = _ForbidPool()
    book = AuctionBook(pool)
    with pytest.raises(ValueError):
        OverloadWatch(
            book=book,
            pool=pool,
            threshold=threshold,
            window_seconds=window_seconds,
            counted_statuses=counted_statuses,
        )


@pytest.mark.parametrize("bad_status", [99, 600, 0, -1, True])
def test_report_rejects_out_of_range_status_code_before_db(bad_status: Any) -> None:
    pool: Any = _ForbidPool()
    book = AuctionBook(pool)
    watch = OverloadWatch(
        book=book,
        pool=pool,
        threshold=3,
        window_seconds=300,
        counted_statuses=DEFAULT_COUNTED_STATUSES,
    )
    with pytest.raises(ValueError):
        watch.report(grant_id="grant-1", gateway_id="gw-1", status_code=bad_status)


@pytest.mark.parametrize("bad_limit", [0, -1, 101, True, False, 1.5])
def test_announce_unsent_rejects_invalid_limit_before_db(bad_limit: Any) -> None:
    pool: Any = _ForbidPool()
    book = AuctionBook(pool)
    watch = OverloadWatch(
        book=book,
        pool=pool,
        threshold=3,
        window_seconds=300,
        counted_statuses=DEFAULT_COUNTED_STATUSES,
    )
    with pytest.raises(ValueError):
        watch.announce_unsent(lambda _p, _o, _prog: AnnounceOutcome(1, 1, 0), limit=bad_limit)


def test_email_delivery_available_builders_and_announce_unsent_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="test",
        auction_overload_reports=4,
        auction_overload_window_seconds=180,
        auction_overload_statuses="429,503",
    )
    # Default test settings have no SES credentials -> delivery unavailable.
    assert email_delivery_available(settings) is False

    monkeypatch.setattr(
        overload_mod, "get_email_service", lambda _s: _FakeEmailService(enabled=False)
    )
    assert email_delivery_available(settings) is False

    enabled_mail = _FakeEmailService(enabled=True)
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _s: enabled_mail)
    assert email_delivery_available(settings) is True

    # watch_for and announce_for wire settings, service, and store.
    pool: Any = _ForbidPool()
    book = AuctionBook(pool)
    fake_service: Any = SimpleNamespace(book=book, book_pool=pool)
    built_watch = watch_for(settings, fake_service)
    assert built_watch._book is book
    assert built_watch._pool is pool
    assert built_watch._threshold == 4
    assert built_watch._window_seconds == 180
    assert built_watch._counted_statuses == frozenset({429, 503})

    store = InMemoryStore()
    user = store.ensure_user(
        "u-builder", "builder@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    store.grant_provider_access(user.id, "acme-gpu", role="admin")
    built_announce = announce_for(settings, store=store)
    progress: Any = _FakeProgress()
    assert built_announce(_make_pause(), _make_offer(), progress) == AnnounceOutcome(
        recipients=1, sent=1, outstanding=0
    )
    assert [msg.to for msg in enabled_mail.sent] == ["builder@acme.example"]

    # Invalid budget_seconds is refused before touching the database.
    for bad_budget in (-1, -0.01, True, False, float("nan"), "5"):
        with pytest.raises(ValueError):
            built_watch.announce_unsent(
                lambda _p, _o, _prog: AnnounceOutcome(1, 1, 0),
                budget_seconds=bad_budget,  # type: ignore[arg-type]
            )

    # Between pauses, crossing budget_seconds stops taking further pauses.
    clock = [100.0]
    monkeypatch.setattr(overload_mod.time, "monotonic", lambda: clock[0])

    class _FakeRowsCursor:
        def fetchall(self) -> list[tuple[str, int, None]]:
            return [("off-1", 3, None), ("off-2", 3, None), ("off-3", 3, None)]

    class _FakeRowsConn:
        def execute(self, _sql: str, _params: Any = None) -> _FakeRowsCursor:
            return _FakeRowsCursor()

        @contextmanager
        def transaction(self) -> Iterator[None]:
            yield

    class _FakeRowsPool:
        @contextmanager
        def connection(self) -> Iterator[_FakeRowsConn]:
            yield _FakeRowsConn()

    attempted: list[str] = []

    class _BudgetWatch(OverloadWatch):
        def announce_offer(
            self,
            offer_id: str,
            announce: Any,
            *,
            deadline: float | None = None,
        ) -> bool:
            _ = announce
            assert deadline == 105.0
            attempted.append(offer_id)
            clock[0] += 3.0
            return True

    budget_watch = _BudgetWatch(
        book=book,
        pool=_FakeRowsPool(),  # type: ignore[arg-type]
        threshold=3,
        window_seconds=300,
        counted_statuses=DEFAULT_COUNTED_STATUSES,
    )

    # budget_seconds=0 runs the SELECT, attempts nothing, and returns 0.
    called = 0

    def _never_announce(_p: OverloadPause, _o: Offer, _prog: AnnounceProgress) -> AnnounceOutcome:
        nonlocal called
        called += 1
        return AnnounceOutcome(1, 1, 0)

    assert budget_watch.announce_unsent(_never_announce, budget_seconds=0) == 0
    assert called == 0
    assert attempted == []

    assert budget_watch.announce_unsent(_never_announce, budget_seconds=5.0) == 2
    assert attempted == ["off-1", "off-2"]


def test_announce_unsent_logs_interrupted_and_reraises_when_claim_drops_connection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    offers = {
        "off-1": _make_offer(offer_id="off-1"),
        "off-2": _make_offer(offer_id="off-2"),
    }
    pauses = {
        "off-1": _make_pause(pause_id=11, offer_id="off-1"),
        "off-2": _make_pause(pause_id=22, offer_id="off-2"),
    }

    class _FakeCursor:
        def __init__(
            self,
            *,
            row: Any = None,
            rows: list[Any] | None = None,
            rowcount: int = 1,
        ) -> None:
            self._row = row
            self._rows = rows if rows is not None else []
            self.rowcount = rowcount

        def fetchone(self) -> Any:
            return self._row

        def fetchall(self) -> list[Any]:
            return self._rows

    class _FakeBook:
        def get_offer(self, offer_id: str) -> Offer | None:
            return offers.get(offer_id)

    def _make_watch(
        *,
        due_rows: list[tuple[str, int, int | None]],
        due_error: Exception | None = None,
        fail_claim_for: dict[str, Exception] | None = None,
    ) -> tuple[OverloadWatch, list[int]]:
        finished: list[int] = []

        class _FakeConn:
            def execute(self, sql: str, params: Any = None) -> _FakeCursor:
                if "count(*) OVER ()" in sql:
                    if due_error is not None:
                        raise due_error
                    return _FakeCursor(rows=due_rows)
                if "RETURNING pause_id" in sql:
                    offer_id = str(params[1])
                    if fail_claim_for and offer_id in fail_claim_for:
                        raise fail_claim_for[offer_id]
                    p = pauses[offer_id]
                    return _FakeCursor(
                        row=(
                            p.pause_id,
                            p.offer_id,
                            p.report_count,
                            p.window_seconds,
                            "503",
                            p.last_status_code,
                            p.created_at,
                            p.account_reports,
                        )
                    )
                if "SET emailed_at = now()" in sql:
                    finished.append(int(params[1]))
                    return _FakeCursor(rowcount=1)
                if "FROM auction_overload_pause_emails" in sql:
                    return _FakeCursor(rows=[])
                return _FakeCursor(rowcount=1)

            @contextmanager
            def transaction(self) -> Iterator[None]:
                yield

        class _FakePool:
            @contextmanager
            def connection(self) -> Iterator[_FakeConn]:
                yield _FakeConn()

        watch = OverloadWatch(
            book=_FakeBook(),  # type: ignore[arg-type]
            pool=_FakePool(),  # type: ignore[arg-type]
            threshold=3,
            window_seconds=300,
            counted_statuses=DEFAULT_COUNTED_STATUSES,
        )
        return watch, finished

    # 1. One due pause whose claim raises AdminShutdown propagates and logs one ERROR.
    shutdown_one = psycopg.errors.AdminShutdown(
        "terminating connection due to administrator command"
    )
    watch_one, finished_one = _make_watch(
        due_rows=[("off-1", 1, None)],
        fail_claim_for={"off-1": shutdown_one},
    )
    attempted_one: list[str] = []

    def _announce_one(
        _p: OverloadPause, o: Offer, _prog: AnnounceProgress
    ) -> AnnounceOutcome:
        attempted_one.append(o.offer_id)
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    with (
        caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.overload"),
        pytest.raises(psycopg.errors.AdminShutdown) as exc_one,
    ):
        watch_one.announce_unsent(_announce_one)
    assert exc_one.value is shutdown_one
    assert attempted_one == []
    assert finished_one == []
    records_one = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [(r.levelno, r.exc_info, r.getMessage()) for r in records_one] == [
        (
            logging.ERROR,
            None,
            "auction_overload.announce_interrupted pauses=1 error_type=AdminShutdown",
        )
    ]

    # 2. Two due pauses where the second claim raises: first completes and pauses=1 is logged.
    caplog.clear()
    shutdown_two = psycopg.errors.AdminShutdown(
        "terminating connection due to administrator command"
    )
    watch_two, finished_two = _make_watch(
        due_rows=[("off-1", 2, None), ("off-2", 2, 22)],
        fail_claim_for={"off-2": shutdown_two},
    )
    attempted_two: list[str] = []

    def _announce_two(
        _p: OverloadPause, o: Offer, _prog: AnnounceProgress
    ) -> AnnounceOutcome:
        attempted_two.append(o.offer_id)
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    with (
        caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.overload"),
        pytest.raises(psycopg.errors.AdminShutdown) as exc_two,
    ):
        watch_two.announce_unsent(_announce_two)
    assert exc_two.value is shutdown_two
    assert attempted_two == ["off-1"]
    assert finished_two == [11]
    records_two = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [(r.levelno, r.exc_info, r.getMessage()) for r in records_two] == [
        (
            logging.ERROR,
            None,
            "auction_overload.announce_interrupted pauses=1 error_type=AdminShutdown",
        )
    ]

    # 3. Failure of the due query before any pause is found logs nothing new here.
    caplog.clear()
    shutdown_due = psycopg.errors.AdminShutdown(
        "terminating connection due to administrator command"
    )
    watch_due, _ = _make_watch(due_rows=[], due_error=shutdown_due)
    with (
        caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.overload"),
        pytest.raises(psycopg.errors.AdminShutdown) as exc_due,
    ):
        watch_due.announce_unsent(_announce_one)
    assert exc_due.value is shutdown_due
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_announce_unsent_logs_interrupted_when_due_transaction_exit_drops_connection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _make_watch(
        *,
        due_rows: list[tuple[str, int, int | None]],
        exit_error: Exception,
    ) -> tuple[OverloadWatch, list[int]]:
        fetched: list[int] = []

        class _FakeCursor:
            def fetchall(self) -> list[tuple[str, int, int | None]]:
                fetched.append(len(due_rows))
                return due_rows

        class _FakeConn:
            def execute(self, _sql: str, _params: Any = None) -> _FakeCursor:
                return _FakeCursor()

            @contextmanager
            def transaction(self) -> Iterator[None]:
                yield
                raise exit_error

        class _FakePool:
            @contextmanager
            def connection(self) -> Iterator[_FakeConn]:
                yield _FakeConn()

        class _ForbidBook:
            def get_offer(self, _offer_id: str) -> Offer | None:
                raise AssertionError("announce_offer must not run after due transaction exit fails")

        watch = OverloadWatch(
            book=_ForbidBook(),  # type: ignore[arg-type]
            pool=_FakePool(),  # type: ignore[arg-type]
            threshold=3,
            window_seconds=300,
            counted_statuses=DEFAULT_COUNTED_STATUSES,
        )
        return watch, fetched

    def _never_announce(
        _p: OverloadPause, _o: Offer, _prog: AnnounceProgress
    ) -> AnnounceOutcome:
        raise AssertionError("announce must not run after due transaction exit fails")

    # 1. One owed pause returned, then transaction exit raises AdminShutdown.
    shutdown_owed = psycopg.errors.AdminShutdown(
        "terminating connection due to administrator command"
    )
    watch_owed, fetched_owed = _make_watch(
        due_rows=[("off-1", 1, None)],
        exit_error=shutdown_owed,
    )
    with (
        caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.overload"),
        pytest.raises(psycopg.errors.AdminShutdown) as exc_owed,
    ):
        watch_owed.announce_unsent(_never_announce)
    assert exc_owed.value is shutdown_owed
    assert fetched_owed == [1]
    records_owed = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [(r.levelno, r.exc_info, r.getMessage()) for r in records_owed] == [
        (
            logging.ERROR,
            None,
            "auction_overload.announce_interrupted pauses=1 error_type=AdminShutdown",
        )
    ]

    # 2. Zero owed rows returned, then transaction exit raises AdminShutdown: no ERROR logged.
    caplog.clear()
    shutdown_empty = psycopg.errors.AdminShutdown(
        "terminating connection due to administrator command"
    )
    watch_empty, fetched_empty = _make_watch(
        due_rows=[],
        exit_error=shutdown_empty,
    )
    with (
        caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.overload"),
        pytest.raises(psycopg.errors.AdminShutdown) as exc_empty,
    ):
        watch_empty.announce_unsent(_never_announce)
    assert exc_empty.value is shutdown_empty
    assert fetched_empty == [0]
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_email_delivery_available_requires_enabled_and_alerts_sender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _cfg(
        *,
        alert_from: str | None = "alerts@alerts.example.com",
        alert_config_set: str | None = "example-alerts",
    ) -> Settings:
        return Settings(
            _env_file=None,
            environment="test",
            ses_alert_from_email=alert_from,
            ses_alert_configuration_set=alert_config_set,
        )

    monkeypatch.setattr(
        overload_mod, "get_email_service", lambda _s: _FakeEmailService(enabled=True)
    )
    assert email_delivery_available(_cfg()) is True
    assert email_delivery_available(_cfg(alert_from="")) is False
    assert email_delivery_available(_cfg(alert_from=None)) is False
    assert email_delivery_available(_cfg(alert_from="   ")) is False
    assert email_delivery_available(_cfg(alert_config_set="")) is False
    assert email_delivery_available(_cfg(alert_config_set=None)) is False
    assert email_delivery_available(_cfg(alert_config_set="   ")) is False

    monkeypatch.setattr(
        overload_mod, "get_email_service", lambda _s: _FakeEmailService(enabled=False)
    )
    assert email_delivery_available(_cfg()) is False


def test_build_overload_pause_email_content_and_forbidden_words() -> None:
    offer = _make_offer(
        offer_id="off-99",
        grade="professional",
        provider="acme-gpu",
        model="acme/llama-70b",
    )
    pause = _make_pause(
        offer_id="off-99",
        report_count=4,
        window_seconds=300,
        status_codes=(401, 404),
        last_status_code=404,
    )
    portal_url = "https://trustedrouter.com/provider/acme-gpu"
    message = build_overload_pause_email(
        to="ops@acme.example",
        offer=offer,
        pause=pause,
        portal_url=portal_url,
    )

    assert message.to == "ops@acme.example"
    assert message.mail_class == "pool_offer_paused"
    assert message.sender_profile == "alerts"
    assert (
        message.subject
        == "Pool turned off your offer for acme/llama-70b: requests to it failed"
    )
    assert message.html_body is not None

    for body in (message.text_body, message.html_body):
        assert "off-99" in body
        assert "acme/llama-70b" in body
        assert "professional" in body
        assert "4" in body
        assert "5 minutes" in body
        assert "404" in body
        assert "401, 404" in body
        assert portal_url in body
        lower = body.lower()
        assert "stopped sending work" in lower
        assert "stays off" in lower
        assert "offers page" in lower

    for surface in (message.subject, message.text_body, message.html_body):
        lower = surface.lower()
        for forbidden in ("overload", "overloaded", "busy", "buyer", "gateway", "order", "grant"):
            assert forbidden not in lower, f"unexpected word {forbidden!r} in email"

    open_offer = _make_offer(
        offer_id="off-100",
        grade="professional-open",
        provider="acme-gpu",
        model="acme/llama-70b",
    )
    open_msg = build_overload_pause_email(
        to="ops@acme.example",
        offer=open_offer,
        pause=pause,
        portal_url=portal_url,
    )
    assert open_msg.html_body is not None
    assert "(grade: professional-open)" in open_msg.text_body
    assert "(grade: professional-open)" in open_msg.html_body


def test_build_overload_pause_email_escapes_html_in_model_name() -> None:
    tricky_model = "vendor/a<b&c>\"'"
    offer = _make_offer(model=tricky_model)
    pause = _make_pause(status_codes=(503,), last_status_code=503)
    message = build_overload_pause_email(
        to="ops@acme.example",
        offer=offer,
        pause=pause,
        portal_url="https://trustedrouter.com/provider/acme-gpu",
    )

    assert tricky_model in message.subject
    assert tricky_model in message.text_body
    assert message.html_body is not None
    assert "vendor/a&lt;b&amp;c&gt;&quot;&#x27;" in message.html_body
    assert "a<b&c" not in message.html_body


@pytest.mark.parametrize(
    ("window_seconds", "expected_text"),
    [
        (60, "1 minute"),
        (300, "5 minutes"),
        (90, "90 seconds"),
    ],
)
def test_build_overload_pause_email_formats_window_units(
    window_seconds: int,
    expected_text: str,
) -> None:
    offer = _make_offer()
    pause = _make_pause(window_seconds=window_seconds, status_codes=(503,), last_status_code=503)
    message = build_overload_pause_email(
        to="ops@acme.example",
        offer=offer,
        pause=pause,
        portal_url="https://trustedrouter.com/provider/acme-gpu",
    )
    assert expected_text in message.text_body
    assert message.html_body is not None
    assert expected_text in message.html_body


def test_provider_account_prefix_constant_and_pause_from_row() -> None:
    assert PROVIDER_ACCOUNT_PREFIX == "provider_account:"
    created = datetime(2026, 6, 1, 12, 5, 0, tzinfo=UTC)
    pause = overload_mod._pause_from_row((9, "off-9", 3, 300, "400, 503", 400, created, 2))
    assert pause == OverloadPause(
        pause_id=9,
        offer_id="off-9",
        report_count=3,
        window_seconds=300,
        status_codes=(400, 503),
        last_status_code=400,
        created_at=created,
        account_reports=2,
    )


def test_build_overload_pause_email_account_reports_shapes_and_no_overload() -> None:
    offer = _make_offer(
        offer_id="off-acct",
        grade="advanced",
        provider="acme-gpu",
        model="acme/model-70b",
    )
    portal_url = "https://trustedrouter.com/provider/acme-gpu"
    forbidden = ("overload", "overloaded", "busy", "buyer", "gateway", "order", "grant")

    # 1. Zero provider-account reports: exact existing text and HTML with no added sentence.
    zero_pause = _make_pause(
        offer_id="off-acct",
        report_count=3,
        window_seconds=300,
        status_codes=(503,),
        last_status_code=503,
        account_reports=0,
    )
    zero_msg = build_overload_pause_email(
        to="ops@acme.example",
        offer=offer,
        pause=zero_pause,
        portal_url=portal_url,
    )
    assert zero_msg.html_body is not None
    assert zero_msg.text_body == (
        "Pool turned off your offer off-acct for acme/model-70b "
        "(grade: advanced) because requests to it failed.\n\n"
        "What we saw: 3 requests failed in the last 5 minutes. "
        "The most recent failure returned HTTP 503. "
        "HTTP statuses seen: 503.\n\n"
        "Pool has stopped sending work to this offer. "
        "The offer stays off and does not come back on by itself.\n\n"
        "Once you have fixed the cause, turn the offer back on from the offers "
        f"page of your provider portal:\n{portal_url}"
    )
    assert zero_msg.html_body == (
        "<p>Pool turned off your offer <code>off-acct</code> for "
        "<strong>acme/model-70b</strong> (grade: advanced) because requests to it failed.</p>"
        "<p>What we saw: 3 requests failed in the last 5 minutes. "
        "The most recent failure returned HTTP 503. "
        "HTTP statuses seen: 503.</p>"
        "<p>Pool has stopped sending work to this offer. "
        "The offer stays off and does not come back on by itself.</p>"
        "<p>Once you have fixed the cause, turn the offer back on from the offers "
        f'page of your provider portal: <a href="{portal_url}">{portal_url}</a>.</p>'
    )
    for surface in (zero_msg.subject, zero_msg.text_body, zero_msg.html_body):
        assert "account at the provider refused" not in surface
        lower = surface.lower()
        for word in forbidden:
            assert word not in lower, f"unexpected word {word!r} in zero-account email"

    # 2. Some (but not all) counted reports were provider-account reports.
    some_pause = _make_pause(
        offer_id="off-acct",
        report_count=3,
        window_seconds=300,
        status_codes=(400, 503),
        last_status_code=400,
        account_reports=1,
    )
    some_msg = build_overload_pause_email(
        to="ops@acme.example",
        offer=offer,
        pause=some_pause,
        portal_url=portal_url,
    )
    assert some_msg.html_body is not None
    expected_some = (
        "HTTP statuses seen: 400, 503. "
        "In 1 of them your account at the provider refused the request "
        "(an upstream account rejection)."
    )
    assert expected_some + "\n\n" in some_msg.text_body
    assert expected_some + "</p>" in some_msg.html_body
    for surface in (some_msg.subject, some_msg.text_body, some_msg.html_body):
        assert "In each of them" not in surface
        lower = surface.lower()
        for word in forbidden:
            assert word not in lower, f"unexpected word {word!r} in partial-account email"

    # 3. Every counted report was a provider-account report.
    all_pause = _make_pause(
        offer_id="off-acct",
        report_count=3,
        window_seconds=300,
        status_codes=(400,),
        last_status_code=400,
        account_reports=3,
    )
    all_msg = build_overload_pause_email(
        to="ops@acme.example",
        offer=offer,
        pause=all_pause,
        portal_url=portal_url,
    )
    assert all_msg.html_body is not None
    expected_all = (
        "HTTP statuses seen: 400. "
        "In each of them your account at the provider refused the request "
        "(an upstream account rejection)."
    )
    assert expected_all + "\n\n" in all_msg.text_body
    assert expected_all + "</p>" in all_msg.html_body
    for surface in (all_msg.subject, all_msg.text_body, all_msg.html_body):
        assert "In 3 of them" not in surface
        lower = surface.lower()
        for word in forbidden:
            assert word not in lower, f"unexpected word {word!r} in all-account email"


def test_email_overload_pause_recipients_filtering_dedup_and_metadata(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    settings = Settings(
        _env_file=None,
        environment="test",
        trusted_domain="pool.example.com",
    )
    offer = _make_offer(offer_id="off-77", provider="acme-gpu", model="acme/m-1")
    pause = _make_pause(offer_id="off-77", status_codes=(404, 503), last_status_code=503)

    viewer = store.ensure_user(
        "viewer-u", "viewer@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    admin = store.ensure_user(
        "admin-u", "admin@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    dup_viewer = store.ensure_user(
        "dup-u", "placeholder@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    dup_viewer.email = "  VIEWER@ACME.EXAMPLE  "

    no_email = store.ensure_user(
        "no-email-u", "none@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    no_email.email = None

    blank_email = store.ensure_user(
        "blank-email-u", "blank@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    blank_email.email = "   "

    unverified = store.ensure_user(
        "unverified-u", "unverified@acme.example", email_verified=False, trial_credit_microdollars=0
    )
    disabled = store.ensure_user(
        "disabled-u", "disabled@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    disabled.disabled = True

    suspended = store.ensure_user(
        "suspended-u", "suspended@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    suspended.suspended = True

    closed = store.ensure_user(
        "closed-u", "closed@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    closed.account_closed_at = "2026-05-01T00:00:00Z"

    missing_user = store.ensure_user(
        "ghost-u", "ghost@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    other_provider_user = store.ensure_user(
        "other-u", "other@other.example", email_verified=True, trial_credit_microdollars=0
    )

    store.grant_provider_access(viewer.id, "acme-gpu", role="viewer")
    store.grant_provider_access(admin.id, "acme-gpu", role="admin")
    store.grant_provider_access(dup_viewer.id, "acme-gpu", role="admin")
    store.grant_provider_access(no_email.id, "acme-gpu", role="admin")
    store.grant_provider_access(blank_email.id, "acme-gpu", role="admin")
    store.grant_provider_access(unverified.id, "acme-gpu", role="admin")
    store.grant_provider_access(disabled.id, "acme-gpu", role="admin")
    store.grant_provider_access(suspended.id, "acme-gpu", role="admin")
    store.grant_provider_access(closed.id, "acme-gpu", role="admin")
    store.grant_provider_access(missing_user.id, "acme-gpu", role="admin")
    store.users.pop(missing_user.id)
    store.grant_provider_access(other_provider_user.id, "other-gpu", role="admin")

    fake_email = _FakeEmailService()
    progress: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    with caplog.at_level(logging.DEBUG, logger=overload_mod.logger.name):
        outcome = email_overload_pause(settings, pause, offer, progress, store=store)

    assert outcome == AnnounceOutcome(recipients=2, sent=2, outstanding=0)
    first_viewer = min((viewer, dup_viewer), key=lambda user: user.id)
    assert set(progress.recorded) == {first_viewer.id, admin.id}
    expected_viewer_email = (first_viewer.email or "").strip()
    assert {msg.to for msg in fake_email.sent} == {expected_viewer_email, "admin@acme.example"}
    expected_portal = "https://pool.example.com/provider/acme-gpu"
    for msg in fake_email.sent:
        assert msg.mail_class == "pool_offer_paused"
        assert msg.sender_profile == "alerts"
        assert expected_portal in msg.text_body
        assert msg.html_body is not None
        assert expected_portal in msg.html_body

    for record in caplog.records:
        assert "@acme.example" not in record.getMessage().lower()


def test_email_overload_pause_preserves_address_case_and_dedups_case_insensitively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")

    # Single user with upper-case letters and surrounding whitespace receives exact stripped spelling.
    solo = store.ensure_user(
        "solo-u", "solo@upper.example", email_verified=True, trial_credit_microdollars=0
    )
    solo.email = "  Ops.Team+Alerts@Upper.Example  "
    store.grant_provider_access(solo.id, "upper-gpu", role="admin")

    fake_email_solo = _FakeEmailService()
    solo_progress: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email_solo)
    solo_outcome = email_overload_pause(
        settings,
        _make_pause(offer_id="off-upper"),
        _make_offer(offer_id="off-upper", provider="upper-gpu"),
        solo_progress,
        store=store,
    )
    assert solo_outcome == AnnounceOutcome(recipients=1, sent=1, outstanding=0)
    assert solo_progress.recorded == [solo.id]
    assert [msg.to for msg in fake_email_solo.sent] == ["Ops.Team+Alerts@Upper.Example"]

    # Two users whose addresses differ only in case receive one message with the first spelling met.
    u_a = store.ensure_user(
        "case-a", "case-a@dup.example", email_verified=True, trial_credit_microdollars=0
    )
    u_b = store.ensure_user(
        "case-b", "case-b@dup.example", email_verified=True, trial_credit_microdollars=0
    )
    first_user, second_user = sorted([u_a, u_b], key=lambda user: user.id)
    first_user.email = "  Mixed.Case@Dup.Example  "
    second_user.email = "mixed.case@dup.example"
    store.grant_provider_access(first_user.id, "dup-gpu", role="viewer")
    store.grant_provider_access(second_user.id, "dup-gpu", role="admin")

    fake_email_dup = _FakeEmailService()
    dup_progress: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email_dup)
    dup_outcome = email_overload_pause(
        settings,
        _make_pause(offer_id="off-dup"),
        _make_offer(offer_id="off-dup", provider="dup-gpu"),
        dup_progress,
        store=store,
    )
    assert dup_outcome == AnnounceOutcome(recipients=1, sent=1, outstanding=0)
    assert dup_progress.recorded == [first_user.id]
    assert [msg.to for msg in fake_email_dup.sent] == ["Mixed.Case@Dup.Example"]


def test_email_overload_pause_continues_past_send_errors_and_false_returns(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-88", provider="acme-gpu")
    pause = _make_pause(offer_id="off-88")

    u_raise = store.ensure_user(
        "u-raise", "raise@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    u_false = store.ensure_user(
        "u-false", "false@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    u_ok = store.ensure_user(
        "u-ok", "ok@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    for user in (u_raise, u_false, u_ok):
        store.grant_provider_access(user.id, "acme-gpu", role="viewer")

    fake_email = _FakeEmailService(
        fail_for={"raise@acme.example"},
        return_false_for={"false@acme.example"},
    )
    progress: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    with caplog.at_level(logging.INFO, logger=overload_mod.logger.name):
        outcome = email_overload_pause(settings, pause, offer, progress, store=store)

    assert outcome == AnnounceOutcome(recipients=3, sent=1, outstanding=2)
    assert progress.recorded == [u_ok.id]
    assert {msg.to for msg in fake_email.sent} == {
        "raise@acme.example",
        "false@acme.example",
        "ok@acme.example",
    }
    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 2
    send_failed = [
        r for r in error_records if "auction_overload.announce_send_failed" in r.getMessage()
    ]
    not_sent = [
        r for r in error_records if "auction_overload.announce_not_sent" in r.getMessage()
    ]
    assert len(send_failed) == 1
    assert send_failed[0].exc_info is None
    assert "error_type=RuntimeError" in send_failed[0].getMessage()
    assert "off-88" in send_failed[0].getMessage()
    assert len(not_sent) == 1
    assert not_sent[0].exc_info is None
    assert "reason=send_returned_false" in not_sent[0].getMessage()
    assert "off-88" in not_sent[0].getMessage()
    formatter = logging.Formatter()
    for record in error_records:
        formatted = formatter.format(record)
        assert "raise@acme.example" not in formatted
        assert "false@acme.example" not in formatted


def test_email_overload_pause_skips_suppressed_addresses_and_returns_zero_when_only_one(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")

    sup_only_user = store.ensure_user(
        "u-sup-only", "suppressed@only.example", email_verified=True, trial_credit_microdollars=0
    )
    store.grant_provider_access(sup_only_user.id, "sup-only-gpu", role="admin")

    fake_email_only = _FakeEmailService(suppressed={"suppressed@only.example"})
    progress_only: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email_only)
    with caplog.at_level(logging.INFO, logger=overload_mod.logger.name):
        only_outcome = email_overload_pause(
            settings,
            _make_pause(offer_id="off-sup-only"),
            _make_offer(offer_id="off-sup-only", provider="sup-only-gpu"),
            progress_only,
            store=store,
        )
    assert only_outcome == AnnounceOutcome(recipients=0, sent=0, outstanding=0)
    assert fake_email_only.sent == []
    assert progress_only.recorded == []
    assert any("auction_overload.announce_no_recipients" in r.getMessage() for r in caplog.records)

    # With one suppressed and one unsuppressed recipient, only the unsuppressed one is emailed.
    u_sup = store.ensure_user(
        "u-sup", "bounced@mixed.example", email_verified=True, trial_credit_microdollars=0
    )
    u_good = store.ensure_user(
        "u-good", "active@mixed.example", email_verified=True, trial_credit_microdollars=0
    )
    store.grant_provider_access(u_sup.id, "mixed-gpu", role="admin")
    store.grant_provider_access(u_good.id, "mixed-gpu", role="viewer")

    fake_email_mixed = _FakeEmailService(suppressed={"bounced@mixed.example"})
    progress_mixed: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email_mixed)
    mixed_outcome = email_overload_pause(
        settings,
        _make_pause(offer_id="off-mixed"),
        _make_offer(offer_id="off-mixed", provider="mixed-gpu"),
        progress_mixed,
        store=store,
    )
    assert mixed_outcome == AnnounceOutcome(recipients=1, sent=1, outstanding=0)
    assert [msg.to for msg in fake_email_mixed.sent] == ["active@mixed.example"]
    assert progress_mixed.recorded == [u_good.id]


def test_email_overload_pause_partial_failure_records_first_only_and_retry_sends_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-partial", provider="acme-gpu")
    pause = _make_pause(offer_id="off-partial")

    u_a = store.ensure_user(
        "u-a", "a@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    u_b = store.ensure_user(
        "u-b", "b@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    first_user, second_user = sorted([u_a, u_b], key=lambda user: user.id)
    first_user.email = "first@acme.example"
    second_user.email = "second@acme.example"
    store.grant_provider_access(first_user.id, "acme-gpu", role="admin")
    store.grant_provider_access(second_user.id, "acme-gpu", role="viewer")

    # Attempt 1: second send fails -> sent=1, outstanding=1, record_sent called for first only.
    first_email = _FakeEmailService(return_false_for={"second@acme.example"})
    progress1: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: first_email)
    outcome1 = email_overload_pause(settings, pause, offer, progress1, store=store)

    assert outcome1 == AnnounceOutcome(recipients=2, sent=1, outstanding=1)
    assert progress1.recorded == [first_user.id]
    assert [msg.to for msg in first_email.sent] == ["first@acme.example", "second@acme.example"]

    # Attempt 2: first user is in already_sent() -> sends only to second and finishes.
    second_email = _FakeEmailService()
    progress2: Any = _FakeProgress(already=frozenset({first_user.id}))
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: second_email)
    outcome2 = email_overload_pause(settings, pause, offer, progress2, store=store)

    assert outcome2 == AnnounceOutcome(recipients=2, sent=1, outstanding=0)
    assert progress2.recorded == [second_user.id]
    assert [msg.to for msg in second_email.sent] == ["second@acme.example"]


def test_email_overload_pause_out_of_time_sends_nothing_and_reports_everyone_outstanding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ANNOUNCE_SEND_SECONDS == 240

    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-timeout", provider="acme-gpu")
    pause = _make_pause(offer_id="off-timeout")

    for idx in (1, 2):
        user = store.ensure_user(
            f"u-t{idx}", f"t{idx}@acme.example", email_verified=True, trial_credit_microdollars=0
        )
        store.grant_provider_access(user.id, "acme-gpu", role="viewer")

    fake_email = _FakeEmailService()
    progress: Any = _FakeProgress(out_of_time=True)
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    outcome = email_overload_pause(settings, pause, offer, progress, store=store)
    assert outcome == AnnounceOutcome(recipients=2, sent=0, outstanding=2)
    assert fake_email.sent == []
    assert progress.recorded == []

    # Verify AnnounceProgress.out_of_time flips at ANNOUNCE_SEND_SECONDS = 240.
    clock = [1000.0]
    monkeypatch.setattr(overload_mod.time, "monotonic", lambda: clock[0])
    real_progress = AnnounceProgress(
        pool=_ForbidPool(),  # type: ignore[arg-type]
        pause_id=7,
        already_sent=frozenset(),
        started_at=1000.0,
    )
    clock[0] = 1239.9
    assert real_progress.out_of_time() is False
    clock[0] = 1240.0
    assert real_progress.out_of_time() is True


def test_send_and_announce_failure_logs_never_contain_recipient_address(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    recipient_address = "private-ops@provider-alerts.example"
    formatter = logging.Formatter()

    # 1) email_overload_pause when email_service.send raises with the address in the message.
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-noleak", provider="acme-gpu")
    pause = _make_pause(offer_id="off-noleak")
    user = store.ensure_user(
        "u-private", recipient_address, email_verified=True, trial_credit_microdollars=0
    )
    store.grant_provider_access(user.id, "acme-gpu", role="admin")

    fake_email = _FakeEmailService(
        fail_for={recipient_address},
        fail_message="SES rejected recipient {address} (550 Mailbox unavailable)",
    )
    progress: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    with caplog.at_level(logging.DEBUG):
        outcome = email_overload_pause(settings, pause, offer, progress, store=store)

    assert outcome == AnnounceOutcome(recipients=1, sent=0, outstanding=1)
    send_errors = [
        r for r in caplog.records if "auction_overload.announce_send_failed" in r.getMessage()
    ]
    assert len(send_errors) == 1
    assert send_errors[0].exc_info is None
    assert "error_type=RuntimeError" in send_errors[0].getMessage()
    for record in caplog.records:
        assert recipient_address not in formatter.format(record).lower()

    # 2) OverloadWatch._announce_offer when announce itself raises with the address in its message.
    caplog.clear()

    class _FakeCursor:
        def __init__(self, *, row: Any = None, rows: list[Any] | None = None, rowcount: int = 1):
            self._row = row
            self._rows = rows if rows is not None else []
            self.rowcount = rowcount

        def fetchone(self) -> Any:
            return self._row

        def fetchall(self) -> list[Any]:
            return self._rows

    class _FakeConn:
        def execute(self, sql: str, _params: Any = None) -> _FakeCursor:
            if "RETURNING pause_id" in sql:
                return _FakeCursor(
                    row=(
                        pause.pause_id,
                        pause.offer_id,
                        pause.report_count,
                        pause.window_seconds,
                        "503",
                        pause.last_status_code,
                        pause.created_at,
                        pause.account_reports,
                    )
                )
            if "FROM auction_overload_pause_emails" in sql:
                return _FakeCursor(rows=[])
            return _FakeCursor(rowcount=1)

        @contextmanager
        def transaction(self) -> Iterator[None]:
            yield

    class _FakePool:
        @contextmanager
        def connection(self) -> Iterator[_FakeConn]:
            yield _FakeConn()

    class _FakeBook:
        def get_offer(self, offer_id: str) -> Offer | None:
            return offer if offer_id == offer.offer_id else None

    fake_pool: Any = _FakePool()
    fake_book: Any = _FakeBook()
    watch = OverloadWatch(
        book=fake_book,
        pool=fake_pool,
        threshold=3,
        window_seconds=300,
        counted_statuses=DEFAULT_COUNTED_STATUSES,
    )

    def raising_announce(_p: OverloadPause, _o: Offer, _prog: AnnounceProgress) -> AnnounceOutcome:
        raise RuntimeError(f"delivery boom for {recipient_address}")

    with caplog.at_level(logging.DEBUG):
        assert watch._announce_offer(offer.offer_id, raising_announce) is False

    announce_errors = [
        r for r in caplog.records if "auction_overload.announce_failed" in r.getMessage()
    ]
    assert len(announce_errors) == 1
    assert announce_errors[0].exc_info is None
    assert "error_type=RuntimeError" in announce_errors[0].getMessage()
    for record in caplog.records:
        assert recipient_address not in formatter.format(record).lower()

    # 3a) _announce_unsent_pauses driving real _overload_announce -> email_overload_pause -> send raising.
    caplog.clear()
    from trusted_router.storage import STORE

    sweep_user = STORE.ensure_user(
        "u-sweep-private", recipient_address, email_verified=True, trial_credit_microdollars=0
    )
    STORE.grant_provider_access(sweep_user.id, "acme-gpu", role="admin")

    class _CallingSweepWatch:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def announce_unsent(self, announce: Any, *, limit: int = 20) -> int:
            _ = limit
            result = announce(pause, offer, _FakeProgress())
            assert result == AnnounceOutcome(recipients=1, sent=0, outstanding=1)
            return 0

    monkeypatch.setattr(overload_mod, "OverloadWatch", _CallingSweepWatch)
    auction_routes_mod._reset_announce_sweep_for_tests()
    fake_service: Any = SimpleNamespace(
        book=object(),
        book_pool=object(),
        fence=SimpleNamespace(require_verified=lambda: None),
    )

    with caplog.at_level(logging.DEBUG):
        auction_routes_mod._announce_unsent_pauses(settings, fake_service)

    assert any("auction_overload.announce_send_failed" in r.getMessage() for r in caplog.records)
    for record in caplog.records:
        assert recipient_address not in formatter.format(record).lower()

    # 3b) _announce_unsent_pauses when the sweep itself raises with the address.
    caplog.clear()

    class _BoomSweepWatch:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def announce_unsent(self, _announce: Any, *, limit: int = 20) -> int:
            _ = limit
            raise RuntimeError(f"transport error for {recipient_address}")

    monkeypatch.setattr(overload_mod, "OverloadWatch", _BoomSweepWatch)
    auction_routes_mod._reset_announce_sweep_for_tests()

    with caplog.at_level(logging.DEBUG):
        auction_routes_mod._announce_unsent_pauses(settings, fake_service)

    sweep_errors = [
        r for r in caplog.records if "auction.announce_sweep_failed" in r.getMessage()
    ]
    assert len(sweep_errors) == 1
    assert sweep_errors[0].exc_info is None
    assert "error_type=RuntimeError" in sweep_errors[0].getMessage()
    for record in caplog.records:
        assert recipient_address not in formatter.format(record).lower()


def test_email_overload_pause_logs_error_when_no_recipients(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-empty", provider="orphan-gpu")
    pause = _make_pause(offer_id="off-empty")

    # Add an unverified user to confirm filtering down to zero also logs the error.
    unverified = store.ensure_user(
        "u-unv", "unv@orphan.example", email_verified=False, trial_credit_microdollars=0
    )
    store.grant_provider_access(unverified.id, "orphan-gpu", role="admin")

    fake_email = _FakeEmailService()
    progress: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    with caplog.at_level(logging.INFO, logger=overload_mod.logger.name):
        outcome = email_overload_pause(settings, pause, offer, progress, store=store)

    assert outcome == AnnounceOutcome(recipients=0, sent=0, outstanding=0)
    assert progress.recorded == []
    assert fake_email.sent == []
    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 1
    rendered = error_records[0].getMessage()
    assert "off-empty" in rendered
    assert "orphan-gpu" in rendered
    assert "unv@orphan.example" not in rendered


def test_announce_progress_deadline_and_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    # With a deadline earlier than ANNOUNCE_SEND_SECONDS, deadline binds first.
    fake_clock = [1000.0]
    with_deadline = AnnounceProgress(
        pool=_ForbidPool(),  # type: ignore[arg-type]
        pause_id=7,
        already_sent=frozenset(),
        started_at=1000.0,
        deadline=1020.0,
        clock=lambda: fake_clock[0],
    )
    fake_clock[0] = 1019.9
    assert with_deadline.out_of_time() is False
    fake_clock[0] = 1020.0
    assert with_deadline.out_of_time() is True

    # With no deadline, behaviour is unchanged (only ANNOUNCE_SEND_SECONDS applies).
    fake_clock[0] = 1000.0
    no_deadline = AnnounceProgress(
        pool=_ForbidPool(),  # type: ignore[arg-type]
        pause_id=7,
        already_sent=frozenset(),
        started_at=1000.0,
        clock=lambda: fake_clock[0],
    )
    fake_clock[0] = 1020.0
    assert no_deadline.out_of_time() is False
    fake_clock[0] = 1000.0 + ANNOUNCE_SEND_SECONDS - 0.1
    assert no_deadline.out_of_time() is False
    fake_clock[0] = 1000.0 + ANNOUNCE_SEND_SECONDS
    assert no_deadline.out_of_time() is True

    # With a deadline beyond ANNOUNCE_SEND_SECONDS, ANNOUNCE_SEND_SECONDS still binds.
    fake_clock[0] = 1000.0
    far_deadline = AnnounceProgress(
        pool=_ForbidPool(),  # type: ignore[arg-type]
        pause_id=7,
        already_sent=frozenset(),
        started_at=1000.0,
        deadline=2000.0,
        clock=lambda: fake_clock[0],
    )
    fake_clock[0] = 1000.0 + ANNOUNCE_SEND_SECONDS
    assert far_deadline.out_of_time() is True

    # When clock is None, time.monotonic() is resolved dynamically at call time.
    mod_clock = [500.0]
    monkeypatch.setattr(overload_mod.time, "monotonic", lambda: mod_clock[0])
    default_clock_progress = AnnounceProgress(
        pool=_ForbidPool(),  # type: ignore[arg-type]
        pause_id=7,
        already_sent=frozenset(),
        deadline=515.0,
    )
    mod_clock[0] = 514.9
    assert default_clock_progress.out_of_time() is False
    mod_clock[0] = 515.0
    assert default_clock_progress.out_of_time() is True


def test_email_overload_pause_stops_when_still_owed_turns_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-resumed-mid", provider="acme-gpu")
    pause = _make_pause(pause_id=19, offer_id="off-resumed-mid")

    for idx in (1, 2, 3):
        user = store.ensure_user(
            f"u-mid-{idx}",
            f"mid{idx}@acme.example",
            email_verified=True,
            trial_credit_microdollars=0,
        )
        store.grant_provider_access(user.id, "acme-gpu", role="admin")

    fake_email = _FakeEmailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    answers = iter([True, False])
    still_owed_calls = 0

    def _still_owed() -> bool:
        nonlocal still_owed_calls
        still_owed_calls += 1
        return next(answers)

    progress: Any = _FakeProgress(still_owed=_still_owed)

    with caplog.at_level(logging.DEBUG, logger=overload_mod.logger.name):
        outcome = email_overload_pause(settings, pause, offer, progress, store=store)

    assert outcome == AnnounceOutcome(recipients=3, sent=1, outstanding=2)
    assert len(fake_email.sent) == 1
    assert len(progress.recorded) == 1
    assert still_owed_calls == 2

    stopped_records = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and r.getMessage()
        == "auction_overload.announce_stopped offer_id=off-resumed-mid pause_id=19 reason=no_longer_owed"
    ]
    assert len(stopped_records) == 1

    formatter = logging.Formatter()
    for record in caplog.records:
        assert "@acme.example" not in formatter.format(record).lower()


def test_email_overload_pause_logs_out_of_time_once_between_recipients_and_not_when_complete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-oot-mid", provider="acme-gpu")
    pause = _make_pause(pause_id=31, offer_id="off-oot-mid")

    emails: list[str] = []
    user_ids: list[str] = []
    for idx in (1, 2, 3):
        addr = f"oot-mid-{idx}@acme.example"
        user = store.ensure_user(
            f"u-oot-mid-{idx}", addr, email_verified=True, trial_credit_microdollars=0
        )
        store.grant_provider_access(user.id, "acme-gpu", role="admin")
        emails.append(addr)
        user_ids.append(user.id)

    clock = [1000.0]
    deadline = 1010.0

    class _ClockAdvancingEmailService(_FakeEmailService):
        def send(self, message: EmailMessage) -> bool:
            ok = super().send(message)
            clock[0] += 10.0
            return ok

    fake_email = _ClockAdvancingEmailService()
    progress: Any = _FakeProgress(out_of_time=lambda: clock[0] >= deadline)
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    with caplog.at_level(logging.DEBUG):
        outcome = email_overload_pause(settings, pause, offer, progress, store=store)

    assert outcome == AnnounceOutcome(recipients=3, sent=1, outstanding=2)
    assert len(fake_email.sent) == 1
    assert len(progress.recorded) == 1

    oot_records = [
        r for r in caplog.records if "auction_overload.announce_out_of_time" in r.getMessage()
    ]
    assert len(oot_records) == 1
    assert oot_records[0].levelno == logging.ERROR
    assert (
        oot_records[0].getMessage()
        == "auction_overload.announce_out_of_time offer_id=off-oot-mid pause_id=31 sent=1 outstanding=2"
    )
    _assert_no_pii_in_logs(caplog, emails=tuple(emails), user_ids=tuple(user_ids))

    # A delivery that is not cut short by time logs no announce_out_of_time record.
    caplog.clear()
    complete_email = _FakeEmailService()
    complete_progress: Any = _FakeProgress(out_of_time=False)
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: complete_email)

    with caplog.at_level(logging.DEBUG):
        complete_outcome = email_overload_pause(
            settings, pause, offer, complete_progress, store=store
        )

    assert complete_outcome == AnnounceOutcome(recipients=3, sent=3, outstanding=0)
    assert not any(
        "auction_overload.announce_out_of_time" in r.getMessage() for r in caplog.records
    )
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    _assert_no_pii_in_logs(caplog, emails=tuple(emails), user_ids=tuple(user_ids))


def test_email_overload_pause_logs_out_of_time_when_recipient_lookup_uses_budget(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-oot-lookup", provider="acme-gpu")
    pause = _make_pause(pause_id=32, offer_id="off-oot-lookup")

    emails: list[str] = []
    user_ids: list[str] = []
    for idx in (1, 2):
        addr = f"oot-lookup-{idx}@acme.example"
        user = store.ensure_user(
            f"u-oot-lookup-{idx}", addr, email_verified=True, trial_credit_microdollars=0
        )
        store.grant_provider_access(user.id, "acme-gpu", role="admin")
        emails.append(addr)
        user_ids.append(user.id)

    clock = [1000.0]

    class _SlowLookupStore:
        def list_provider_access_for_provider(self, provider: str) -> Any:
            clock[0] += 30.0
            return store.list_provider_access_for_provider(provider)

        def get_user(self, user_id: str) -> Any:
            return store.get_user(user_id)

    progress = AnnounceProgress(
        pool=_ForbidPool(),  # type: ignore[arg-type]
        pause_id=pause.pause_id,
        already_sent=frozenset(),
        started_at=1000.0,
        deadline=1020.0,
        clock=lambda: clock[0],
    )
    assert progress.out_of_time() is False

    fake_email = _FakeEmailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    with caplog.at_level(logging.DEBUG):
        outcome = email_overload_pause(
            settings, pause, offer, progress, store=_SlowLookupStore()
        )

    assert outcome == AnnounceOutcome(recipients=2, sent=0, outstanding=2)
    assert fake_email.sent == []

    oot_records = [
        r for r in caplog.records if "auction_overload.announce_out_of_time" in r.getMessage()
    ]
    assert len(oot_records) == 1
    assert oot_records[0].levelno == logging.ERROR
    assert (
        oot_records[0].getMessage()
        == "auction_overload.announce_out_of_time offer_id=off-oot-lookup pause_id=32 sent=0 outstanding=2"
    )
    _assert_no_pii_in_logs(caplog, emails=tuple(emails), user_ids=tuple(user_ids))


def test_email_overload_pause_no_longer_owed_logs_info_and_no_out_of_time(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-not-owed-b", provider="acme-gpu")
    pause = _make_pause(pause_id=33, offer_id="off-not-owed-b")

    emails: list[str] = []
    user_ids: list[str] = []
    for idx in (1, 2, 3):
        addr = f"not-owed-{idx}@acme.example"
        user = store.ensure_user(
            f"u-not-owed-{idx}", addr, email_verified=True, trial_credit_microdollars=0
        )
        store.grant_provider_access(user.id, "acme-gpu", role="admin")
        emails.append(addr)
        user_ids.append(user.id)

    answers = iter([True, False])
    out_of_time_calls = 0

    def _out_of_time() -> bool:
        nonlocal out_of_time_calls
        out_of_time_calls += 1
        return out_of_time_calls > 2

    fake_email = _FakeEmailService()
    progress: Any = _FakeProgress(
        out_of_time=_out_of_time,
        still_owed=lambda: next(answers),
    )
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    with caplog.at_level(logging.DEBUG):
        outcome = email_overload_pause(settings, pause, offer, progress, store=store)

    assert outcome == AnnounceOutcome(recipients=3, sent=1, outstanding=2)
    assert len(fake_email.sent) == 1
    assert len(progress.recorded) == 1

    stopped_records = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and r.getMessage()
        == "auction_overload.announce_stopped offer_id=off-not-owed-b pause_id=33 reason=no_longer_owed"
    ]
    assert len(stopped_records) == 1
    assert not any(
        "auction_overload.announce_out_of_time" in r.getMessage() for r in caplog.records
    )
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    _assert_no_pii_in_logs(caplog, emails=tuple(emails), user_ids=tuple(user_ids))


def test_email_overload_pause_logs_not_sent_only_when_send_returns_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    offer = _make_offer(offer_id="off-ret-false", provider="acme-gpu")
    pause = _make_pause(pause_id=41, offer_id="off-ret-false")

    u_ok = store.ensure_user(
        "u-retfalse-ok", "retfalse-ok@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    u_other = store.ensure_user(
        "u-retfalse-bad",
        "retfalse-bad@acme.example",
        email_verified=True,
        trial_credit_microdollars=0,
    )
    store.grant_provider_access(u_ok.id, "acme-gpu", role="admin")
    store.grant_provider_access(u_other.id, "acme-gpu", role="viewer")
    emails = ("retfalse-ok@acme.example", "retfalse-bad@acme.example")
    user_ids = (u_ok.id, u_other.id)

    # 1. send returns False for one of two recipients -> announce_not_sent at ERROR.
    fake_email_false = _FakeEmailService(return_false_for={"retfalse-bad@acme.example"})
    progress_false: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email_false)

    with caplog.at_level(logging.DEBUG):
        outcome_false = email_overload_pause(settings, pause, offer, progress_false, store=store)

    assert outcome_false == AnnounceOutcome(recipients=2, sent=1, outstanding=1)
    assert progress_false.recorded == [u_ok.id]
    not_sent_records = [
        r for r in caplog.records if "auction_overload.announce_not_sent" in r.getMessage()
    ]
    assert len(not_sent_records) == 1
    assert not_sent_records[0].levelno == logging.ERROR
    assert (
        not_sent_records[0].getMessage()
        == "auction_overload.announce_not_sent offer_id=off-ret-false pause_id=41 reason=send_returned_false"
    )
    assert not any(
        "auction_overload.announce_send_failed" in r.getMessage() for r in caplog.records
    )
    _assert_no_pii_in_logs(caplog, emails=emails, user_ids=user_ids)

    # 2. send raising logs announce_send_failed and no announce_not_sent.
    caplog.clear()
    fake_email_raise = _FakeEmailService(
        fail_for={"retfalse-bad@acme.example"},
        fail_message="SES rejected {address}",
    )
    progress_raise: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email_raise)

    with caplog.at_level(logging.DEBUG):
        outcome_raise = email_overload_pause(settings, pause, offer, progress_raise, store=store)

    assert outcome_raise == AnnounceOutcome(recipients=2, sent=1, outstanding=1)
    assert progress_raise.recorded == [u_ok.id]
    send_failed_records = [
        r for r in caplog.records if "auction_overload.announce_send_failed" in r.getMessage()
    ]
    assert len(send_failed_records) == 1
    assert send_failed_records[0].levelno == logging.ERROR
    assert (
        send_failed_records[0].getMessage()
        == "auction_overload.announce_send_failed offer_id=off-ret-false pause_id=41 provider=acme-gpu error_type=RuntimeError"
    )
    assert not any(
        "auction_overload.announce_not_sent" in r.getMessage() for r in caplog.records
    )
    _assert_no_pii_in_logs(caplog, emails=emails, user_ids=user_ids)

    # 3. send returning True for all recipients logs neither.
    caplog.clear()
    fake_email_ok = _FakeEmailService()
    progress_ok: Any = _FakeProgress()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email_ok)

    with caplog.at_level(logging.DEBUG):
        outcome_ok = email_overload_pause(settings, pause, offer, progress_ok, store=store)

    assert outcome_ok == AnnounceOutcome(recipients=2, sent=2, outstanding=0)
    assert set(progress_ok.recorded) == {u_ok.id, u_other.id}
    assert not any(
        "auction_overload.announce_not_sent" in r.getMessage() for r in caplog.records
    )
    assert not any(
        "auction_overload.announce_send_failed" in r.getMessage() for r in caplog.records
    )
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    _assert_no_pii_in_logs(caplog, emails=emails, user_ids=user_ids)


# --- PostgreSQL fixtures and helpers ----------------------------------------


@dataclass
class _OverloadEnv:
    book: AuctionBook
    pool: ConnectionPool[Any]
    admin: psycopg.Connection[Any]
    schema: str


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test OverloadWatch against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[_OverloadEnv]:
    schema = f"auction_overload_test_{uuid.uuid4().hex}"
    admin_conn.execute(f'CREATE SCHEMA "{schema}"')
    pool: ConnectionPool[Any] = ConnectionPool(
        conninfo=pg_dsn,
        kwargs={"options": f"-c search_path={schema}"},
        min_size=1,
        max_size=6,
        open=True,
    )
    book = AuctionBook(pool)
    try:
        book.apply_schema()
    except Exception:
        pool.close()
        admin_conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        raise
    try:
        yield _OverloadEnv(book=book, pool=pool, admin=admin_conn, schema=schema)
    finally:
        pool.close()
        admin_conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def _make_live_offer_and_claimed_grant(
    book: AuctionBook,
    *,
    grade: str = "advanced",
    offer_id: str = "off-1",
    provider: str = "acme-gpu",
    model: str = "acme/model-70b",
    order_id: str = "ord-1",
    gateway_id: str = "gw-1",
) -> tuple[Offer, Grant]:
    if book.get_grade(grade) is None:
        book.add_grade(grade)
    book.place_offer(
        offer_id=offer_id,
        grade=grade,
        owner="acct-seller",
        provider=provider,
        model=model,
        max_concurrency=10,
        limit_price=30_000_000,
    )
    offer = book.resume_offer(offer_id)
    book.place_order(
        order_id=order_id,
        grade=grade,
        owner="acct-buyer",
        batch_id=f"batch-{order_id}",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    book.record_hold_result(order_id, refused=False)
    round_result = book.run_round(grade)
    assert len(round_result.grants) == 1
    claimed = book.claim_grants(gateway_id, limit=1, order_id=order_id)
    assert len(claimed) == 1
    return offer, claimed[0]


def _record_announce(
    target: list[OverloadPause],
    *,
    recipients: int = 1,
    sent: int | None = None,
    outstanding: int = 0,
) -> overload_mod.Announce:
    delivered = recipients if sent is None else sent

    def _announce(
        pause: OverloadPause,
        _offer: Offer,
        progress: AnnounceProgress,
    ) -> AnnounceOutcome:
        target.append(pause)
        for idx in range(delivered):
            progress.record_sent(f"user-{idx + 1}")
        return AnnounceOutcome(
            recipients=recipients,
            sent=delivered,
            outstanding=outstanding,
        )

    return _announce


def _make_watch(
    env: _OverloadEnv,
    *,
    threshold: int = 3,
    timed: bool = False,
    window_seconds: int = 300,
    counted_statuses: frozenset[int] = DEFAULT_COUNTED_STATUSES,
) -> OverloadWatch:
    return OverloadWatch(
        book=env.book,
        pool=env.pool,
        timed=timed,
        threshold=threshold,
        window_seconds=window_seconds,
        counted_statuses=counted_statuses,
    )


@pytest.mark.parametrize(("status", "detail"), [(529, ""), (504, ""), (402, ""), (401, ""), (422, "provider_account:out_of_credit"), (422, "provider_account: rejected")])
def test_postpaid_provider_cooldown_and_alerts(
    env: _OverloadEnv, monkeypatch: pytest.MonkeyPatch, status: int, detail: str,
) -> None:
    from trusted_router.token_auction import alerts, cooldown

    notices: list[OverloadPause] = []
    sentry: list[str] = []
    sentry_messages: list[str] = []

    def capture(
        offer: Offer, *, timed_cooldown: bool, cause: alerts.PauseCause | None = None
    ) -> bool:
        sentry.append(offer.offer_id)
        sentry_messages.append(
            alerts.offer_stopped_message(offer, timed_cooldown=timed_cooldown, cause=cause)
        )
        return True

    monkeypatch.setattr(alerts, "_send", capture)
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    sibling, other = _make_live_offer_and_claimed_grant(
        env.book, grade="second", offer_id="off-2", order_id="ord-2",
    )
    watch = _make_watch(env, timed=True)
    assert not watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=400).offer_paused
    assert not sentry
    assert watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=status, detail=detail).offer_paused
    with env.pool.connection() as conn:
        start, deadline = conn.execute("SELECT created_at, cooldown_until FROM auction_overload_pauses").fetchone()
        assert 899 <= (deadline - start).total_seconds() < 902
        assert round((deadline - start).total_seconds() / 60) == alerts.OFFER_COOLDOWN_MINUTES
        assert cooldown.held_providers(conn) == [offer.provider]
    # A second worker reporting against another grade cannot extend the hold.
    assert _make_watch(env, timed=True).report(grant_id=other.grant_id, gateway_id="gw-1", status_code=503).offer_paused
    assert sentry == [offer.offer_id]
    # The Sentry error for the automatic pause names the 15-minute cooldown and
    # what the counted report said (the uncounted 400 before it is not named).
    why = f"HTTP {status}" + ("; provider account rejected" if detail else "")
    assert sentry_messages == [
        f"Pool 15-minute cooldown: {offer.provider} {offer.model} ({offer.grade}) "
        f"is paused after an upstream error ({why}) and comes back on by itself"
    ]
    with env.pool.connection() as conn:
        assert conn.execute("SELECT cooldown_until FROM auction_overload_pauses").fetchall() == [(deadline,)]
        conn.execute("UPDATE auction_overload_pauses SET cooldown_until = clock_timestamp() - interval '1 second'")
    env.book.run_round(offer.grade)
    assert env.book.get_offer(offer.offer_id).status is OfferStatus.LIVE
    assert env.book.get_offer(sibling.offer_id).status is OfferStatus.LIVE
    # A mail-worker delay doesn't suppress the historical notice or page twice.
    assert watch.announce_unsent(_record_announce(notices)) == 1
    assert watch.announce_unsent(_record_announce(notices)) == 0
    assert len(notices) == 1 and notices[0].last_status_code == status
    message = build_overload_pause_email(to="test@example.com", offer=offer, pause=notices[0], portal_url="/portal")
    assert f"HTTP {status}" in message.text_body and "UTC" in message.text_body
    assert "credit" not in message.text_body and "credit" not in message.html_body
    assert ("account rejection" in message.text_body) == detail.startswith("provider_account:")


@pytest.mark.parametrize("override", ["manual", "suspended", "withdrawn"])
def test_cooldown_never_lifts_operator_or_provider_holds(env: _OverloadEnv, override: str) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, timed=True)
    assert watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=503).offer_paused
    if override == "manual":
        wanted = env.book.pause_offer(offer.offer_id)
    elif override == "suspended":
        wanted = env.book.suspend_offer(offer.offer_id)
    else:
        wanted = env.book.withdraw_offer(offer.offer_id)
    with env.pool.connection() as conn:
        conn.execute("UPDATE auction_overload_pauses SET cooldown_until = clock_timestamp() - interval '1 second'")
    env.book.run_round(offer.grade)
    assert env.book.get_offer(offer.offer_id) == wanted


def test_cooldown_blocks_new_matches_and_existing_offered_grants_only_for_provider(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    sibling, _ = _make_live_offer_and_claimed_grant(env.book, grade="second", offer_id="off-2", order_id="ord-2")

    def place_order(order_id: str) -> None:
        env.book.place_order(order_id=order_id, grade=sibling.grade, owner="buyer", batch_id="b-" + order_id,
                             limit_price=50_000_000, quantity=1, hold_microdollars=1_000_000,
                             lifetime_seconds=3600, on_deadline=OnDeadline.SPOT)
        env.book.record_hold_result(order_id, refused=False)

    place_order("before")
    unclaimed, = env.book.run_round(sibling.grade).grants
    assert _make_watch(env, timed=True).report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=429).offer_paused
    place_order("after")
    assert not env.book.run_round(sibling.grade).grants
    assert not env.book.claim_grants("gw-2", order_id="before")
    assert not env.book.claim_grants("gw-2", grade=sibling.grade)
    assert not env.book.claim_grants("gw-2")
    env.book.place_offer(offer_id="available", grade=sibling.grade, owner="seller", provider="other", model="other/m",
                         max_concurrency=2, limit_price=30_000_000)
    env.book.resume_offer("available")
    new, = env.book.run_round(sibling.grade).grants
    assert new.offer_id == "available"
    assert [g.grant_id for g in env.book.claim_grants("gw-2")] == [new.grant_id]
    with env.pool.connection() as conn:
        conn.execute("UPDATE auction_overload_pauses SET cooldown_until = clock_timestamp() - interval '1 second'")
    assert [g.grant_id for g in env.book.claim_grants("gw-2")] == [unclaimed.grant_id]


def test_enabling_cooldowns_does_not_expire_legacy_holds(env: _OverloadEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.token_auction import alerts, cooldown, schema_cli

    sentry_messages: list[str] = []

    def capture(
        offer: Offer, *, timed_cooldown: bool, cause: alerts.PauseCause | None = None
    ) -> bool:
        sentry_messages.append(
            alerts.offer_stopped_message(offer, timed_cooldown=timed_cooldown, cause=cause)
        )
        return True

    monkeypatch.setattr(alerts, "_send", capture)
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    with env.pool.connection() as conn:
        conn.execute("ALTER TABLE auction_overload_pauses DROP COLUMN cooldown_until")
        assert not cooldown.ready(conn)
    watch = _make_watch(env, timed=True)
    answers = [watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=503).offer_paused for _ in range(3)]
    assert answers == [False, False, True]
    # Without the cooldown column the hold is undated, so Sentry must not promise
    # it comes back; it still names what the reports said.
    assert sentry_messages == [
        f"Pool offer turned off: {offer.provider} {offer.model} ({offer.grade}) "
        "is paused by Pool after an upstream error (HTTP 503)"
    ]
    service = SimpleNamespace(book_pool=env.pool, close=lambda: None)
    monkeypatch.setattr(schema_cli, "init_sentry", lambda _: None)
    config = Settings(auction_enabled=True, auction_database_url="postgresql://localhost/test")
    for _ in range(2):
        assert schema_cli.main(["--provider-cooldowns-only"], settings=config, service=service) == 0
    with env.pool.connection() as conn:
        assert cooldown.ready(conn)
        assert not cooldown.has_timed_pause(conn, offer.offer_id)
        assert cooldown.held_providers(conn) == []
    env.book.run_round(offer.grade)
    assert env.book.get_offer(offer.offer_id).status is OfferStatus.PAUSED


def test_concurrent_cooldowns_create_one_provider_incident(env: _OverloadEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from trusted_router.token_auction import alerts

    _, first = _make_live_offer_and_claimed_grant(env.book)
    _, second = _make_live_offer_and_claimed_grant(env.book, grade="second", offer_id="off-2", order_id="ord-2")
    sentry: list[str] = []
    def capture(
        offer: Offer, *, timed_cooldown: bool, cause: alerts.PauseCause | None = None
    ) -> bool:
        assert timed_cooldown
        assert cause is not None and cause.status_codes == (502,)
        sentry.append(offer.offer_id)
        return True
    monkeypatch.setattr(alerts, "_send", capture)
    start = threading.Barrier(2)
    def report(grant: Grant) -> bool:
        start.wait(timeout=10)
        return _make_watch(env, timed=True).report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=502).offer_paused
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(report, (first, second))) == [True, True]
    assert len(sentry) == 1
    notices: list[OverloadPause] = []
    assert _make_watch(env, timed=True).announce_unsent(_record_announce(notices)) == 1
    assert [p.offer_id for p in notices] == sentry


def _fetch_pauses(pool: ConnectionPool[Any], offer_id: str) -> list[tuple[Any, ...]]:
    with pool.connection() as conn, conn.transaction():
        return list(
            conn.execute(
                """
                SELECT pause_id, offer_id, resume_event_id, report_count, window_seconds,
                       status_codes, last_status_code, emailed_at, recipients,
                       announce_claimed_at, announce_claim_token, account_reports
                FROM auction_overload_pauses
                WHERE offer_id = %s
                ORDER BY pause_id ASC
                """,
                [offer_id],
            ).fetchall()
        )


def _fetch_pause_emails(pool: ConnectionPool[Any], pause_id: int) -> list[str]:
    with pool.connection() as conn, conn.transaction():
        rows = conn.execute(
            """
            SELECT user_id
            FROM auction_overload_pause_emails
            WHERE pause_id = %s
            ORDER BY user_id ASC
            """,
            [pause_id],
        ).fetchall()
        return [str(row[0]) for row in rows]


def _fetch_reports(pool: ConnectionPool[Any], offer_id: str) -> list[tuple[Any, ...]]:
    with pool.connection() as conn, conn.transaction():
        return list(
            conn.execute(
                """
                SELECT report_id, offer_id, grant_id, gateway_id, status_code,
                       counted, detail, resume_event_id, reported_at, provider_account
                FROM auction_overload_reports
                WHERE offer_id = %s
                ORDER BY report_id ASC
                """,
                [offer_id],
            ).fetchall()
        )


# --- PostgreSQL tests -------------------------------------------------------


def test_pg_threshold_pauses_announces_once_and_subsequent_reports_stay_quiet(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[tuple[OverloadPause, Offer]] = []

    def announce(
        pause: OverloadPause, paused_offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        announcements.append((pause, paused_offer))
        progress.record_sent("u-1")
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    for _ in range(2):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
            detail="provider returned 503",
            announce=announce,
        )
        assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)
        current = env.book.get_offer(offer.offer_id)
        assert current is not None and current.status is OfferStatus.LIVE
        assert _fetch_pauses(env.pool, offer.offer_id) == []
        assert announcements == []

    third = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=announce,
    )
    assert third == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    paused = env.book.get_offer(offer.offer_id)
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS
    assert len(announcements) == 1
    pause, announced_offer = announcements[0]
    assert pause.offer_id == offer.offer_id
    assert pause.report_count == 3
    assert pause.window_seconds == 300
    assert pause.status_codes == (503,)
    assert pause.last_status_code == 503
    assert announced_offer == paused

    fourth = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=announce,
    )
    assert fourth == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    assert len(announcements) == 1
    assert len(_fetch_pauses(env.pool, offer.offer_id)) == 1
    assert len(_fetch_reports(env.pool, offer.offer_id)) == 4


def test_pg_reports_older_than_window_do_not_count(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=120)
    announcements: list[OverloadPause] = []

    def announce(
        pause: OverloadPause, _offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        announcements.append(pause)
        progress.record_sent("u-1")
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=502, announce=announce
    ).offer_paused
    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=announce
    ).offer_paused

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_overload_reports
            SET reported_at = now() - interval '180 seconds'
            WHERE offer_id = %s
            """,
            [offer.offer_id],
        )

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=504, announce=announce
    ).offer_paused
    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=529, announce=announce
    ).offer_paused
    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.LIVE
    assert announcements == []

    outcome = watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=500, announce=announce
    )
    assert outcome.offer_paused is True
    assert len(announcements) == 1
    assert announcements[0].report_count == 3
    assert announcements[0].window_seconds == 120
    assert announcements[0].status_codes == (500, 504, 529)
    assert announcements[0].last_status_code == 500


def test_pg_threshold_one_pauses_immediately(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1, window_seconds=60)
    announcements: list[OverloadPause] = []

    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=529,
        announce=_record_announce(announcements),
    )
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    assert len(announcements) == 1
    assert announcements[0].report_count == 1
    assert announcements[0].window_seconds == 60
    assert announcements[0].status_codes == (529,)
    assert announcements[0].last_status_code == 529


def test_pg_threshold_five_waits_for_fifth_report(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=5, window_seconds=300)
    announcements: list[OverloadPause] = []

    for _ in range(4):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=_record_announce(announcements),
        )
        assert outcome.offer_paused is False
        assert announcements == []

    fifth = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=_record_announce(announcements),
    )
    assert fifth.offer_paused is True
    assert len(announcements) == 1
    assert announcements[0].report_count == 5


def test_pg_reports_for_another_offer_do_not_count(env: _OverloadEnv) -> None:
    env.book.add_grade("advanced")
    env.book.place_offer(
        offer_id="off-1",
        grade="advanced",
        owner="acct-seller",
        provider="acme-gpu",
        model="acme/model-a",
        max_concurrency=1,
        limit_price=30_000_000,
    )
    env.book.place_offer(
        offer_id="off-2",
        grade="advanced",
        owner="acct-seller",
        provider="acme-gpu",
        model="acme/model-b",
        max_concurrency=1,
        limit_price=30_000_000,
    )
    env.book.resume_offer("off-1")
    env.book.resume_offer("off-2")
    env.book.place_order(
        order_id="ord-both",
        grade="advanced",
        owner="acct-buyer",
        batch_id="batch-both",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=2_000_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    env.book.record_hold_result("ord-both", refused=False)
    round_result = env.book.run_round("advanced")
    assert len(round_result.grants) == 2
    claimed = env.book.claim_grants("gw-1", limit=2, order_id="ord-both")
    grants_by_offer = {grant.offer_id: grant for grant in claimed}
    assert set(grants_by_offer) == {"off-1", "off-2"}

    watch = _make_watch(env, threshold=3, window_seconds=300)
    for _ in range(2):
        assert not watch.report(
            grant_id=grants_by_offer["off-1"].grant_id, gateway_id="gw-1", status_code=503
        ).offer_paused
        assert not watch.report(
            grant_id=grants_by_offer["off-2"].grant_id, gateway_id="gw-1", status_code=503
        ).offer_paused

    offer_1 = env.book.get_offer("off-1")
    offer_2 = env.book.get_offer("off-2")
    assert offer_1 is not None and offer_1.status is OfferStatus.LIVE
    assert offer_2 is not None and offer_2.status is OfferStatus.LIVE

    third = watch.report(
        grant_id=grants_by_offer["off-1"].grant_id, gateway_id="gw-1", status_code=503
    )
    assert third == OverloadOutcome(offer_id="off-1", offer_paused=True)
    offer_1 = env.book.get_offer("off-1")
    offer_2 = env.book.get_offer("off-2")
    assert offer_1 is not None and offer_1.status is OfferStatus.PAUSED
    assert offer_2 is not None and offer_2.status is OfferStatus.LIVE


def test_pg_resume_resets_count_and_announces_again(
    env: _OverloadEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trusted_router.token_auction import alerts

    causes: list[alerts.PauseCause | None] = []

    def capture(
        _offer: Offer, *, timed_cooldown: bool, cause: alerts.PauseCause | None = None
    ) -> bool:
        causes.append(cause)
        return True

    monkeypatch.setattr(alerts, "_send", capture)
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[OverloadPause] = []

    def announce(
        pause: OverloadPause, _offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        announcements.append(pause)
        progress.record_sent("u-1")
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    for _ in range(3):
        watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=announce
        )
    assert len(announcements) == 1
    assert len(_fetch_pauses(env.pool, offer.offer_id)) == 1

    env.book.resume_offer(offer.offer_id)

    for _ in range(2):
        outcome = watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=502, announce=announce
        )
        assert outcome.offer_paused is False
        assert len(announcements) == 1

    third = watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=502, announce=announce
    )
    assert third.offer_paused is True
    assert len(announcements) == 2
    assert announcements[1].pause_id != announcements[0].pause_id
    assert announcements[1].status_codes == (502,)
    assert len(_fetch_pauses(env.pool, offer.offer_id)) == 2
    # Each alert names only its own period's statuses.
    assert [cause.status_codes if cause else None for cause in causes] == [(503,), (502,)]

    # An error pause with no pause row of its own period inherits no cause.
    env.book.resume_offer(offer.offer_id)
    env.book.pause_offer(offer.offer_id, paused_for=OFFER_PAUSED_FOR_ERRORS)
    assert causes[2:] == [None]


def test_pg_reports_while_paused_are_stored_and_not_counted_after_resume(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[OverloadPause] = []

    def announce(
        pause: OverloadPause, _offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        announcements.append(pause)
        progress.record_sent("u-1")
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    for _ in range(3):
        watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=announce
        )
    assert len(announcements) == 1

    for _ in range(5):
        outcome = watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=502, announce=announce
        )
        assert outcome.offer_paused is True
    assert len(announcements) == 1
    assert len(_fetch_reports(env.pool, offer.offer_id)) == 8

    env.book.resume_offer(offer.offer_id)

    for _ in range(2):
        assert not watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=504, announce=announce
        ).offer_paused
    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.LIVE
    assert len(announcements) == 1

    third = watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=504, announce=announce
    )
    assert third.offer_paused is True
    assert len(announcements) == 2
    assert announcements[1].report_count == 3
    assert announcements[1].status_codes == (504,)


def test_pg_uncounted_status_stored_with_counted_false_and_never_pauses(
    env: _OverloadEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)

    with caplog.at_level(logging.INFO, logger=overload_mod.logger.name):
        for _ in range(10):
            outcome = watch.report(
                grant_id=grant.grant_id,
                gateway_id="gw-1",
                status_code=400,
                detail="sensitive-provider-body",
            )
            assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.LIVE
    assert _fetch_pauses(env.pool, offer.offer_id) == []
    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 10
    assert all(row[4] == 400 and row[5] is False for row in reports)

    info_records = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(info_records) == 10
    for record in info_records:
        msg = record.getMessage()
        assert offer.offer_id in msg
        assert "400" in msg
        assert "sensitive-provider-body" not in msg
        assert "gw-1" not in msg


def test_pg_mix_of_counted_and_uncounted_reports(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[OverloadPause] = []

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503
    ).offer_paused
    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=429
    ).offer_paused

    for uncounted in (400, 422, 413, 400):
        assert not watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=uncounted
        ).offer_paused

    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.LIVE

    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=500,
        announce=_record_announce(announcements),
    )
    assert outcome.offer_paused is True
    assert len(announcements) == 1
    assert announcements[0].report_count == 3
    assert announcements[0].status_codes == (429, 500, 503)
    assert announcements[0].last_status_code == 500


def test_pg_custom_counted_statuses_only_529(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300, counted_statuses=frozenset({529}))

    for _ in range(5):
        assert not watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=503
        ).offer_paused

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 5
    assert all(row[5] is False for row in reports)

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=529
    ).offer_paused
    assert watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=529
    ).offer_paused


@pytest.mark.parametrize("status_code", [401, 402, 403, 404, 408, 429, 500, 504, 529, 599])
def test_pg_default_counted_statuses_pause_offer(env: _OverloadEnv, status_code: int) -> None:
    default_set = frozenset({401, 402, 403, 404, 408, 429}) | frozenset(range(500, 600))
    assert DEFAULT_COUNTED_STATUSES == default_set
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300, counted_statuses=default_set)
    announcements: list[OverloadPause] = []

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=status_code
    ).offer_paused
    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=status_code,
        announce=_record_announce(announcements),
    )
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    assert len(announcements) == 1
    assert announcements[0].status_codes == (status_code,)
    assert announcements[0].last_status_code == status_code


def test_pg_every_report_is_logged_with_its_status_and_whether_it_counted(
    env: _OverloadEnv, caplog: pytest.LogCaptureFixture
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2)

    with caplog.at_level(logging.INFO, logger="trusted_router.token_auction.overload"):
        assert not watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=503
        ).offer_paused
        assert not watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=400,
            detail="the upstream said: words of a request",
        ).offer_paused
        assert watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=502,
            detail="provider_account:out_of_credit",
        ).offer_paused
        # While the offer is paused a report is stored and not counted.
        assert watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=503
        ).offer_paused

    reports = [r for r in caplog.records if r.getMessage().startswith("auction_overload.report ")]
    assert {r.levelno for r in reports} == {logging.INFO}
    lines = [r.getMessage() for r in reports]
    start = (
        f"auction_overload.report offer_id={offer.offer_id} provider={offer.provider} "
        f"grant_id={grant.grant_id} "
    )
    assert lines == [
        start + "status_code=503 counted=True provider_account=False offer_status=live "
        "threshold_reached=False",
        start + "status_code=400 counted=False provider_account=False offer_status=live "
        "threshold_reached=False",
        start + "status_code=502 counted=True provider_account=True offer_status=live "
        "threshold_reached=True",
        start + "status_code=503 counted=False provider_account=False offer_status=paused "
        "threshold_reached=False",
    ]
    # The gateway's free-text detail is stored, never logged, nor is the gateway.
    assert not any("words of a request" in r.getMessage() for r in caplog.records)
    assert not any("gw-1" in r.getMessage() for r in caplog.records)


def test_pg_the_report_is_logged_even_when_pausing_then_fails(
    env: _OverloadEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1)

    def broken_pause(*_a: Any, **_k: Any) -> Offer:
        raise RuntimeError("book unavailable")

    monkeypatch.setattr(env.book, "pause_offer", broken_pause)
    with (
        caplog.at_level(logging.INFO, logger="trusted_router.token_auction.overload"),
        pytest.raises(RuntimeError, match="book unavailable"),
    ):
        watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=502)

    assert [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("auction_overload.report ")
    ] == [
        f"auction_overload.report offer_id={offer.offer_id} provider={offer.provider} "
        f"grant_id={grant.grant_id} status_code=502 counted=True provider_account=False "
        "offer_status=live threshold_reached=True"
    ]


class _RaisingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        raise RuntimeError("log sink down")


def test_pg_a_failing_log_handler_never_stops_the_pause(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1)
    target = logging.getLogger("trusted_router.token_auction.overload")
    handler = _RaisingHandler(level=logging.INFO)
    level = target.level
    target.addHandler(handler)
    target.setLevel(logging.INFO)
    try:
        outcome = watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=502)
    finally:
        target.removeHandler(handler)
        target.setLevel(level)

    assert outcome.offer_paused
    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.PAUSED


def test_pg_a_failing_warning_about_the_cause_never_stops_the_pause(
    env: _OverloadEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trusted_router.token_auction import cooldown

    monkeypatch.setattr(
        cooldown,
        "PAUSE_CAUSE_SQL",
        "SELECT no_such_column FROM auction_overload_pauses WHERE offer_id = %s",
    )
    monkeypatch.setattr(
        cooldown.log, "handlers", [*cooldown.log.handlers, _RaisingHandler(level=logging.WARNING)]
    )
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1)

    assert watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=502).offer_paused
    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.PAUSED
    assert len(_fetch_pauses(env.pool, offer.offer_id)) == 1


@pytest.mark.parametrize("broken", ["unparsable row", "status out of range", "failing read"])
def test_pg_an_unreadable_cause_never_stops_the_pause(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken: str,
) -> None:
    from trusted_router.token_auction import alerts, cooldown

    messages: list[str] = []

    def capture(
        offer: Offer, *, timed_cooldown: bool, cause: alerts.PauseCause | None = None
    ) -> bool:
        messages.append(
            alerts.offer_stopped_message(offer, timed_cooldown=timed_cooldown, cause=cause)
        )
        return True

    monkeypatch.setattr(alerts, "_send", capture)
    if broken in ("unparsable row", "status out of range"):
        # No check constrains status_codes, so a row the reader cannot use is possible.
        codes = ("5o2",) if broken == "unparsable row" else (-1, 999)
        monkeypatch.setattr(
            OverloadWatch,
            "_count_window_reports",
            lambda self, conn, offer_id, resume_event_id: (1, codes, 502, 0),
        )
    else:
        # An error inside the database: only the savepoint is rolled back.
        monkeypatch.setattr(
            cooldown,
            "PAUSE_CAUSE_SQL",
            "SELECT no_such_column FROM auction_overload_pauses WHERE offer_id = %s",
        )
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1)

    with caplog.at_level(logging.WARNING, logger=cooldown.log.name):
        assert watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=502).offer_paused

    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.PAUSED
    assert len(_fetch_pauses(env.pool, offer.offer_id)) == 1
    # The alert still goes out, without the cause it could not read.
    assert messages == [
        f"Pool offer turned off: {offer.provider} {offer.model} ({offer.grade}) "
        "is paused by Pool after an upstream error"
    ]
    assert [
        r.getMessage().split(" error_type=")[0]
        for r in caplog.records
        if r.name == cooldown.log.name
    ] == [f"auction_cooldown.pause_cause_unreadable offer_id={offer.offer_id}"]


def test_pg_pause_records_sorted_distinct_status_codes_and_last_status(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[OverloadPause] = []

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=404
    ).offer_paused
    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503
    ).offer_paused
    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=401,
        announce=_record_announce(announcements),
    )
    assert outcome.offer_paused is True
    assert len(announcements) == 1
    assert announcements[0].last_status_code == 401
    assert announcements[0].status_codes == (401, 404, 503)

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][5] == "401, 404, 503"
    assert pause_rows[0][6] == 401


def test_pg_grant_ownership_errors_and_settled_grant_accepted(env: _OverloadEnv) -> None:
    env.book.add_grade("advanced")
    env.book.place_offer(
        offer_id="off-1",
        grade="advanced",
        owner="acct-seller",
        provider="acme-gpu",
        model="acme/model-70b",
        max_concurrency=10,
        limit_price=30_000_000,
    )
    env.book.resume_offer("off-1")
    for idx in range(3):
        order_id = f"ord-{idx}"
        env.book.place_order(
            order_id=order_id,
            grade="advanced",
            owner="acct-buyer",
            batch_id=f"batch-{order_id}",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
        )
        env.book.record_hold_result(order_id, refused=False)

    round_result = env.book.run_round("advanced")
    assert len(round_result.grants) == 3

    other_claimed = env.book.claim_grants("gw-other", limit=1)
    mine_claimed = env.book.claim_grants("gw-1", limit=1)
    assert len(other_claimed) == 1
    assert len(mine_claimed) == 1
    other_grant = other_claimed[0]
    my_grant = mine_claimed[0]
    claimed_ids = {other_grant.grant_id, my_grant.grant_id}
    offered_grant = next(g for g in round_result.grants if g.grant_id not in claimed_ids)

    watch = _make_watch(env, threshold=1, window_seconds=300)

    for bad_grant_id in ("grant-missing", offered_grant.grant_id, other_grant.grant_id):
        with pytest.raises(NotFoundError) as exc_info:
            watch.report(grant_id=bad_grant_id, gateway_id="gw-1", status_code=503)
        assert str(exc_info.value) == f"grant {bad_grant_id!r} does not exist"

    assert _fetch_reports(env.pool, "off-1") == []

    settled = env.book.settle_grant(
        my_grant.grant_id,
        "gw-1",
        delivered_quantity=0,
        input_tokens=0,
        output_tokens=0,
        fee_bps=550,
    )
    assert settled.status is GrantStatus.SETTLED

    outcome = watch.report(grant_id=my_grant.grant_id, gateway_id="gw-1", status_code=503)
    assert outcome == OverloadOutcome(offer_id="off-1", offer_paused=True)
    assert len(_fetch_reports(env.pool, "off-1")) == 1


def test_pg_manually_paused_offer_stores_reports_without_pausing_for_errors(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    env.book.pause_offer(offer.offer_id)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[OverloadPause] = []

    for _ in range(5):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=_record_announce(announcements),
        )
        assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    current = env.book.get_offer(offer.offer_id)
    assert current is not None
    assert current.status is OfferStatus.PAUSED
    assert current.paused_for == ""
    assert announcements == []
    assert _fetch_pauses(env.pool, offer.offer_id) == []
    assert len(_fetch_reports(env.pool, offer.offer_id)) == 5

    # After resuming, those 5 reports do not count toward the new live period.
    env.book.resume_offer(offer.offer_id)
    for _ in range(2):
        assert not watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=_record_announce(announcements),
        ).offer_paused
    assert announcements == []
    assert watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=_record_announce(announcements),
    ).offer_paused
    assert len(announcements) == 1
    assert announcements[0].report_count == 3


def test_pg_withdrawn_between_count_and_pause_returns_false_without_announcing(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[OverloadPause] = []

    pause_attempts = 0

    def refuse_pause(
        self: AuctionBook, offer_id: str, *, paused_for: str = "", only_if: Any = None
    ) -> Offer:
        nonlocal pause_attempts
        pause_attempts += 1
        _ = only_if
        raise RuleError(f"withdrawn offer {offer_id!r} cannot be paused")

    monkeypatch.setattr(AuctionBook, "pause_offer", refuse_pause)

    for _ in range(3):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=_record_announce(announcements),
        )
        assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    assert pause_attempts == 1
    assert announcements == []


def test_pg_concurrent_threshold_reports_announce_once(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)

    for _ in range(2):
        assert not watch.report(
            grant_id=grant.grant_id, gateway_id="gw-1", status_code=503
        ).offer_paused

    barrier = threading.Barrier(2)
    lock = threading.Lock()
    announcements: list[OverloadPause] = []
    outcomes: list[OverloadOutcome] = []
    errors: list[BaseException] = []

    def announce(
        pause: OverloadPause, _offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        with lock:
            announcements.append(pause)
        progress.record_sent("u-1")
        progress.record_sent("u-2")
        return AnnounceOutcome(recipients=2, sent=2, outstanding=0)

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            outcome = watch.report(
                grant_id=grant.grant_id,
                gateway_id="gw-1",
                status_code=503,
                announce=announce,
            )
            with lock:
                outcomes.append(outcome)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive()

    assert errors == []
    assert len(outcomes) == 2
    assert all(outcome.offer_paused for outcome in outcomes)
    assert all(outcome.offer_id == offer.offer_id for outcome in outcomes)
    assert len(announcements) == 1

    paused = env.book.get_offer(offer.offer_id)
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is not None
    assert pause_rows[0][8] == 2


def test_pg_announce_exception_keeps_pause_and_records_zero_recipients(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300)

    def failing_announce(
        _pause: OverloadPause, _offer: Offer, _progress: AnnounceProgress
    ) -> AnnounceOutcome:
        raise RuntimeError("mail transport down")

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=failing_announce
    ).offer_paused
    outcome = watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=failing_announce
    )
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    paused = env.book.get_offer(offer.offer_id)
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is None
    assert pause_rows[0][8] is None
    assert pause_rows[0][9] is None

    # Because announce raised, the claim was released; a later attempt returning 0
    # (nobody to write to) records emailed_at and recipients=0 and is not retried.
    zero_calls: list[OverloadPause] = []
    later = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=_record_announce(zero_calls, recipients=0),
    )
    assert later.offer_paused is True
    assert len(zero_calls) == 1

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is not None
    assert pause_rows[0][8] == 0

    after_zero: list[OverloadPause] = []
    final = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=_record_announce(after_zero),
    )
    assert final.offer_paused is True
    assert after_zero == []


def test_pg_stored_recipients_equals_delivery_row_count(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300)

    def send_two(
        _pause: OverloadPause, _offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        progress.record_sent("u-1")
        progress.record_sent("u-2")
        return AnnounceOutcome(recipients=999, sent=888, outstanding=0)

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=send_two
    ).offer_paused
    outcome = watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=send_two
    )
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    delivery_rows = _fetch_pause_emails(env.pool, int(pause_rows[0][0]))
    assert delivery_rows == ["u-1", "u-2"]
    assert pause_rows[0][7] is not None
    assert pause_rows[0][8] == len(delivery_rows)
    assert pause_rows[0][9] is None
    assert pause_rows[0][10] is None


def test_pg_announce_none_leaves_claim_open_for_later_report(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300)

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None
    ).offer_paused
    second = watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None
    )
    assert second == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    paused = env.book.get_offer(offer.offer_id)
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is None
    assert pause_rows[0][8] is None

    announcements: list[tuple[OverloadPause, Offer]] = []

    def announce(
        pause: OverloadPause, paused_offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        announcements.append((pause, paused_offer))
        for idx in range(3):
            progress.record_sent(f"u-{idx + 1}")
        return AnnounceOutcome(recipients=3, sent=3, outstanding=0)

    third = watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=announce
    )
    assert third == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    assert len(announcements) == 1
    assert announcements[0][0].offer_id == offer.offer_id
    assert announcements[0][1] == paused

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is not None
    assert pause_rows[0][8] == 3

    fourth = watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=announce
    )
    assert fourth.offer_paused is True
    assert len(announcements) == 1


def test_pg_failed_announce_releases_claim_and_announce_unsent_retries_once(
    env: _OverloadEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)

    def failing_announce(
        _pause: OverloadPause, _offer: Offer, _progress: AnnounceProgress
    ) -> AnnounceOutcome:
        raise RuntimeError("mail transport down")

    with caplog.at_level(logging.ERROR, logger=overload_mod.logger.name):
        for idx in range(3):
            outcome = watch.report(
                grant_id=grant.grant_id,
                gateway_id="gw-1",
                status_code=503,
                announce=failing_announce,
            )
            assert outcome.offer_paused is (idx == 2)

    paused = env.book.get_offer(offer.offer_id)
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is None  # emailed_at
    assert pause_rows[0][8] is None  # recipients
    assert pause_rows[0][9] is None  # announce_claimed_at

    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert "auction_overload.announce_failed" in error_records[0].getMessage()
    assert "error_type=RuntimeError" in error_records[0].getMessage()
    assert error_records[0].exc_info is None

    sent_pauses: list[tuple[OverloadPause, Offer]] = []

    def working_announce(
        pause: OverloadPause, paused_offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        sent_pauses.append((pause, paused_offer))
        progress.record_sent("u-1")
        progress.record_sent("u-2")
        return AnnounceOutcome(recipients=2, sent=2, outstanding=0)

    assert watch.announce_unsent(working_announce) == 1
    assert len(sent_pauses) == 1
    assert sent_pauses[0][0].offer_id == offer.offer_id
    assert sent_pauses[0][1] == paused

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is not None  # emailed_at
    assert pause_rows[0][8] == 2  # recipients

    assert watch.announce_unsent(working_announce) == 0
    assert len(sent_pauses) == 1


def test_pg_stale_announce_claim_blocks_until_expiry_then_retries_once(
    env: _OverloadEnv,
) -> None:
    assert ANNOUNCE_CLAIM_SECONDS == 300
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300)

    watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None)
    assert watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None
    ).offer_paused

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_overload_pauses
            SET announce_claimed_at = now(), announce_claim_token = 'other-claim'
            WHERE offer_id = %s
            """,
            [offer.offer_id],
        )

    announcements: list[OverloadPause] = []
    assert watch.announce_unsent(_record_announce(announcements, recipients=1)) == 0
    assert announcements == []

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_overload_pauses
            SET announce_claimed_at = now() - interval '301 seconds'
            WHERE offer_id = %s
            """,
            [offer.offer_id],
        )

    assert watch.announce_unsent(_record_announce(announcements, recipients=1)) == 1
    assert len(announcements) == 1
    assert watch.announce_unsent(_record_announce(announcements, recipients=1)) == 0
    assert len(announcements) == 1


def test_pg_pause_older_than_one_day_is_not_retried(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300)

    watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None)
    assert watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None
    ).offer_paused

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_overload_pauses
            SET created_at = now() - interval '2 days'
            WHERE offer_id = %s
            """,
            [offer.offer_id],
        )

    announcements: list[OverloadPause] = []
    assert watch.announce_unsent(_record_announce(announcements)) == 0
    assert announcements == []
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is None


def test_pg_resumed_offer_pause_is_not_announced(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300)

    watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None)
    assert watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None
    ).offer_paused

    env.book.resume_offer(offer.offer_id)

    announcements: list[OverloadPause] = []
    assert watch.announce_unsent(_record_announce(announcements)) == 0
    assert announcements == []


def test_pg_concurrent_announce_unsent_sends_one_email(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300)

    watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None)
    assert watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None
    ).offer_paused

    barrier = threading.Barrier(2)
    lock = threading.Lock()
    announcements: list[OverloadPause] = []
    counts: list[int] = []
    errors: list[BaseException] = []

    def slow_announce(
        pause: OverloadPause, _offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        time.sleep(0.15)
        with lock:
            announcements.append(pause)
        progress.record_sent("u-1")
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            sent_count = watch.announce_unsent(slow_announce)
            with lock:
                counts.append(sent_count)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive()

    assert errors == []
    assert sum(counts) == 1
    assert len(announcements) == 1
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is not None
    assert pause_rows[0][8] == 1


def test_pg_report_strips_nul_and_replaces_lone_surrogate_in_detail(env: _OverloadEnv) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)

    nul = chr(0)
    surrogate = chr(0xD800)
    dirty_detail = "before" + nul + "mid" + surrogate + "after"

    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        detail=dirty_detail,
    )
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 1
    stored_detail = reports[0][6]
    assert nul not in stored_detail
    assert surrogate not in stored_detail
    # Encoding with "replace" writes a question mark where the surrogate was.
    assert stored_detail == "beforemid?after"


def _latest_resume_event_id(pool: ConnectionPool[Any], offer_id: str) -> int:
    with pool.connection() as conn, conn.transaction():
        row = conn.execute(
            """
            SELECT COALESCE(max(event_id), 0)
            FROM auction_events
            WHERE kind = 'offer_resumed' AND offer_id = %s
            """,
            [offer_id],
        ).fetchone()
        assert row is not None
        return int(row[0])


def test_pg_stale_pause_after_resume_interleaving_leaves_offer_live_with_one_pause_row(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    first_resume_id = _latest_resume_event_id(env.pool, offer.offer_id)
    second_watch = _make_watch(env, threshold=3, window_seconds=300)
    interleaved = False

    class _InterleavingBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def pause_offer(
            self,
            offer_id: str,
            *,
            paused_for: str = "",
            only_if: Any = None,
        ) -> Offer:
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                # Let a second watch reach the threshold and pause in the first live period.
                other_outcome = second_watch.report(
                    grant_id=grant.grant_id,
                    gateway_id="gw-1",
                    status_code=503,
                )
                assert other_outcome.offer_paused is True
                paused_mid = self._inner.get_offer(offer_id)
                assert paused_mid is not None and paused_mid.status is OfferStatus.PAUSED
                # Provider turns the offer back on before our stale pause_offer runs.
                self._inner.resume_offer(offer_id)
            return self._inner.pause_offer(
                offer_id,
                paused_for=paused_for,
                only_if=only_if,
            )

    wrapped_book: Any = _InterleavingBook(env.book)
    first_watch = OverloadWatch(
        book=wrapped_book,
        pool=env.pool,
        threshold=3,
        window_seconds=300,
        counted_statuses=DEFAULT_COUNTED_STATUSES,
    )
    announcements: list[OverloadPause] = []

    for _ in range(2):
        assert not first_watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=_record_announce(announcements),
        ).offer_paused

    stale_outcome = first_watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=_record_announce(announcements),
    )

    assert interleaved is True
    assert stale_outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)
    assert announcements == []

    final_offer = env.book.get_offer(offer.offer_id)
    assert final_offer is not None
    assert final_offer.status is OfferStatus.LIVE
    assert final_offer.paused_for == ""

    second_resume_id = _latest_resume_event_id(env.pool, offer.offer_id)
    assert second_resume_id > first_resume_id

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][2] == first_resume_id


def test_pg_pause_offer_failure_leaves_no_pause_row_and_next_report_pauses(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    should_fail = True

    class _FailOnceBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def pause_offer(
            self,
            offer_id: str,
            *,
            paused_for: str = "",
            only_if: Any = None,
        ) -> Offer:
            nonlocal should_fail
            if should_fail:
                should_fail = False
                raise RuntimeError("simulated pause failure before db write")
            return self._inner.pause_offer(
                offer_id,
                paused_for=paused_for,
                only_if=only_if,
            )

    wrapped_book: Any = _FailOnceBook(env.book)
    watch = OverloadWatch(
        book=wrapped_book,
        pool=env.pool,
        threshold=2,
        window_seconds=300,
        counted_statuses=DEFAULT_COUNTED_STATUSES,
    )
    announcements: list[OverloadPause] = []

    assert not watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=_record_announce(announcements),
    ).offer_paused

    with pytest.raises(RuntimeError, match="simulated pause failure before db write"):
        watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=_record_announce(announcements),
        )

    still_live = env.book.get_offer(offer.offer_id)
    assert still_live is not None and still_live.status is OfferStatus.LIVE
    assert _fetch_pauses(env.pool, offer.offer_id) == []
    assert announcements == []

    recovered = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=502,
        announce=_record_announce(announcements),
    )
    assert recovered == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    paused = env.book.get_offer(offer.offer_id)
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][3] == 3
    assert len(announcements) == 1


def test_pg_report_while_paused_stored_with_counted_false_and_not_counted_after_resume(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)

    env.book.pause_offer(offer.offer_id)
    for _ in range(3):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
        )
        assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    paused_reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(paused_reports) == 3
    assert all(row[5] is False for row in paused_reports)
    assert _fetch_pauses(env.pool, offer.offer_id) == []

    env.book.resume_offer(offer.offer_id)
    for _ in range(2):
        assert not watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
        ).offer_paused
    still_live = env.book.get_offer(offer.offer_id)
    assert still_live is not None and still_live.status is OfferStatus.LIVE

    third = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
    )
    assert third == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][3] == 3

    # A report arriving after the offer was paused for errors is also stored with counted=False.
    after_pause = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
    )
    assert after_pause == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    all_reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(all_reports) == 7
    assert [row[5] for row in all_reports] == [False, False, False, True, True, True, False]


def test_pg_advisory_lock_isolated_across_schemas(
    env: _OverloadEnv,
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    shared_offer_id = "off-shared-lock"
    _, _ = _make_live_offer_and_claimed_grant(
        env.book, offer_id=shared_offer_id, order_id="ord-s1"
    )

    other_schema = f"auction_overload_other_{uuid.uuid4().hex}"
    admin_conn.execute(f'CREATE SCHEMA "{other_schema}"')
    other_pool: ConnectionPool[Any] = ConnectionPool(
        conninfo=pg_dsn,
        kwargs={"options": f"-c search_path={other_schema}"},
        min_size=1,
        max_size=4,
        open=True,
    )
    try:
        other_book = AuctionBook(other_pool)
        other_book.apply_schema()
        _, other_grant = _make_live_offer_and_claimed_grant(
            other_book, offer_id=shared_offer_id, order_id="ord-s2"
        )
        other_watch = OverloadWatch(
            book=other_book,
            pool=other_pool,
            threshold=3,
            window_seconds=300,
            counted_statuses=DEFAULT_COUNTED_STATUSES,
        )

        lock_sql = (
            "SELECT pg_advisory_xact_lock("
            "hashtextextended('auction_overload:' || 'auction_offers'::regclass::oid::text || ':' || %s, 0)"
            ")"
        )
        try_lock_sql = (
            "SELECT pg_try_advisory_xact_lock("
            "hashtextextended('auction_overload:' || 'auction_offers'::regclass::oid::text || ':' || %s, 0)"
            ")"
        )

        with (
            psycopg.connect(pg_dsn, options=f"-c search_path={env.schema}") as blocker,
            blocker.transaction(),
        ):
            blocker.execute(lock_sql, [shared_offer_id])

            # Confirm the lock is actually held inside schema 1.
            with env.pool.connection() as check_conn, check_conn.transaction():
                row = check_conn.execute(try_lock_sql, [shared_offer_id]).fetchone()
                assert row == (False,)

            # Reporting for the identical offer_id in schema 2 finishes without blocking.
            outcomes: list[OverloadOutcome] = []
            errors: list[BaseException] = []

            def run_other_report() -> None:
                try:
                    outcomes.append(
                        other_watch.report(
                            grant_id=other_grant.grant_id,
                            gateway_id="gw-1",
                            status_code=503,
                        )
                    )
                except BaseException as exc:
                    errors.append(exc)

            worker = threading.Thread(target=run_other_report)
            worker.start()
            worker.join(timeout=5)
            assert not worker.is_alive(), "report in other schema blocked on first schema's lock"
            assert errors == []
            assert outcomes == [OverloadOutcome(offer_id=shared_offer_id, offer_paused=False)]
            assert len(_fetch_reports(other_pool, shared_offer_id)) == 1
    finally:
        other_pool.close()
        admin_conn.execute(f'DROP SCHEMA "{other_schema}" CASCADE')


def test_pg_report_does_not_deadlock_with_grant_then_offer_locks(
    env: _OverloadEnv,
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)

    started = threading.Event()
    outcomes: list[OverloadOutcome] = []
    errors: list[BaseException] = []

    def report_worker() -> None:
        started.set()
        try:
            outcomes.append(
                watch.report(
                    grant_id=grant.grant_id,
                    gateway_id="gw-1",
                    status_code=503,
                )
            )
        except BaseException as exc:
            errors.append(exc)

    with (
        psycopg.connect(pg_dsn, options=f"-c search_path={env.schema}") as session,
        session.transaction(),
    ):
        session.execute("SET LOCAL deadlock_timeout = '100ms'")
        grant_locked = session.execute(
            "SELECT 1 FROM auction_grants WHERE grant_id = %s FOR UPDATE",
            [grant.grant_id],
        ).fetchone()
        assert grant_locked == (1,)

        worker = threading.Thread(target=report_worker)
        worker.start()
        assert started.wait(timeout=5)

        # Wait until the report transaction is blocked on the grant row lock.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            waiting = admin_conn.execute(
                """
                SELECT COUNT(*)
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND state = 'active'
                  AND wait_event_type = 'Lock'
                  AND pid <> %s
                  AND (
                      position('auction_grants' in query) > 0
                      OR position('auction_overload_reports' in query) > 0
                  )
                """,
                [session.info.backend_pid],
            ).fetchone()
            if waiting is not None and int(waiting[0]) >= 1:
                break
            time.sleep(0.02)
        time.sleep(0.05)

        # Ask for the offer row FOR UPDATE while the report is waiting on the grant.
        offer_locked = session.execute(
            "SELECT 1 FROM auction_offers WHERE offer_id = %s FOR UPDATE",
            [offer.offer_id],
        ).fetchone()
        assert offer_locked == (1,)

        # Hold both locks past deadlock_timeout; neither side may deadlock.
        time.sleep(0.25)
        assert worker.is_alive()

    worker.join(timeout=10)
    assert not worker.is_alive()
    assert errors == []
    assert outcomes == [OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)]
    assert len(_fetch_reports(env.pool, offer.offer_id)) == 1


def test_pg_partial_delivery_retries_only_outstanding_recipient_and_finishes(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book, provider="acme-gpu")
    watch = _make_watch(env, threshold=2, window_seconds=300)

    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    u_a = store.ensure_user(
        "u-part-a", "a@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    u_b = store.ensure_user(
        "u-part-b", "b@acme.example", email_verified=True, trial_credit_microdollars=0
    )
    first_user, second_user = sorted([u_a, u_b], key=lambda user: user.id)
    first_user.email = "one@acme.example"
    second_user.email = "two@acme.example"
    store.grant_provider_access(first_user.id, "acme-gpu", role="admin")
    store.grant_provider_access(second_user.id, "acme-gpu", role="viewer")

    fake_email = _FakeEmailService(fail_for={"two@acme.example"})
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)

    def real_announce(
        pause: OverloadPause, paused_offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        return email_overload_pause(settings, pause, paused_offer, progress, store=store)

    assert not watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=real_announce
    ).offer_paused
    paused_outcome = watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=real_announce
    )
    assert paused_outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    # First attempt delivered to first_user only; pause stays unfinished and claim is released.
    assert [msg.to for msg in fake_email.sent] == ["one@acme.example", "two@acme.example"]
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    pause_id = int(pause_rows[0][0])
    assert pause_rows[0][7] is None  # emailed_at
    assert pause_rows[0][8] is None  # recipients
    assert pause_rows[0][9] is None  # announce_claimed_at
    assert pause_rows[0][10] is None  # announce_claim_token
    assert _fetch_pause_emails(env.pool, pause_id) == [first_user.id]

    # Mail service recovers: sweep sends ONLY to second_user and finishes with recipients=2.
    fake_email.sent.clear()
    fake_email._fail_for.clear()
    assert watch.announce_unsent(real_announce) == 1
    assert [msg.to for msg in fake_email.sent] == ["two@acme.example"]

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is not None  # emailed_at
    assert pause_rows[0][8] == 2  # recipients
    assert pause_rows[0][9] is None  # announce_claimed_at
    assert pause_rows[0][10] is None  # announce_claim_token
    assert _fetch_pause_emails(env.pool, pause_id) == [first_user.id, second_user.id]

    # Third sweep sends nothing.
    fake_email.sent.clear()
    assert watch.announce_unsent(real_announce) == 0
    assert fake_email.sent == []


def test_pg_replaced_claim_neither_finishes_nor_releases_and_logs_warning(
    env: _OverloadEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300)

    watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None)
    assert watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None
    ).offer_paused

    # Case 1: claim replaced while announce is running and finishes (outstanding == 0).
    def slow_finish(
        pause: OverloadPause, _offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        with env.pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE auction_overload_pauses
                SET announce_claim_token = 'another-owner',
                    announce_claimed_at = now()
                WHERE pause_id = %s
                """,
                [pause.pause_id],
            )
        progress.record_sent("u-1")
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    with caplog.at_level(logging.WARNING, logger=overload_mod.logger.name):
        assert watch.announce_unsent(slow_finish) == 0

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    pause_id = int(pause_rows[0][0])
    assert pause_rows[0][7] is None  # emailed_at not set
    assert pause_rows[0][8] is None  # recipients not set
    assert pause_rows[0][9] is not None  # replacement's claim kept
    assert pause_rows[0][10] == "another-owner"

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "auction_overload.announce_claim_lost" in warnings[0].getMessage()
    assert offer.offer_id in warnings[0].getMessage()
    assert f"pause_id={pause_id}" in warnings[0].getMessage()

    # Case 2: claim replaced while announce is running and tries to release (outstanding > 0).
    caplog.clear()
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_overload_pauses
            SET announce_claimed_at = now() - interval '301 seconds'
            WHERE pause_id = %s
            """,
            [pause_id],
        )

    def slow_release(
        pause: OverloadPause, _offer: Offer, _progress: AnnounceProgress
    ) -> AnnounceOutcome:
        with env.pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE auction_overload_pauses
                SET announce_claim_token = 'a-third-owner',
                    announce_claimed_at = now()
                WHERE pause_id = %s
                """,
                [pause.pause_id],
            )
        return AnnounceOutcome(recipients=1, sent=0, outstanding=1)

    with caplog.at_level(logging.WARNING, logger=overload_mod.logger.name):
        assert watch.announce_unsent(slow_release) == 0

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is None
    assert pause_rows[0][9] is not None  # replacement's claim was NOT wiped
    assert pause_rows[0][10] == "a-third-owner"

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "auction_overload.announce_claim_lost" in warnings[0].getMessage()
    assert offer.offer_id in warnings[0].getMessage()
    assert f"pause_id={pause_id}" in warnings[0].getMessage()


def test_pg_pause_older_than_one_day_is_not_claimed_by_report_or_sweep(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=2, window_seconds=300)

    watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None)
    assert watch.report(
        grant_id=grant.grant_id, gateway_id="gw-1", status_code=503, announce=None
    ).offer_paused

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_overload_pauses
            SET created_at = now() - interval '25 hours'
            WHERE offer_id = %s
            """,
            [offer.offer_id],
        )

    announcements: list[OverloadPause] = []
    report_outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=_record_announce(announcements),
    )
    assert report_outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    assert announcements == []

    assert watch.announce_unsent(_record_announce(announcements)) == 0
    assert announcements == []

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][7] is None
    assert pause_rows[0][9] is None
    assert pause_rows[0][10] is None


def test_pg_window_uses_wall_clock_when_pause_waits_for_offer_lock(
    env: _OverloadEnv,
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1, window_seconds=1)

    started = threading.Event()
    outcomes: list[OverloadOutcome] = []
    errors: list[BaseException] = []

    def report_worker() -> None:
        started.set()
        try:
            outcomes.append(
                watch.report(
                    grant_id=grant.grant_id,
                    gateway_id="gw-1",
                    status_code=503,
                )
            )
        except BaseException as exc:
            errors.append(exc)

    with (
        psycopg.connect(pg_dsn, options=f"-c search_path={env.schema}") as session,
        session.transaction(),
    ):
        locked = session.execute(
            "SELECT 1 FROM auction_offers WHERE offer_id = %s FOR NO KEY UPDATE",
            [offer.offer_id],
        ).fetchone()
        assert locked == (1,)

        worker = threading.Thread(target=report_worker)
        worker.start()
        assert started.wait(timeout=5)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            waiting = admin_conn.execute(
                """
                SELECT COUNT(*)
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND state = 'active'
                  AND wait_event_type = 'Lock'
                  AND %s = ANY(pg_blocking_pids(pid))
                  AND position('auction_offers' in query) > 0
                """,
                [session.info.backend_pid],
            ).fetchone()
            if waiting is not None and int(waiting[0]) >= 1:
                break
            time.sleep(0.02)
        else:
            pytest.fail("pause_offer did not wait on the auction_offers lock")

        time.sleep(2.0)

    worker.join(timeout=10)
    assert not worker.is_alive()
    assert errors == []
    assert outcomes == [OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)]

    still_live = env.book.get_offer(offer.offer_id)
    assert still_live is not None and still_live.status is OfferStatus.LIVE
    assert _fetch_pauses(env.pool, offer.offer_id) == []

    # Without a lock wait, the same report pauses immediately.
    positive = watch.report(grant_id=grant.grant_id, gateway_id="gw-1", status_code=503)
    assert positive == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    paused = env.book.get_offer(offer.offer_id)
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][3] == 1


def test_pg_report_resume_during_announce_returns_offer_paused_false(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1, window_seconds=300)
    called = 0

    def resume_in_callback(
        _pause: OverloadPause, paused_offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        nonlocal called
        called += 1
        env.book.resume_offer(paused_offer.offer_id)
        progress.record_sent("u-1")
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=resume_in_callback,
    )
    assert called == 1
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)
    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.LIVE


def test_pg_failing_pauses_do_not_starve_newer_pauses_in_sweep(
    env: _OverloadEnv,
) -> None:
    env.book.add_grade("advanced")
    offer_ids = [f"off-starve-{idx:02d}" for idx in range(21)]
    for idx, offer_id in enumerate(offer_ids):
        env.book.place_offer(
            offer_id=offer_id,
            grade="advanced",
            owner="acct-seller",
            provider="acme-gpu",
            model=f"acme/starve-model-{idx:02d}",
            max_concurrency=1,
            limit_price=30_000_000,
        )
        env.book.resume_offer(offer_id)

    env.book.place_order(
        order_id="ord-starve",
        grade="advanced",
        owner="acct-buyer",
        batch_id="batch-starve",
        limit_price=50_000_000,
        quantity=21,
        hold_microdollars=21_000_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    env.book.record_hold_result("ord-starve", refused=False)
    round_result = env.book.run_round("advanced")
    assert len(round_result.grants) == 21
    claimed = env.book.claim_grants("gw-1", limit=21, order_id="ord-starve")
    assert len(claimed) == 21
    grant_by_offer = {grant.offer_id: grant for grant in claimed}

    watch = _make_watch(env, threshold=1, window_seconds=300)
    for offer_id in offer_ids:
        outcome = watch.report(
            grant_id=grant_by_offer[offer_id].grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=None,
        )
        assert outcome == OverloadOutcome(offer_id=offer_id, offer_paused=True)

    oldest_twenty = set(offer_ids[:20])
    twenty_first = offer_ids[20]
    tried: list[str] = []

    def selective_announce(
        _pause: OverloadPause, paused_offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        tried.append(paused_offer.offer_id)
        if paused_offer.offer_id in oldest_twenty:
            return AnnounceOutcome(recipients=1, sent=0, outstanding=1)
        progress.record_sent("u-1")
        return AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    # First sweep tries the 20 oldest; all 20 stay unsent and release their claims.
    assert watch.announce_unsent(selective_announce, limit=20) == 0
    assert tried == offer_ids[:20]

    with env.pool.connection() as conn, conn.transaction():
        after_first = {
            str(row[0]): (bool(row[1]), bool(row[2]))
            for row in conn.execute(
                """
                SELECT offer_id, announce_claimed_at IS NULL, announce_attempted_at IS NOT NULL
                FROM auction_overload_pauses
                """
            ).fetchall()
        }
    for offer_id in offer_ids[:20]:
        assert after_first[offer_id] == (True, True)
    assert after_first[twenty_first] == (True, False)

    # Second sweep tries the 21st first and finishes it.
    tried.clear()
    assert watch.announce_unsent(selective_announce, limit=20) == 1
    assert tried[0] == twenty_first
    assert len(tried) == 20

    twenty_first_rows = _fetch_pauses(env.pool, twenty_first)
    assert len(twenty_first_rows) == 1
    assert twenty_first_rows[0][7] is not None  # emailed_at
    assert twenty_first_rows[0][8] == 1  # recipients
    assert twenty_first_rows[0][9] is None  # announce_claimed_at
    assert twenty_first_rows[0][10] is None  # announce_claim_token
    for offer_id in offer_ids[:20]:
        rows = _fetch_pauses(env.pool, offer_id)
        assert len(rows) == 1
        assert rows[0][7] is None  # still unsent


def test_pg_announce_unsent_zero_budget_finishes_and_claims_nothing(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1, window_seconds=300)

    assert watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ) == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    announcements: list[OverloadPause] = []
    assert watch.announce_unsent(_record_announce(announcements), budget_seconds=0) == 0
    assert announcements == []

    with env.pool.connection() as conn, conn.transaction():
        row = conn.execute(
            """
            SELECT emailed_at, announce_claimed_at, announce_claim_token,
                   announce_attempted_at, recipients
            FROM auction_overload_pauses
            WHERE offer_id = %s
            """,
            [offer.offer_id],
        ).fetchone()
    assert row == (None, None, None, None, None)

    assert watch.announce_unsent(_record_announce(announcements), budget_seconds=10.0) == 1
    assert len(announcements) == 1


def _make_paused_unsent_offers(
    env: _OverloadEnv,
    watch: OverloadWatch,
    *,
    count: int,
    prefix: str,
) -> list[str]:
    if env.book.get_grade("advanced") is None:
        env.book.add_grade("advanced")
    offer_ids = [f"{prefix}-{idx:02d}" for idx in range(count)]
    for idx, offer_id in enumerate(offer_ids):
        env.book.place_offer(
            offer_id=offer_id,
            grade="advanced",
            owner="acct-seller",
            provider="acme-gpu",
            model=f"acme/{prefix}-model-{idx:02d}",
            max_concurrency=1,
            limit_price=30_000_000,
        )
        env.book.resume_offer(offer_id)

    order_id = f"ord-{prefix}"
    env.book.place_order(
        order_id=order_id,
        grade="advanced",
        owner="acct-buyer",
        batch_id=f"batch-{prefix}",
        limit_price=50_000_000,
        quantity=count,
        hold_microdollars=count * 1_000_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    env.book.record_hold_result(order_id, refused=False)
    round_result = env.book.run_round("advanced")
    assert len(round_result.grants) == count
    claimed = env.book.claim_grants("gw-1", limit=count, order_id=order_id)
    assert len(claimed) == count
    grant_by_offer = {grant.offer_id: grant for grant in claimed}

    for offer_id in offer_ids:
        outcome = watch.report(
            grant_id=grant_by_offer[offer_id].grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=None,
        )
        assert outcome == OverloadOutcome(offer_id=offer_id, offer_paused=True)
    return offer_ids


@pytest.mark.parametrize(
    ("provider_action", "expected_status", "expected_paused_for"),
    [
        ("pause", OfferStatus.PAUSED, ""),
        ("withdraw", OfferStatus.WITHDRAWN, ""),
    ],
    ids=["pause", "withdraw"],
)
def test_pg_provider_pause_or_withdraw_between_report_and_pause_leaves_no_pause_row(
    env: _OverloadEnv,
    provider_action: str,
    expected_status: OfferStatus,
    expected_paused_for: str,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    pause_calls = 0

    class _ProviderActionBeforePauseBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def pause_offer(
            self,
            offer_id: str,
            *,
            paused_for: str = "",
            only_if: Any = None,
        ) -> Offer:
            nonlocal pause_calls
            pause_calls += 1
            assert only_if is not None
            if pause_calls == 1:
                if provider_action == "pause":
                    self._inner.pause_offer(offer_id)
                elif provider_action == "withdraw":
                    self._inner.withdraw_offer(offer_id)
                else:
                    raise AssertionError(f"unexpected provider_action: {provider_action!r}")
            return self._inner.pause_offer(
                offer_id,
                paused_for=paused_for,
                only_if=only_if,
            )

    wrapped_book: Any = _ProviderActionBeforePauseBook(env.book)
    watch = OverloadWatch(
        book=wrapped_book,
        pool=env.pool,
        threshold=3,
        window_seconds=300,
        counted_statuses=DEFAULT_COUNTED_STATUSES,
    )
    announcements: list[OverloadPause] = []

    for _ in range(2):
        early = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=_record_announce(announcements),
        )
        assert early == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    assert pause_calls == 0
    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=_record_announce(announcements),
    )

    assert pause_calls == 1
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)
    assert _fetch_pauses(env.pool, offer.offer_id) == []
    assert announcements == []

    current = env.book.get_offer(offer.offer_id)
    assert current is not None
    assert current.status is expected_status
    assert current.paused_for == expected_paused_for


def test_pg_old_unsent_pauses_do_not_consume_sweep_limit(env: _OverloadEnv) -> None:
    watch = _make_watch(env, threshold=1, window_seconds=300)
    offer_ids = _make_paused_unsent_offers(env, watch, count=4, prefix="off-old-slot")
    old_offer_ids = offer_ids[:3]
    fresh_offer_id = offer_ids[3]

    old_pause_ids = [int(_fetch_pauses(env.pool, offer_id)[0][0]) for offer_id in old_offer_ids]
    fresh_pause_id = int(_fetch_pauses(env.pool, fresh_offer_id)[0][0])
    assert fresh_pause_id > max(old_pause_ids)

    with env.pool.connection() as conn, conn.transaction():
        for offer_id in old_offer_ids:
            cur = conn.execute(
                """
                UPDATE auction_overload_pauses
                SET created_at = now() - interval '2 days'
                WHERE offer_id = %s
                """,
                [offer_id],
            )
            assert cur.rowcount == 1

    announcements: list[OverloadPause] = []
    assert watch.announce_unsent(_record_announce(announcements), limit=3) == 1
    assert [pause.offer_id for pause in announcements] == [fresh_offer_id]
    assert announcements[0].pause_id == fresh_pause_id

    fresh_rows = _fetch_pauses(env.pool, fresh_offer_id)
    assert len(fresh_rows) == 1
    assert fresh_rows[0][7] is not None  # emailed_at
    assert fresh_rows[0][8] == 1  # recipients
    assert fresh_rows[0][9] is None  # announce_claimed_at
    assert fresh_rows[0][10] is None  # announce_claim_token
    assert _fetch_pause_emails(env.pool, fresh_pause_id) == ["user-1"]

    for offer_id in old_offer_ids:
        old_rows = _fetch_pauses(env.pool, offer_id)
        assert len(old_rows) == 1
        assert old_rows[0][7] is None  # emailed_at
        assert old_rows[0][8] is None  # recipients
        assert old_rows[0][9] is None  # announce_claimed_at
        assert old_rows[0][10] is None  # announce_claim_token


def test_pg_live_claimed_pauses_do_not_consume_sweep_limit(env: _OverloadEnv) -> None:
    watch = _make_watch(env, threshold=1, window_seconds=300)
    offer_ids = _make_paused_unsent_offers(env, watch, count=4, prefix="off-claimed-slot")
    claimed_offer_ids = offer_ids[:3]
    unclaimed_offer_id = offer_ids[3]

    claimed_pause_ids = [
        int(_fetch_pauses(env.pool, offer_id)[0][0]) for offer_id in claimed_offer_ids
    ]
    unclaimed_pause_id = int(_fetch_pauses(env.pool, unclaimed_offer_id)[0][0])
    assert unclaimed_pause_id > max(claimed_pause_ids)

    with env.pool.connection() as conn, conn.transaction():
        for idx, offer_id in enumerate(claimed_offer_ids):
            cur = conn.execute(
                """
                UPDATE auction_overload_pauses
                SET announce_claimed_at = now(),
                    announce_claim_token = %s
                WHERE offer_id = %s
                """,
                [f"other-process-claim-{idx}", offer_id],
            )
            assert cur.rowcount == 1

        attempted_rows = conn.execute(
            """
            SELECT offer_id, announce_attempted_at
            FROM auction_overload_pauses
            WHERE offer_id = ANY(%s)
            """,
            [offer_ids],
        ).fetchall()
    assert len(attempted_rows) == 4
    assert all(row[1] is None for row in attempted_rows)

    announcements: list[OverloadPause] = []
    assert watch.announce_unsent(_record_announce(announcements), limit=3) == 1
    assert [pause.offer_id for pause in announcements] == [unclaimed_offer_id]
    assert announcements[0].pause_id == unclaimed_pause_id

    unclaimed_rows = _fetch_pauses(env.pool, unclaimed_offer_id)
    assert len(unclaimed_rows) == 1
    assert unclaimed_rows[0][7] is not None  # emailed_at
    assert unclaimed_rows[0][8] == 1  # recipients
    assert unclaimed_rows[0][9] is None  # announce_claimed_at
    assert unclaimed_rows[0][10] is None  # announce_claim_token
    assert _fetch_pause_emails(env.pool, unclaimed_pause_id) == ["user-1"]

    for idx, offer_id in enumerate(claimed_offer_ids):
        claimed_rows = _fetch_pauses(env.pool, offer_id)
        assert len(claimed_rows) == 1
        assert claimed_rows[0][7] is None  # emailed_at
        assert claimed_rows[0][8] is None  # recipients
        assert claimed_rows[0][9] is not None  # announce_claimed_at
        assert claimed_rows[0][10] == f"other-process-claim-{idx}"  # announce_claim_token

    with env.pool.connection() as conn, conn.transaction():
        claimed_attempted = conn.execute(
            """
            SELECT announce_attempted_at
            FROM auction_overload_pauses
            WHERE offer_id = ANY(%s)
            """,
            [claimed_offer_ids],
        ).fetchall()
    assert len(claimed_attempted) == 3
    assert all(row[0] is None for row in claimed_attempted)


def test_pg_provider_account_prefix_400_pauses_offer_and_records_account_reports(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[OverloadPause] = []

    for _ in range(2):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=400,
            detail="provider_account: no credit",
            announce=_record_announce(announcements),
        )
        assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    third = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=400,
        detail="provider_account: no credit",
        announce=_record_announce(announcements),
    )
    assert third == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    paused = env.book.get_offer(offer.offer_id)
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS

    assert len(announcements) == 1
    assert announcements[0].report_count == 3
    assert announcements[0].account_reports == 3
    assert announcements[0].status_codes == (400,)
    assert announcements[0].last_status_code == 400

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][3] == 3  # report_count
    assert pause_rows[0][5] == "400"  # status_codes
    assert pause_rows[0][6] == 400  # last_status_code
    assert pause_rows[0][11] == 3  # account_reports

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 3
    assert all(row[4] == 400 and row[5] is True and row[9] is True for row in reports)


def test_pg_provider_account_prefix_422_pauses_offer_and_records_account_reports(
    env: _OverloadEnv,
) -> None:
    assert 422 not in DEFAULT_COUNTED_STATUSES
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[OverloadPause] = []

    for _ in range(2):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=422,
            detail="provider_account: key refused",
            announce=_record_announce(announcements),
        )
        assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    third = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=422,
        detail="provider_account: key refused",
        announce=_record_announce(announcements),
    )
    assert third == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    paused = env.book.get_offer(offer.offer_id)
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS

    assert len(announcements) == 1
    assert announcements[0].report_count == 3
    assert announcements[0].account_reports == 3
    assert announcements[0].status_codes == (422,)
    assert announcements[0].last_status_code == 422

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][3] == 3  # report_count
    assert pause_rows[0][5] == "422"  # status_codes
    assert pause_rows[0][6] == 422  # last_status_code
    assert pause_rows[0][11] == 3  # account_reports

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 3
    assert all(row[4] == 422 and row[5] is True and row[9] is True for row in reports)


def test_pg_unprefixed_400_detail_stored_uncounted_and_does_not_pause(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)

    for _ in range(3):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=400,
            detail="no credit",
        )
        assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.LIVE
    assert _fetch_pauses(env.pool, offer.offer_id) == []

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 3
    assert all(row[4] == 400 and row[5] is False and row[9] is False for row in reports)


@pytest.mark.parametrize(
    "detail",
    [
        " provider_account: x",
        "Provider_account: x",
        "PROVIDER_ACCOUNT: x",
        "provider_account x",
        "xprovider_account: x",
        "",
    ],
    ids=[
        "leading-space",
        "capitalized",
        "uppercase",
        "missing-colon",
        "non-prefix",
        "empty",
    ],
)
def test_pg_provider_account_prefix_requires_exact_match_at_start(
    env: _OverloadEnv,
    detail: str,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1, window_seconds=300)

    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=400,
        detail=detail,
    )
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.LIVE
    assert _fetch_pauses(env.pool, offer.offer_id) == []

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 1
    assert reports[0][4] == 400
    assert reports[0][5] is False
    assert reports[0][9] is False


def test_pg_503_with_provider_account_prefix_counts_with_provider_account_true(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)

    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        detail="provider_account: upstream key rejected",
    )
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 1
    assert reports[0][4] == 503
    assert reports[0][5] is True
    assert reports[0][9] is True


def test_pg_two_503_and_one_prefixed_400_pause_with_account_reports_one(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=3, window_seconds=300)
    announcements: list[OverloadPause] = []

    for _ in range(2):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=503,
            detail="upstream error",
            announce=_record_announce(announcements),
        )
        assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    third = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=400,
        detail="provider_account: no credit",
        announce=_record_announce(announcements),
    )
    assert third == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    assert len(announcements) == 1
    assert announcements[0].report_count == 3
    assert announcements[0].account_reports == 1
    assert announcements[0].status_codes == (400, 503)
    assert announcements[0].last_status_code == 400

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    assert pause_rows[0][3] == 3  # report_count
    assert pause_rows[0][5] == "400, 503"  # status_codes
    assert pause_rows[0][6] == 400  # last_status_code
    assert pause_rows[0][11] == 1  # account_reports


def test_pg_prefixed_report_for_non_live_offer_stored_uncounted_with_provider_account_true(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    env.book.pause_offer(offer.offer_id)
    watch = _make_watch(env, threshold=1, window_seconds=300)

    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=400,
        detail="provider_account: no credit",
    )
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    current = env.book.get_offer(offer.offer_id)
    assert current is not None
    assert current.status is OfferStatus.PAUSED
    assert current.paused_for == ""
    assert _fetch_pauses(env.pool, offer.offer_id) == []

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 1
    assert reports[0][4] == 400
    assert reports[0][5] is False
    assert reports[0][9] is True


def test_pg_long_prefixed_detail_beyond_stored_length_still_counts(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1, window_seconds=300)
    announcements: list[OverloadPause] = []
    long_detail = PROVIDER_ACCOUNT_PREFIX + " " + ("x" * 250)
    assert len(long_detail) > overload_mod._MAX_DETAIL_CHARS

    outcome = watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=400,
        detail=long_detail,
        announce=_record_announce(announcements),
    )
    assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 1
    assert reports[0][4] == 400
    assert reports[0][5] is True
    assert len(reports[0][6]) == overload_mod._MAX_DETAIL_CHARS
    assert reports[0][9] is True

    assert len(announcements) == 1
    assert announcements[0].report_count == 1
    assert announcements[0].account_reports == 1
    assert announcements[0].status_codes == (400,)


def test_pg_nul_before_or_in_prefix_does_not_count_after_cleaning(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book)
    watch = _make_watch(env, threshold=1, window_seconds=300)

    for dirty in ("\x00provider_account: x", "provider\x00_account: x"):
        outcome = watch.report(
            grant_id=grant.grant_id,
            gateway_id="gw-1",
            status_code=400,
            detail=dirty,
        )
        assert outcome == OverloadOutcome(offer_id=offer.offer_id, offer_paused=False)

    current = env.book.get_offer(offer.offer_id)
    assert current is not None and current.status is OfferStatus.LIVE
    assert _fetch_pauses(env.pool, offer.offer_id) == []

    reports = _fetch_reports(env.pool, offer.offer_id)
    assert len(reports) == 2
    assert all(row[5] is False and row[9] is False for row in reports)


def test_pg_announce_unsent_budget_stops_mid_pause_and_next_sweep_finishes(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book, provider="acme-gpu")
    clock = [1000.0]
    watch = OverloadWatch(
        book=env.book,
        pool=env.pool,
        threshold=1,
        window_seconds=300,
        counted_statuses=DEFAULT_COUNTED_STATUSES,
        clock=lambda: clock[0],
    )
    assert watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ) == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    expected_addresses: set[str] = set()
    expected_user_ids: list[str] = []
    for idx in range(1, 5):
        addr = f"budget{idx}@acme.example"
        user = store.ensure_user(
            f"u-budget-{idx}", addr, email_verified=True, trial_credit_microdollars=0
        )
        store.grant_provider_access(user.id, "acme-gpu", role="admin")
        expected_addresses.add(addr)
        expected_user_ids.append(user.id)

    class _ClockAdvancingEmailService(_FakeEmailService):
        def send(self, message: EmailMessage) -> bool:
            ok = super().send(message)
            clock[0] += 10.0
            return ok

    fake_email = _ClockAdvancingEmailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)
    announce = announce_for(settings, store=store)

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    pause_id = int(pause_rows[0][0])

    # First sweep with budget 20s sends exactly 2 recipients (10s each), leaves pause unsent.
    assert watch.announce_unsent(announce, budget_seconds=20) == 0
    assert len(fake_email.sent) == 2
    assert len(_fetch_pause_emails(env.pool, pause_id)) == 2
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert pause_rows[0][7] is None  # emailed_at
    assert pause_rows[0][8] is None  # recipients
    assert pause_rows[0][9] is None  # announce_claimed_at
    assert pause_rows[0][10] is None  # announce_claim_token

    # Second sweep with fresh 20s budget sends the remaining 2 and marks the pause emailed.
    assert watch.announce_unsent(announce, budget_seconds=20) == 1
    assert len(fake_email.sent) == 4
    assert {msg.to for msg in fake_email.sent} == expected_addresses
    assert _fetch_pause_emails(env.pool, pause_id) == sorted(expected_user_ids)
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert pause_rows[0][7] is not None  # emailed_at
    assert pause_rows[0][8] == 4  # recipients
    assert pause_rows[0][9] is None  # announce_claimed_at
    assert pause_rows[0][10] is None  # announce_claim_token


def test_pg_resume_during_delivery_stops_remaining_recipients_and_later_sweep_skips(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book, provider="acme-gpu")
    watch = _make_watch(env, threshold=1, window_seconds=300)
    assert watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ) == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    for idx in range(1, 4):
        user = store.ensure_user(
            f"u-resume-{idx}",
            f"resume{idx}@acme.example",
            email_verified=True,
            trial_credit_microdollars=0,
        )
        store.grant_provider_access(user.id, "acme-gpu", role="admin")

    resumed_once = False

    class _ResumingEmailService(_FakeEmailService):
        def send(self, message: EmailMessage) -> bool:
            nonlocal resumed_once
            ok = super().send(message)
            if not resumed_once:
                resumed_once = True
                env.book.resume_offer(offer.offer_id)
            return ok

    fake_email = _ResumingEmailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)
    announce = announce_for(settings, store=store)

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    pause_id = int(pause_rows[0][0])

    with caplog.at_level(logging.INFO, logger=overload_mod.logger.name):
        assert watch.announce_unsent(announce) == 0

    assert resumed_once is True
    assert len(fake_email.sent) == 1
    assert len(_fetch_pause_emails(env.pool, pause_id)) == 1
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert pause_rows[0][7] is None  # emailed_at
    assert pause_rows[0][8] is None  # recipients
    assert pause_rows[0][9] is None  # announce_claimed_at
    assert pause_rows[0][10] is None  # announce_claim_token

    stopped_records = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and r.getMessage()
        == f"auction_overload.announce_stopped offer_id={offer.offer_id} pause_id={pause_id} reason=no_longer_owed"
    ]
    assert len(stopped_records) == 1
    formatter = logging.Formatter()
    for record in caplog.records:
        assert "@acme.example" not in formatter.format(record).lower()

    # A following sweep skips the resumed offer and sends nothing more.
    assert watch.announce_unsent(announce) == 0
    assert len(fake_email.sent) == 1


def test_pg_announce_progress_still_owed_tracks_resume_and_emailed(
    env: _OverloadEnv,
) -> None:
    watch = _make_watch(env, threshold=1, window_seconds=300)
    offer_ids = _make_paused_unsent_offers(env, watch, count=2, prefix="off-owed")
    pause_id_1 = int(_fetch_pauses(env.pool, offer_ids[0])[0][0])
    pause_id_2 = int(_fetch_pauses(env.pool, offer_ids[1])[0][0])

    progress_1 = AnnounceProgress(pool=env.pool, pause_id=pause_id_1, already_sent=frozenset())
    progress_2 = AnnounceProgress(pool=env.pool, pause_id=pause_id_2, already_sent=frozenset())

    assert progress_1.still_owed() is True
    assert progress_2.still_owed() is True

    env.book.resume_offer(offer_ids[0])
    assert progress_1.still_owed() is False
    assert progress_2.still_owed() is True

    announcements: list[OverloadPause] = []
    assert watch.announce_offer(offer_ids[1], _record_announce(announcements)) is True
    assert progress_2.still_owed() is False


def test_pg_announce_progress_still_owed_false_after_withdraw_and_suspend(
    env: _OverloadEnv,
) -> None:
    watch = _make_watch(env, threshold=1, window_seconds=300)
    offer_ids = _make_paused_unsent_offers(env, watch, count=2, prefix="off-owed-end")
    pause_row_withdraw = _fetch_pauses(env.pool, offer_ids[0])[0]
    pause_row_suspend = _fetch_pauses(env.pool, offer_ids[1])[0]
    pause_id_withdraw = int(pause_row_withdraw[0])
    resume_event_withdraw = int(pause_row_withdraw[2])
    pause_id_suspend = int(pause_row_suspend[0])
    resume_event_suspend = int(pause_row_suspend[2])

    def _max_resume_event_id(offer_id: str) -> int:
        with env.pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                SELECT COALESCE(max(event_id), 0)
                FROM auction_events
                WHERE kind = 'offer_resumed' AND offer_id = %s
                """,
                [offer_id],
            ).fetchone()
            assert row is not None
            return int(row[0])

    progress_withdraw = AnnounceProgress(
        pool=env.pool, pause_id=pause_id_withdraw, already_sent=frozenset()
    )
    progress_suspend = AnnounceProgress(
        pool=env.pool, pause_id=pause_id_suspend, already_sent=frozenset()
    )

    assert progress_withdraw.still_owed() is True
    assert progress_suspend.still_owed() is True

    withdrawn = env.book.withdraw_offer(offer_ids[0])
    assert withdrawn.status is OfferStatus.WITHDRAWN
    assert withdrawn.paused_for == ""
    assert _max_resume_event_id(offer_ids[0]) == resume_event_withdraw
    assert progress_withdraw.still_owed() is False
    assert progress_suspend.still_owed() is True

    suspended = env.book.suspend_offer(offer_ids[1])
    assert suspended.status is OfferStatus.SUSPENDED
    assert suspended.paused_for == ""
    assert _max_resume_event_id(offer_ids[1]) == resume_event_suspend
    assert progress_suspend.still_owed() is False


def test_pg_withdraw_during_delivery_stops_remaining_recipients_and_leaves_unemailed(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(env.book, provider="acme-gpu")
    watch = _make_watch(env, threshold=1, window_seconds=300)
    assert watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ) == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    for idx in range(1, 4):
        user = store.ensure_user(
            f"u-withdraw-{idx}",
            f"withdraw{idx}@acme.example",
            email_verified=True,
            trial_credit_microdollars=0,
        )
        store.grant_provider_access(user.id, "acme-gpu", role="admin")

    withdrew_once = False

    class _WithdrawingEmailService(_FakeEmailService):
        def send(self, message: EmailMessage) -> bool:
            nonlocal withdrew_once
            ok = super().send(message)
            if not withdrew_once:
                withdrew_once = True
                env.book.withdraw_offer(offer.offer_id)
            return ok

    fake_email = _WithdrawingEmailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)
    announce = announce_for(settings, store=store)

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 1
    pause_id = int(pause_rows[0][0])
    resume_event_id = int(pause_rows[0][2])

    assert watch.announce_unsent(announce) == 0

    assert withdrew_once is True
    assert len(fake_email.sent) == 1
    assert len(_fetch_pause_emails(env.pool, pause_id)) == 1
    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert pause_rows[0][7] is None  # emailed_at
    assert pause_rows[0][8] is None  # recipients
    assert pause_rows[0][9] is None  # announce_claimed_at
    assert pause_rows[0][10] is None  # announce_claim_token

    current = env.book.get_offer(offer.offer_id)
    assert current is not None
    assert current.status is OfferStatus.WITHDRAWN
    assert current.paused_for == ""
    with env.pool.connection() as conn, conn.transaction():
        row = conn.execute(
            """
            SELECT COALESCE(max(event_id), 0)
            FROM auction_events
            WHERE kind = 'offer_resumed' AND offer_id = %s
            """,
            [offer.offer_id],
        ).fetchone()
        assert row is not None and int(row[0]) == resume_event_id

    # A following sweep skips the withdrawn offer and sends nothing more.
    assert watch.announce_unsent(announce) == 0
    assert len(fake_email.sent) == 1


def test_pg_pending_announcements_counts_only_owed_pauses(env: _OverloadEnv) -> None:
    env.book.add_grade("advanced")
    offer_ids = [f"off-pend-{idx}" for idx in range(5)]
    for idx, offer_id in enumerate(offer_ids):
        env.book.place_offer(
            offer_id=offer_id,
            grade="advanced",
            owner="acct-seller",
            provider="acme-gpu",
            model=f"acme/pend-model-{idx}",
            max_concurrency=1,
            limit_price=30_000_000,
        )
        env.book.resume_offer(offer_id)

    env.book.place_order(
        order_id="ord-pend",
        grade="advanced",
        owner="acct-buyer",
        batch_id="batch-pend",
        limit_price=50_000_000,
        quantity=5,
        hold_microdollars=5_000_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    env.book.record_hold_result("ord-pend", refused=False)
    round_result = env.book.run_round("advanced")
    assert len(round_result.grants) == 5
    claimed = env.book.claim_grants("gw-1", limit=5, order_id="ord-pend")
    grant_by_offer = {grant.offer_id: grant for grant in claimed}

    watch = _make_watch(env, threshold=1, window_seconds=300)
    assert watch.pending_announcements() == 0

    # 1. One unsent pause on an offer paused for errors.
    assert watch.report(
        grant_id=grant_by_offer[offer_ids[0]].grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ).offer_paused
    assert watch.pending_announcements() == 1

    # 2. Still 1 while another sender holds its claim.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_overload_pauses
            SET announce_claimed_at = now(), announce_claim_token = 'other-sender'
            WHERE offer_id = %s
            """,
            [offer_ids[0]],
        )
    assert watch.pending_announcements() == 1

    # 3. 0 after it is marked emailed.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_overload_pauses
            SET announce_claimed_at = NULL, announce_claim_token = NULL
            WHERE offer_id = %s
            """,
            [offer_ids[0]],
        )
    assert watch.announce_offer(offer_ids[0], _record_announce([])) is True
    assert watch.pending_announcements() == 0

    # 4. 0 after the offer is resumed.
    assert watch.report(
        grant_id=grant_by_offer[offer_ids[1]].grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ).offer_paused
    assert watch.pending_announcements() == 1
    env.book.resume_offer(offer_ids[1])
    assert watch.pending_announcements() == 0

    # 5. 0 when the pause is older than a day.
    assert watch.report(
        grant_id=grant_by_offer[offer_ids[2]].grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ).offer_paused
    assert watch.pending_announcements() == 1
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_overload_pauses
            SET created_at = now() - interval '25 hours'
            WHERE offer_id = %s
            """,
            [offer_ids[2]],
        )
    assert watch.pending_announcements() == 0

    # 6. 2 with two owed offers.
    for offer_id in offer_ids[3:]:
        assert watch.report(
            grant_id=grant_by_offer[offer_id].grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=None,
        ).offer_paused
    assert watch.pending_announcements() == 2


def test_pg_announce_unsent_logs_budget_ended_when_deadline_stops_sweep(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [1000.0]
    watch = OverloadWatch(
        book=env.book,
        pool=env.pool,
        threshold=1,
        window_seconds=300,
        counted_statuses=DEFAULT_COUNTED_STATUSES,
        clock=lambda: clock[0],
    )
    offer_ids = _make_paused_unsent_offers(env, watch, count=3, prefix="off-d-budget")

    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    email_addr = "d5-budget@acme.example"
    user = store.ensure_user(
        "u-d5-budget", email_addr, email_verified=True, trial_credit_microdollars=0
    )
    store.grant_provider_access(user.id, "acme-gpu", role="admin")

    class _ClockAdvancingEmailService(_FakeEmailService):
        def send(self, message: EmailMessage) -> bool:
            ok = super().send(message)
            clock[0] += 10.0
            return ok

    fake_email = _ClockAdvancingEmailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)
    announce = announce_for(settings, store=store)

    with caplog.at_level(logging.DEBUG):
        announced = watch.announce_unsent(announce, budget_seconds=5.0)

    assert announced == 1
    assert len(fake_email.sent) == 1
    not_attempted = [
        r for r in caplog.records if "auction_overload.announce_not_attempted" in r.getMessage()
    ]
    assert len(not_attempted) == 1
    assert not_attempted[0].levelno == logging.ERROR
    assert (
        not_attempted[0].getMessage()
        == "auction_overload.announce_not_attempted pauses=2 reason=budget_ended"
    )
    _assert_no_pii_in_logs(caplog, emails=(email_addr,), user_ids=(user.id,))

    assert _fetch_pauses(env.pool, offer_ids[0])[0][7] is not None
    for unattempted_offer_id in offer_ids[1:]:
        row = _fetch_pauses(env.pool, unattempted_offer_id)[0]
        assert row[7] is None  # emailed_at
        assert row[9] is None  # announce_claimed_at


def test_pg_announce_unsent_logs_over_limit_when_more_due_than_limit(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    watch = _make_watch(env, threshold=1, window_seconds=300)
    offer_ids = _make_paused_unsent_offers(env, watch, count=3, prefix="off-d-limit")

    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    email_addr = "d6-limit@acme.example"
    user = store.ensure_user(
        "u-d6-limit", email_addr, email_verified=True, trial_credit_microdollars=0
    )
    store.grant_provider_access(user.id, "acme-gpu", role="admin")

    fake_email = _FakeEmailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)
    base_announce = announce_for(settings, store=store)
    attempted_offers: list[str] = []

    def tracking_announce(
        pause: OverloadPause, paused_offer: Offer, progress: AnnounceProgress
    ) -> AnnounceOutcome:
        attempted_offers.append(paused_offer.offer_id)
        return base_announce(pause, paused_offer, progress)

    with caplog.at_level(logging.DEBUG):
        announced = watch.announce_unsent(tracking_announce, limit=1)

    assert announced == 1
    assert attempted_offers == [offer_ids[0]]
    assert len(fake_email.sent) == 1

    with env.pool.connection() as conn, conn.transaction():
        rows = conn.execute(
            """
            SELECT offer_id, emailed_at IS NOT NULL, announce_attempted_at IS NOT NULL
            FROM auction_overload_pauses
            WHERE offer_id = ANY(%s)
            ORDER BY pause_id ASC
            """,
            [offer_ids],
        ).fetchall()
    assert rows == [
        (offer_ids[0], True, True),
        (offer_ids[1], False, False),
        (offer_ids[2], False, False),
    ]

    not_attempted = [
        r for r in caplog.records if "auction_overload.announce_not_attempted" in r.getMessage()
    ]
    assert len(not_attempted) == 1
    assert not_attempted[0].levelno == logging.ERROR
    assert (
        not_attempted[0].getMessage()
        == "auction_overload.announce_not_attempted pauses=2 reason=over_limit"
    )
    _assert_no_pii_in_logs(caplog, emails=(email_addr,), user_ids=(user.id,))


def test_pg_announce_unsent_zero_budget_logs_when_due_and_silent_when_empty(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    watch = _make_watch(env, threshold=1, window_seconds=300)

    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    email_addr = "d7-zero@acme.example"
    user = store.ensure_user(
        "u-d7-zero", email_addr, email_verified=True, trial_credit_microdollars=0
    )
    store.grant_provider_access(user.id, "acme-gpu", role="admin")

    fake_email = _FakeEmailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)
    announce = announce_for(settings, store=store)

    # 1. No pause due and budget_seconds=0 -> returns 0 and logs nothing.
    with caplog.at_level(logging.DEBUG):
        assert watch.announce_unsent(announce, budget_seconds=0) == 0

    assert fake_email.sent == []
    assert not any(
        "auction_overload.announce_not_attempted" in r.getMessage() for r in caplog.records
    )
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    _assert_no_pii_in_logs(caplog, emails=(email_addr,), user_ids=(user.id,))

    # 2. Two pauses due and budget_seconds=0 -> returns 0, claims/attempts nothing, logs ERROR.
    caplog.clear()
    offer_ids = _make_paused_unsent_offers(env, watch, count=2, prefix="off-d-zero")

    with caplog.at_level(logging.DEBUG):
        assert watch.announce_unsent(announce, budget_seconds=0) == 0

    assert fake_email.sent == []
    with env.pool.connection() as conn, conn.transaction():
        rows = conn.execute(
            """
            SELECT emailed_at, announce_claimed_at, announce_claim_token,
                   announce_attempted_at, recipients
            FROM auction_overload_pauses
            WHERE offer_id = ANY(%s)
            ORDER BY pause_id ASC
            """,
            [offer_ids],
        ).fetchall()
    assert rows == [
        (None, None, None, None, None),
        (None, None, None, None, None),
    ]

    not_attempted = [
        r for r in caplog.records if "auction_overload.announce_not_attempted" in r.getMessage()
    ]
    assert len(not_attempted) == 1
    assert not_attempted[0].levelno == logging.ERROR
    assert (
        not_attempted[0].getMessage()
        == "auction_overload.announce_not_attempted pauses=2 reason=budget_ended"
    )
    _assert_no_pii_in_logs(caplog, emails=(email_addr,), user_ids=(user.id,))


def test_pg_announce_unsent_logs_no_not_attempted_when_all_due_attempted(
    env: _OverloadEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env.book.add_grade("advanced")
    env.book.place_offer(
        offer_id="off-d-all-ok",
        grade="advanced",
        owner="acct-seller",
        provider="acme-gpu",
        model="acme/d8-model-ok",
        max_concurrency=1,
        limit_price=30_000_000,
    )
    env.book.place_offer(
        offer_id="off-d-all-fail",
        grade="advanced",
        owner="acct-seller",
        provider="beta-gpu",
        model="beta/d8-model-fail",
        max_concurrency=1,
        limit_price=30_000_000,
    )
    env.book.resume_offer("off-d-all-ok")
    env.book.resume_offer("off-d-all-fail")
    env.book.place_order(
        order_id="ord-d-all",
        grade="advanced",
        owner="acct-buyer",
        batch_id="batch-d-all",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=2_000_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    env.book.record_hold_result("ord-d-all", refused=False)
    round_result = env.book.run_round("advanced")
    assert len(round_result.grants) == 2
    claimed = env.book.claim_grants("gw-1", limit=2, order_id="ord-d-all")
    assert len(claimed) == 2
    grant_by_offer = {grant.offer_id: grant for grant in claimed}
    assert set(grant_by_offer) == {"off-d-all-ok", "off-d-all-fail"}

    watch = _make_watch(env, threshold=1, window_seconds=300)
    for offer_id in ("off-d-all-ok", "off-d-all-fail"):
        assert watch.report(
            grant_id=grant_by_offer[offer_id].grant_id,
            gateway_id="gw-1",
            status_code=503,
            announce=None,
        ) == OverloadOutcome(offer_id=offer_id, offer_paused=True)

    store = InMemoryStore()
    settings = Settings(_env_file=None, environment="test", trusted_domain="pool.example.com")
    email_ok = "d8-ok@acme.example"
    email_fail = "d8-fail@beta.example"
    u_ok = store.ensure_user(
        "u-d8-ok", email_ok, email_verified=True, trial_credit_microdollars=0
    )
    u_fail = store.ensure_user(
        "u-d8-fail", email_fail, email_verified=True, trial_credit_microdollars=0
    )
    store.grant_provider_access(u_ok.id, "acme-gpu", role="admin")
    store.grant_provider_access(u_fail.id, "beta-gpu", role="admin")

    fake_email = _FakeEmailService(return_false_for={email_fail})
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _settings: fake_email)
    announce = announce_for(settings, store=store)

    # Both due pauses are attempted; one fails delivery, still no announce_not_attempted.
    with caplog.at_level(logging.DEBUG):
        assert watch.announce_unsent(announce, limit=20) == 1

    assert {msg.to for msg in fake_email.sent} == {email_ok, email_fail}
    assert not any(
        "auction_overload.announce_not_attempted" in r.getMessage() for r in caplog.records
    )
    not_sent = [
        r for r in caplog.records if "auction_overload.announce_not_sent" in r.getMessage()
    ]
    assert len(not_sent) == 1
    assert not_sent[0].levelno == logging.ERROR
    _assert_no_pii_in_logs(caplog, emails=(email_ok, email_fail), user_ids=(u_ok.id, u_fail.id))

    # Retry delivers the remaining pause cleanly: still no announce_not_attempted and no ERROR.
    caplog.clear()
    fake_email.sent.clear()
    fake_email._return_false_for.clear()
    with caplog.at_level(logging.DEBUG):
        assert watch.announce_unsent(announce, limit=20) == 1

    assert [msg.to for msg in fake_email.sent] == [email_fail]
    assert not any(
        "auction_overload.announce_not_attempted" in r.getMessage() for r in caplog.records
    )
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    _assert_no_pii_in_logs(caplog, emails=(email_ok, email_fail), user_ids=(u_ok.id, u_fail.id))


def test_pg_still_owed_false_for_superseded_pause_after_resume_and_repause(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(
        env.book, offer_id="off-repause-owed", order_id="ord-repause-owed"
    )
    watch = _make_watch(env, threshold=1, window_seconds=300)

    assert watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ) == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    env.book.resume_offer(offer.offer_id)

    assert watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ) == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 2
    first_pause_id = int(pause_rows[0][0])
    second_pause_id = int(pause_rows[1][0])
    assert int(pause_rows[0][2]) < int(pause_rows[1][2])
    assert pause_rows[0][7] is None
    assert pause_rows[1][7] is None

    first_progress = AnnounceProgress(
        pool=env.pool, pause_id=first_pause_id, already_sent=frozenset()
    )
    second_progress = AnnounceProgress(
        pool=env.pool, pause_id=second_pause_id, already_sent=frozenset()
    )
    assert first_progress.still_owed() is False
    assert second_progress.still_owed() is True


def test_pg_pending_announcements_excludes_superseded_pause_after_resume_and_repause(
    env: _OverloadEnv,
) -> None:
    offer, grant = _make_live_offer_and_claimed_grant(
        env.book, offer_id="off-repause-pending", order_id="ord-repause-pending"
    )
    watch = _make_watch(env, threshold=1, window_seconds=300)

    assert watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ) == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)
    assert watch.pending_announcements() == 1

    env.book.resume_offer(offer.offer_id)
    assert watch.pending_announcements() == 0

    assert watch.report(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        status_code=503,
        announce=None,
    ) == OverloadOutcome(offer_id=offer.offer_id, offer_paused=True)

    pause_rows = _fetch_pauses(env.pool, offer.offer_id)
    assert len(pause_rows) == 2
    assert int(pause_rows[0][2]) < int(pause_rows[1][2])
    assert pause_rows[0][7] is None
    assert pause_rows[1][7] is None
    assert watch.pending_announcements() == 1
