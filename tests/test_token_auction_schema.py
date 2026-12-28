"""The exchange database refuses what the model forbids.

The file-level checks always run. The rest need a real PostgreSQL and follow
the suite's convention: they run where TR_CONFORMANCE_POSTGRES_DSN is set (CI
sets it) and skip elsewhere. Each run works in a schema of its own.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import errors
from psycopg_pool import ConnectionPool

import trusted_router.token_auction as token_auction
import trusted_router.token_auction.book as book_mod
from tests.test_token_auction_lifecycle import reachable_order_states
from trusted_router.token_auction.book import AuctionBook, NotFoundError
from trusted_router.token_auction.clearing import Ask, Bid, Fill, clear
from trusted_router.token_auction.lifecycle import (
    BOOK_STATUSES,
    MAX_OFFER_CONCURRENCY,
    MAX_ORDER_DEADLINE_SECONDS,
    MAX_ORDER_REQUESTS,
    OFFER_PAUSED_FOR_ERRORS,
    OPEN_ORDER_STATUSES,
    GrantStatus,
    OfferStatus,
    OnDeadline,
    OrderStatus,
    free_capacity,
)
from trusted_router.token_auction.pricing import (
    MAX_HOLD_MICRODOLLARS,
    MAX_INDEX_LEVEL,
    MAX_PERCENT_BPS,
    MAX_PRICE,
    MAX_WEIGHTED_TOKENS,
    TOKENS_PER_BILLION,
    split_fee,
    usage_cost_microdollars,
    weighted_tokens,
)

SCHEMA = Path(token_auction.__file__).with_name("schema.sql").read_text()


def _allowed(constraint: str) -> set[str]:
    """The quoted values of a named CHECK (... IN (...)) constraint."""
    match = re.search(rf"CONSTRAINT {constraint} CHECK \((\w+) IN \(([^)]*)\)\)", SCHEMA)
    assert match, f"{constraint} not found"
    return set(re.findall(r"'([^']*)'", match.group(2)))


def test_the_status_lists_are_the_ones_the_code_uses() -> None:
    assert _allowed("auction_orders_status") == {status.value for status in OrderStatus}
    assert _allowed("auction_offers_status") == {status.value for status in OfferStatus}
    assert _allowed("auction_offers_paused_for") == {"", OFFER_PAUSED_FOR_ERRORS}
    assert _allowed("auction_grants_status") == {status.value for status in GrantStatus}
    assert _allowed("auction_orders_on_deadline") == {choice.value for choice in OnDeadline}


def test_each_partial_index_covers_only_the_rows_its_reader_asks_for() -> None:
    """A round reads live offers and the orders the auction may fill; a gateway
    reads grants waiting to be claimed; the sweeps read leases that can lapse
    and ledger instructions not yet applied. An index that left rows out
    would make its reader scan the table, and one that took more in would
    grow with history. The outbox's two unique indexes each cover the
    instructions their rule is about, and the offers' unique index leaves out
    the withdrawn ones, so a model can be offered again."""
    predicates = dict(re.findall(r"INDEX IF NOT EXISTS (\w+)\n[^;]*\n\s+WHERE ([^;]*);", SCHEMA))
    book = ", ".join(sorted(f"'{status.value}'" for status in BOOK_STATUSES))
    open_ = ", ".join(sorted(f"'{status.value}'" for status in OPEN_ORDER_STATUSES))

    assert predicates == {
        "auction_offers_book": f"status = '{OfferStatus.LIVE.value}'",
        "auction_offers_one_per_model": f"status <> '{OfferStatus.WITHDRAWN.value}'",
        "auction_orders_book": f"status IN ({book})",
        "auction_orders_open_by_grade_price": f"status IN ({book}) AND limit_price > 0",
        "auction_orders_instant_open": f"instant AND status IN ({book})",
        "auction_orders_pending": f"status = '{OrderStatus.PENDING_NEW.value}'",
        "auction_orders_open_by_owner": f"status IN ({open_})",
        "auction_grants_to_claim": f"status = '{GrantStatus.OFFERED.value}'",
        "auction_grants_to_claim_by_grade": f"status = '{GrantStatus.OFFERED.value}'",
        "auction_grants_offered_by_order": f"status = '{GrantStatus.OFFERED.value}'",
        "auction_grants_leases": f"status = '{GrantStatus.CLAIMED.value}'",
        "auction_grants_leases_by_grade": f"status = '{GrantStatus.CLAIMED.value}'",
        "auction_grants_unfinished": f"status IN ('{GrantStatus.OFFERED.value}', '{GrantStatus.CLAIMED.value}')",
        "auction_grants_by_seller_settled": f"status = '{GrantStatus.SETTLED.value}'",
        "auction_ledger_outbox_one_charge_per_grant": "kind = 'charge'",
        "auction_ledger_outbox_one_hold_one_release": "kind <> 'charge'",
        "auction_ledger_outbox_pending": "applied_at IS NULL",
        "auction_ledger_outbox_pending_by_order": "applied_at IS NULL",
        "auction_events_by_order": "order_id IS NOT NULL",
        "auction_events_minute_tape": "kind = 'round_cleared' AND NOT (detail ? 'solo')",
        "auction_events_matched_minute":
            """kind = 'round_cleared' AND NOT (detail ? 'solo') AND NOT (detail @> '{"volume":0}')""",
        "auction_overload_pauses_unsent": "emailed_at IS NULL",
        "auction_pool_cooldown_until": "cooldown_until IS NOT NULL",
        "auction_events_offer_resumed": "kind = 'offer_resumed'",
    }


def _bound(constraint: str, column: str) -> int:
    """The upper bound a named CHECK puts on a column."""
    body = SCHEMA.split(f"CONSTRAINT {constraint} CHECK", 1)[1].split("CONSTRAINT", 1)[0]
    match = re.search(rf"\b{column} <= (\d+)", body)
    assert match, f"{constraint} does not bound {column}"
    return int(match.group(1))


def test_the_bounds_in_the_schema_are_the_ones_the_code_checks() -> None:
    assert _bound("auction_orders_limit_in_range", "limit_price") == MAX_PRICE
    assert _bound("auction_offers_limit_in_range", "limit_price") == MAX_PRICE
    assert _bound("auction_clears_price_in_range", "price") == MAX_PRICE
    assert _bound("auction_grants_delivery", "weighted_tokens") == MAX_WEIGHTED_TOKENS
    assert _bound("auction_orders_hold_in_range", "hold_microdollars") == MAX_HOLD_MICRODOLLARS
    assert _bound("auction_orders_limit_in_range", "limit_bps") == MAX_PERCENT_BPS
    assert _bound("auction_offers_limit_in_range", "limit_bps") == MAX_PERCENT_BPS
    assert _bound("auction_clears_index_in_range", "index_level") == MAX_INDEX_LEVEL
    assert _bound("auction_orders_quantities", "quantity") == MAX_ORDER_REQUESTS
    assert _bound("auction_offers_capacity", "max_concurrency") == MAX_OFFER_CONCURRENCY
    assert _bound("auction_offers_capacity", "in_flight") == MAX_OFFER_CONCURRENCY
    assert _bound("auction_grants_positive", "quantity") == min(MAX_ORDER_REQUESTS, MAX_OFFER_CONCURRENCY)

    deadline_body = SCHEMA.split("CONSTRAINT auction_orders_deadline_in_range CHECK", 1)[1].split("CONSTRAINT", 1)[0]
    days = re.search(r"interval '(\d+) days'", deadline_body)
    assert days, "auction_orders_deadline_in_range does not bound the deadline in days"
    assert int(days.group(1)) * 24 * 3600 == MAX_ORDER_DEADLINE_SECONDS


def test_every_statement_can_be_applied_again() -> None:
    creates = re.findall(r"^CREATE [^\n]*", SCHEMA, flags=re.MULTILINE)

    assert len(creates) >= 15, "the pattern stopped finding the statements"
    for line in creates:
        assert "IF NOT EXISTS" in line or line.startswith("CREATE OR REPLACE"), line
    assert not re.search(r"^\s*(DROP|ALTER|TRUNCATE|DELETE)\b", SCHEMA, flags=re.MULTILINE)


def _scratch_book_schema(admin: psycopg.Connection) -> str:
    name = f"auction_upgrade_{uuid.uuid4().hex}"
    admin.execute(f'CREATE SCHEMA "{name}"')
    return name


def _book_before_the_instant_column(dsn: str, name: str) -> None:
    """A book as the schema made it before ``auction_orders.instant``, with
    one order."""
    with psycopg.connect(dsn, options=f"-c search_path={name}") as conn:
        conn.execute(SCHEMA)
        conn.execute("ALTER TABLE auction_orders DROP COLUMN instant")
        conn.execute("INSERT INTO auction_grades (grade) VALUES ('B')")
        conn.execute(
            "INSERT INTO auction_orders (order_id, grade, owner, batch_id, limit_price, "
            "deadline, quantity, open_quantity, hold_microdollars) "
            "VALUES ('o1', 'B', 'buyer', 'b1', 10, now() + interval '1 minute', 1, 1, 1)"
        )


def _book_pool(dsn: str, name: str, *, lock_timeout: str) -> ConnectionPool[Any]:
    return ConnectionPool(
        conninfo=dsn,
        kwargs={"options": f"-c search_path={name} -c lock_timeout={lock_timeout}"},
        min_size=1,
        max_size=1,
        open=True,
    )


def _has_instant_column(conn: psycopg.Connection) -> bool:
    row = conn.execute(
        "SELECT count(*) FROM pg_attribute WHERE attrelid = 'auction_orders'::regclass "
        "AND attname = 'instant' AND NOT attisdropped"
    ).fetchone()
    return row == (1,)


def test_apply_schema_adds_the_instant_column_in_a_transaction_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A book made before the instant column gains it, false for the orders it
    holds. The column is committed before the file runs, so while the file
    runs (and builds the column's index) a reader with a short lock timeout
    reads the table and sees the column. The session's own lock timeout is as
    it was afterwards. A second run, with a reader holding the table, does not
    wait for it: it takes no exclusive lock once the column exists."""
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to check the schema against PostgreSQL")
    with psycopg.connect(dsn, autocommit=True) as admin:
        name = _scratch_book_schema(admin)
        try:
            _book_before_the_instant_column(dsn, name)
            pool = _book_pool(dsn, name, lock_timeout="1s")
            reads_while_the_file_ran: list[object] = []
            real_execute = psycopg.Connection.execute
            try:
                with psycopg.connect(
                    dsn, autocommit=True, options=f"-c search_path={name} -c lock_timeout=300"
                ) as reader:

                    def _spy(self: psycopg.Connection, query: Any, *args: Any, **kwargs: Any) -> Any:
                        if query is book_mod._SCHEMA_SQL:
                            row = real_execute(
                                reader, "SELECT instant FROM auction_orders WHERE order_id = 'o1'"
                            ).fetchone()
                            reads_while_the_file_ran.append(row)
                        return real_execute(self, query, *args, **kwargs)

                    with monkeypatch.context() as mp:
                        mp.setattr(psycopg.Connection, "execute", _spy)
                        AuctionBook(pool).apply_schema()
                assert reads_while_the_file_ran == [(False,)]
                with pool.connection() as conn:
                    assert conn.execute("SHOW lock_timeout").fetchone() == ("1s",)
                    index = conn.execute(
                        "SELECT 1 FROM pg_indexes WHERE schemaname = %s "
                        "AND indexname = 'auction_orders_instant_open'",
                        [name],
                    ).fetchone()
                    assert index == (1,)

                with psycopg.connect(dsn, options=f"-c search_path={name}") as holder:
                    holder.execute("SELECT count(*) FROM auction_orders").fetchone()
                    started = datetime.now(UTC)
                    AuctionBook(pool).apply_schema()
                    assert datetime.now(UTC) - started < timedelta(seconds=1)
                    holder.rollback()
            finally:
                pool.close()
        finally:
            admin.execute(f'DROP SCHEMA "{name}" CASCADE')


def test_apply_schema_gives_up_on_the_instant_column_after_two_seconds_and_changes_nothing() -> None:
    """Adding the column needs the table's exclusive lock. While a reader holds
    the table, apply_schema waits two seconds for it, then fails, leaving the
    book and the session's lock timeout as they were."""
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to check the schema against PostgreSQL")
    with psycopg.connect(dsn, autocommit=True) as admin:
        name = _scratch_book_schema(admin)
        try:
            _book_before_the_instant_column(dsn, name)
            pool = _book_pool(dsn, name, lock_timeout="0")
            try:
                with psycopg.connect(dsn, options=f"-c search_path={name}") as holder:
                    holder.execute("SELECT count(*) FROM auction_orders").fetchone()
                    started = datetime.now(UTC)
                    with pytest.raises(errors.LockNotAvailable):
                        AuctionBook(pool).apply_schema()
                    waited = datetime.now(UTC) - started
                    holder.rollback()
                assert timedelta(seconds=1.5) <= waited < timedelta(seconds=10), waited
                with pool.connection() as conn:
                    assert not _has_instant_column(conn)
                    assert conn.execute("SHOW lock_timeout").fetchone() == ("0",)
            finally:
                pool.close()
        finally:
            admin.execute(f'DROP SCHEMA "{name}" CASCADE')


# --- Against PostgreSQL -------------------------------------------------------


@pytest.fixture(scope="module")
def db() -> Iterator[psycopg.Connection]:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to check the schema against PostgreSQL")
    schema = f"auction_test_{uuid.uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        try:
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)  # idempotent: a second start changes nothing
            conn.execute("INSERT INTO auction_grades (grade) VALUES ('B')")
            yield conn
        finally:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def _order(db: psycopg.Connection, **columns: object) -> str:
    order_id = uuid.uuid4().hex
    row: dict[str, object] = {
        "order_id": order_id,
        "grade": "B",
        "owner": "ws-buyer",
        "batch_id": f"batch-{order_id}",
        "status": "new",
        "limit_price": 14_378_378,
        "limit_bps": 4000,
        "deadline": datetime.now(UTC) + timedelta(days=1),
        "quantity": 10,
        "open_quantity": 10,
        "hold_microdollars": 1_000_000,
    } | columns
    db.execute(
        f"INSERT INTO auction_orders ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",  # noqa: S608
        list(row.values()),
    )
    return order_id


def _offer(db: psycopg.Connection, **columns: object) -> str:
    offer_id = uuid.uuid4().hex
    row: dict[str, object] = {
        "offer_id": offer_id,
        "grade": "B",
        "owner": "ws-provider",
        "provider": f"provider-{offer_id}",
        "model": "example/model",
        "limit_bps": 2500,
        "max_concurrency": 64,
    } | columns
    db.execute(
        f"INSERT INTO auction_offers ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",  # noqa: S608
        list(row.values()),
    )
    return offer_id


def _round(db: psycopg.Connection, price: int = 14_378_378, grade: str = "B") -> int:
    clear_id = db.execute(
        "INSERT INTO auction_clears (grade, cleared_at, index_level, price, volume, demand_at_price, "
        "supply_at_price) VALUES (%s, clock_timestamp(), 133000000, %s, 5, 5, 64) RETURNING clear_id",
        [grade, price],
    ).fetchone()
    assert clear_id is not None
    return int(clear_id[0])


def _grant(db: psycopg.Connection, **columns: object) -> str:
    """A grant in grade B between the default buyer and provider, in a round of
    its own at the grant's price, unless told otherwise. A settled grant names
    the gateway that ran it, as the table requires, unless told otherwise."""
    price = columns.get("price", 14_378_378)
    grant_id = uuid.uuid4().hex
    row: dict[str, object] = {
        "grant_id": grant_id,
        "clear_id": _round(db, price) if isinstance(price, int) and 0 < price <= MAX_PRICE else _round(db),
        "grade": "B",
        "order_id": _order(db),
        "buyer": "ws-buyer",
        "offer_id": _offer(db),
        "seller": "ws-provider",
        "quantity": 5,
        "price": price,
    } | columns
    if row.get("status") == "settled":
        row.setdefault("claimed_by", "gateway-1")
    db.execute(
        f"INSERT INTO auction_grants ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",  # noqa: S608
        list(row.values()),
    )
    return grant_id


# The columns that may be empty. Every other column always has a value, and
# three rules lean on that: PostgreSQL does not check a foreign key for a row
# with a NULL in one of its columns, a CHECK passes when its answer is unknown,
# and a unique key admits any number of NULLs.
MAY_BE_EMPTY = {
    "auction_grades": {"last_cleared_at"},
    "auction_offers": {"limit_price", "limit_bps"},
    "auction_orders": {"limit_bps"},
    "auction_clears": {"index_level", "price"},
    "auction_grants": {"claimed_by", "lease_expires_at"},
    "auction_ledger_outbox": {"grant_id", "applied_at"},
    "auction_events": {"order_id", "offer_id", "clear_id", "grant_id"},
    "auction_book_identity": set(),
    "auction_order_registrations": set(),
    "auction_grant_usage": set(),
    "auction_overload_reports": set(),
    "auction_overload_pauses": {
        "cooldown_until",
        "emailed_at",
        "announce_claimed_at",
        "announce_claim_token",
        "announce_attempted_at",
        "recipients",
    },
    "auction_overload_pause_emails": set(),
    "auction_fence": {"verified_at", "stopped_at", "stop_ledger_mark"},
}


def test_only_the_listed_columns_may_be_empty(db: psycopg.Connection) -> None:
    empty: dict[str, set[str]] = {}
    for table, column, nullable in db.execute(
        "SELECT table_name, column_name, is_nullable FROM information_schema.columns "
        "WHERE table_schema = current_schema()"
    ):
        empty.setdefault(table, set()).update({column} if nullable == "YES" else ())

    assert empty == MAY_BE_EMPTY


def test_every_time_is_stored_as_an_instant(db: psycopg.Connection) -> None:
    """With its zone, never as a wall-clock time that reads differently from
    one session to the next."""
    kinds: dict[str, set[str]] = {}
    for table, column, kind in db.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND data_type LIKE 'timestamp%'"
    ):
        kinds.setdefault(kind, set()).add(f"{table}.{column}")

    assert kinds == {
        "timestamp with time zone": {
            "auction_grades.last_cleared_at",
            "auction_offers.created_at",
            "auction_offers.updated_at",
            "auction_orders.deadline",
            "auction_orders.created_at",
            "auction_orders.updated_at",
            "auction_clears.cleared_at",
            "auction_grants.lease_expires_at",
            "auction_grants.created_at",
            "auction_grants.updated_at",
            "auction_ledger_outbox.created_at",
            "auction_ledger_outbox.applied_at",
            "auction_events.at",
            "auction_book_identity.created_at",
            "auction_order_registrations.registered_at",
            "auction_grant_usage.recorded_at",
            "auction_overload_reports.reported_at",
            "auction_overload_pauses.created_at",
            "auction_overload_pauses.cooldown_until",
            "auction_overload_pauses.emailed_at",
            "auction_overload_pauses.announce_claimed_at",
            "auction_overload_pauses.announce_attempted_at",
            "auction_overload_pause_emails.sent_at",
            "auction_fence.verified_at",
            "auction_fence.stopped_at",
        }
    }


# Every column that is not a time, by the type it is stored as. A count of
# requests fits 32 bits; a price, an amount of money, a token count and a
# running number get 64. None is a float or a decimal, which would come back
# from the driver as something the code refuses, and no id has a length limit.
COLUMN_TYPES = {
    "integer": {
        "auction_offers": "limit_bps max_concurrency in_flight",
        "auction_orders": "limit_bps quantity open_quantity granted_quantity done_quantity",
        "auction_grants": "quantity delivered_quantity",
        "auction_overload_reports": "status_code",
        "auction_overload_pauses": "report_count account_reports window_seconds last_status_code recipients",
    },
    "bigint": {
        "auction_offers": "limit_price sequence",
        "auction_orders": "limit_price hold_microdollars charged_microdollars sequence",
        "auction_clears": "clear_id index_level price volume demand_at_price supply_at_price",
        "auction_grants": "clear_id price weighted_tokens charged_microdollars",
        "auction_ledger_outbox": "outbox_id amount_microdollars provider_microdollars fee_microdollars",
        "auction_events": "event_id clear_id",
        "auction_grant_usage": "weighted_tokens input_tokens output_tokens cached_tokens",
        "auction_overload_reports": "report_id resume_event_id",
        "auction_overload_pauses": "pause_id resume_event_id",
        "auction_overload_pause_emails": "pause_id",
        "auction_fence": "mark stop_ledger_mark",
    },
    "text": {
        "auction_grades": "grade halted_reason",
        "auction_offers": "offer_id grade owner provider model status paused_for",
        "auction_orders": "order_id grade owner batch_id api_key_hash status on_deadline",
        "auction_clears": "grade",
        "auction_grants": "grant_id grade order_id buyer offer_id seller status claimed_by",
        "auction_ledger_outbox": "kind order_id grant_id idempotency_key",
        "auction_events": "kind grade order_id offer_id grant_id",
        "auction_book_identity": "book_id",
        "auction_order_registrations": "order_id",
        "auction_grant_usage": "grant_id",
        "auction_overload_reports": "offer_id grant_id gateway_id detail",
        "auction_overload_pauses": "offer_id status_codes announce_claim_token",
        "auction_overload_pause_emails": "user_id",
        "auction_fence": "stop_reason",
    },
    "boolean": {
        "auction_grades": "halted",
        "auction_orders": "instant",
        "auction_offers": "reveal_provider",
        "auction_ledger_outbox": "refused",
        "auction_book_identity": "singleton",
        "auction_overload_reports": "counted provider_account",
        "auction_fence": "singleton",
    },
    "jsonb": {"auction_events": "detail"},
}


def test_every_column_is_stored_as_the_type_its_values_need(db: psycopg.Connection) -> None:
    stored: dict[str, dict[str, set[str]]] = {}
    for table, column, kind in db.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND data_type NOT LIKE 'timestamp%'"
    ):
        stored.setdefault(kind, {}).setdefault(table, set()).add(column)

    assert stored == {
        kind: {table: set(columns.split()) for table, columns in tables.items()}
        for kind, tables in COLUMN_TYPES.items()
    }


def test_a_deadline_is_the_same_instant_in_any_session_zone(db: psycopg.Connection) -> None:
    order_id = _order(db, created_at="2029-12-30T00:00:00Z", deadline="2030-01-01T00:00:00+05:00")

    with db.transaction():
        db.execute("SET LOCAL timezone = 'America/Los_Angeles'")
        same = db.execute(
            "SELECT deadline = '2029-12-31T19:00:00Z'::timestamptz FROM auction_orders WHERE order_id = %s",
            [order_id],
        ).fetchone()

    assert same == (True,)


@pytest.mark.parametrize(
    "insert",
    [
        "INSERT INTO auction_clears (clear_id, grade, cleared_at) VALUES (1000000, 'B', clock_timestamp())",
        "INSERT INTO auction_ledger_outbox (outbox_id, kind, order_id, amount_microdollars, idempotency_key) "
        "SELECT 1000000, 'hold', order_id, 1, 'numbered' FROM auction_orders LIMIT 1",
        "INSERT INTO auction_events (event_id, kind, grade) VALUES (1000000, 'order_accepted', 'B')",
    ],
    ids=["round", "ledger instruction", "event"],
)
def test_rounds_ledger_instructions_and_events_are_numbered_by_the_database(
    db: psycopg.Connection, insert: str
) -> None:
    """A writer cannot pick a number, so the numbers follow the order the rows
    were written in."""
    _order(db)

    with pytest.raises(errors.GeneratedAlways), db.transaction():
        db.execute(insert)  # type: ignore[arg-type]


@pytest.mark.parametrize("column", ["clear_id", "grade", "order_id", "buyer", "offer_id", "seller", "price"])
def test_a_grant_always_names_its_round_its_order_and_its_offer(db: psycopg.Connection, column: str) -> None:
    """Each of these is part of a foreign key, and a grant with a NULL in one
    would not be checked against its round, its order or its offer at all."""
    with pytest.raises(errors.NotNullViolation), db.transaction():
        _grant(db, **{column: None})


@pytest.mark.parametrize(
    "insert",
    [
        lambda db: _order(db, grade="no-such-grade"),
        lambda db: _offer(db, grade="no-such-grade"),
        lambda db: _round(db, grade="no-such-grade"),
    ],
    ids=["order", "offer", "round"],
)
def test_orders_offers_and_rounds_belong_to_a_grade_that_exists(
    db: psycopg.Connection, insert: Callable[[psycopg.Connection], object]
) -> None:
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        insert(db)


def test_what_a_row_starts_as(db: psycopg.Connection) -> None:
    """What the tables fill in when a row does not say. An offer starts paused
    and an order pending, so neither is in the book until something puts it
    there. A grant starts offered, with no lease and nothing delivered."""
    grade = db.execute(
        "INSERT INTO auction_grades (grade) VALUES (%s) RETURNING halted, halted_reason, last_cleared_at",
        [uuid.uuid4().hex],
    ).fetchone()
    assert grade == (False, "", None)

    offer = db.execute(
        "INSERT INTO auction_offers (offer_id, grade, owner, provider, model, limit_bps, max_concurrency) "
        "VALUES (%s, 'B', 'ws-provider', %s, 'example/model', 2500, 64) "
        "RETURNING status, paused_for, limit_price, in_flight, reveal_provider",
        [uuid.uuid4().hex, uuid.uuid4().hex],
    ).fetchone()
    assert offer == ("paused", "", None, 0, False)

    order = db.execute(
        "INSERT INTO auction_orders (order_id, grade, owner, batch_id, limit_price, deadline, quantity, "
        "open_quantity, hold_microdollars) "
        "VALUES (%s, 'B', 'ws-buyer', %s, 14378378, now() + interval '1 day', 10, 10, 1000000) "
        "RETURNING status, on_deadline, limit_bps, granted_quantity, done_quantity, charged_microdollars",
        [uuid.uuid4().hex, uuid.uuid4().hex],
    ).fetchone()
    assert order == ("pending_new", "spot", None, 0, 0, 0)

    round_ = db.execute(
        "INSERT INTO auction_clears (grade, cleared_at) VALUES ('B', clock_timestamp()) "
        "RETURNING index_level, price, volume, demand_at_price, supply_at_price"
    ).fetchone()
    assert round_ == (None, None, 0, 0, 0)

    grant = db.execute(
        "SELECT status, claimed_by, lease_expires_at, delivered_quantity, weighted_tokens, charged_microdollars "
        "FROM auction_grants WHERE grant_id = %s",
        [_grant(db)],
    ).fetchone()
    assert grant == ("offered", None, None, 0, 0, 0)

    instruction = db.execute(
        "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
        "VALUES ('hold', %s, 1000000, %s) "
        "RETURNING grant_id, provider_microdollars, fee_microdollars, applied_at, refused",
        [_order(db), uuid.uuid4().hex],
    ).fetchone()
    assert instruction == (None, 0, 0, None, False)

    event = db.execute(
        "INSERT INTO auction_events (kind, grade) VALUES ('order_accepted', 'B') "
        "RETURNING order_id, offer_id, clear_id, grant_id, detail"
    ).fetchone()
    assert event == (None, None, None, None, {})


def test_a_new_row_is_stamped_with_the_time_of_its_transaction(db: psycopg.Connection) -> None:
    """Every time a table fills in by itself is now(): one instant for all
    that a transaction writes, so the rows of one round agree with each other."""
    with db.transaction(force_rollback=True):
        grant_id = _grant(db)  # with an order, an offer and a round of its own
        stamps = db.execute(
            "WITH hold AS (INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
            "SELECT 'hold', order_id, 1000000, grant_id FROM auction_grants WHERE grant_id = %(grant)s "
            "RETURNING created_at), "
            "event AS (INSERT INTO auction_events (kind, grade) VALUES ('order_accepted', 'B') RETURNING at) "
            "SELECT now(), g.created_at, g.updated_at, o.created_at, o.updated_at, f.created_at, f.updated_at, "
            "hold.created_at, event.at "
            "FROM auction_grants g JOIN auction_orders o USING (order_id) JOIN auction_offers f USING (offer_id), "
            "hold, event WHERE g.grant_id = %(grant)s",
            {"grant": grant_id},
        ).fetchone()

    assert stamps is not None
    assert len(stamps) == 9
    assert set(stamps[1:]) == {stamps[0]}


def test_whatever_arrives_later_gets_the_higher_arrival_number(db: psycopg.Connection) -> None:
    """Offers and orders draw their arrival numbers from one sequence, and a
    number is never handed out twice."""
    arrivals = []
    for make, table, key in ((_offer, "auction_offers", "offer_id"), (_order, "auction_orders", "order_id")) * 2:
        row = db.execute(f"SELECT sequence FROM {table} WHERE {key} = %s", [make(db)]).fetchone()  # noqa: S608
        assert row is not None
        arrivals.append(row[0])

    assert arrivals == sorted(set(arrivals))


def test_the_stored_arrival_numbers_decide_a_tie_in_the_auction(db: psycopg.Connection) -> None:
    """Two offers at one price, then two orders at one price and deadline. In
    each pair the first to arrive has the id that sorts last, so an auction
    that fell back on the id would serve the other. The rows go to the
    auction as they are stored, which also shows that what PostgreSQL returns
    for these columns is what the auction takes."""
    first_offer, second_offer = "z" + uuid.uuid4().hex, "a" + uuid.uuid4().hex
    first_order, second_order = "z" + uuid.uuid4().hex, "a" + uuid.uuid4().hex
    shared_deadline = datetime.now(UTC) + timedelta(days=1)
    for offer_id in (first_offer, second_offer):
        _offer(db, offer_id=offer_id, limit_bps=None, limit_price=30, max_concurrency=1)
    for order_id in (first_order, second_order):
        _order(
            db,
            order_id=order_id,
            limit_bps=None,
            limit_price=30,
            deadline=shared_deadline,
            quantity=1,
            open_quantity=1,
        )

    asks = [
        Ask(offer_id, owner, limit_price, free_capacity(max_concurrency, in_flight), sequence)
        for offer_id, owner, limit_price, max_concurrency, in_flight, sequence in db.execute(
            "SELECT offer_id, owner, limit_price, max_concurrency, in_flight, sequence "
            "FROM auction_offers WHERE offer_id = ANY(%s)",
            [[first_offer, second_offer]],
        )
    ]
    bids = [
        Bid(order_id, owner, limit_price, open_quantity, int(deadline.timestamp()), sequence)
        for order_id, owner, limit_price, open_quantity, deadline, sequence in db.execute(
            "SELECT order_id, owner, limit_price, open_quantity, deadline, sequence "
            "FROM auction_orders WHERE order_id = ANY(%s)",
            [[first_order, second_order]],
        )
    ]

    assert len(asks) == len(bids) == 2
    assert clear(bids[:1], asks).fills == (Fill(bids[0].order_id, first_offer, 1),)
    assert clear(bids, asks[:1]).fills == (Fill(first_order, asks[0].offer_id, 1),)


# Every index the file creates by name: whether it is unique, and its key
# columns in order. The indexes behind a UNIQUE or PRIMARY KEY constraint are
# covered by the tests of those rules.
INDEXES = {
    "auction_offers_book": (False, ["grade"]),
    "auction_offers_one_per_model": (True, ["provider", "model", "grade"]),
    "auction_offers_by_owner": (False, ["owner", "sequence"]),
    "auction_orders_book": (False, ["grade", "deadline"]),
    "auction_orders_open_by_grade_price": (False, ["grade", "limit_price DESC"]),
    "auction_orders_instant_open": (False, ["grade", "order_id"]),
    "auction_orders_pending": (False, ["grade"]),
    "auction_orders_by_owner": (False, ["owner", "created_at DESC", "order_id DESC"]),
    "auction_orders_open_by_owner": (False, ["owner", "created_at DESC", "order_id DESC"]),
    "auction_grants_to_claim": (False, ["created_at", "grant_id"]),
    "auction_grants_to_claim_by_grade": (False, ["grade", "created_at", "grant_id"]),
    "auction_grants_offered_by_order": (False, ["order_id", "created_at", "grant_id"]),
    "auction_grants_leases": (False, ["lease_expires_at"]),
    "auction_grants_leases_by_grade": (False, ["grade", "lease_expires_at"]),
    "auction_grants_unfinished": (False, ["grant_id"]),
    "auction_grants_by_order": (False, ["order_id", "created_at", "grant_id"]),
    "auction_grants_by_seller": (False, ["seller", "created_at DESC", "grant_id DESC"]),
    "auction_grants_by_seller_offer": (False, ["seller", "offer_id", "created_at DESC", "grant_id DESC"]),
    "auction_grants_by_seller_settled": (False, ["seller", "updated_at DESC"]),
    "auction_ledger_outbox_one_charge_per_grant": (True, ["grant_id"]),
    "auction_ledger_outbox_one_hold_one_release": (True, ["order_id", "kind"]),
    "auction_ledger_outbox_pending": (False, ["outbox_id"]),
    "auction_ledger_outbox_by_order": (False, ["order_id", "outbox_id"]),
    "auction_ledger_outbox_pending_by_order": (False, ["order_id", "outbox_id"]),
    "auction_events_by_order": (False, ["order_id", "event_id"]),
    "auction_events_minute_tape": (False, ["grade", "at DESC"]),
    "auction_events_matched_minute": (False, ["grade", "at DESC"]),
    "auction_overload_reports_by_offer": (False, ["offer_id", "resume_event_id", "reported_at"]),
    "auction_overload_pauses_unsent": (False, ["created_at"]),
    "auction_pool_cooldown_until": (False, ["cooldown_until"]),
    "auction_events_offer_resumed": (False, ["offer_id", "event_id"]),
}


def test_each_index_is_keyed_on_what_its_reader_seeks_by(db: psycopg.Connection) -> None:
    """A round seeks live offers by grade and open orders by grade, soonest
    deadline first. A gateway takes the oldest grant waiting. The sweeps go
    by lease expiry and by instruction number. An index keyed on other
    columns would hold the same rows and never be used, which no query result
    shows: only the catalog does."""
    rows = db.execute(
        "SELECT c.relname, i.indisunique, "
        "(SELECT array_agg(pg_get_indexdef(i.indexrelid, k, true) "
        "|| CASE WHEN i.indoption[k - 1] & 1 = 1 THEN ' DESC' ELSE '' END ORDER BY k) "
        "FROM generate_series(1, i.indnkeyatts) AS k) "
        "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() "
        "AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conindid = i.indexrelid)"
    ).fetchall()

    assert {name: (unique, columns) for name, unique, columns in rows} == INDEXES


def test_the_database_stores_exactly_the_order_states_the_model_can_reach(db: psycopg.Connection) -> None:
    """Every (status, quantities) combination up to three units is tried: the
    table accepts a row if and only if the lifecycle model can produce it."""
    largest = 3
    reachable = reachable_order_states(largest)
    amounts = range(largest + 1)

    stored = set()
    for status, quantity, open_, granted, done in product(
        [s.value for s in OrderStatus], range(1, largest + 1), amounts, amounts, amounts
    ):
        try:
            with db.transaction():
                _order(
                    db,
                    status=status,
                    quantity=quantity,
                    open_quantity=open_,
                    granted_quantity=granted,
                    done_quantity=done,
                )
        except errors.CheckViolation:
            continue
        stored.add((status, quantity, open_, granted, done))

    assert stored == reachable
    assert len(reachable) > 50


# An order with one request delivered, so that it can carry a charge.
SOME_DONE = {"status": "partially_filled", "open_quantity": 9, "done_quantity": 1}


@pytest.mark.parametrize(
    ("columns", "constraint"),
    [
        ({"status": "open"}, "auction_orders_status"),
        ({"on_deadline": "retry"}, "auction_orders_on_deadline"),
        (
            {"created_at": "2030-01-01T00:00:00Z", "deadline": "2030-01-01T00:00:00Z"},
            "auction_orders_deadline_in_range",
        ),
        (
            {"created_at": "2030-01-01T00:00:00Z", "deadline": "2029-12-31T23:59:59Z"},
            "auction_orders_deadline_in_range",
        ),
        (
            {"created_at": "2030-01-01T00:00:00Z", "deadline": "2030-02-01T00:00:01Z"},
            "auction_orders_deadline_in_range",
        ),
        (
            {"created_at": "2030-01-01T00:00:00Z", "deadline": "2030-02-01T00:00:00.000001Z"},
            "auction_orders_deadline_in_range",
        ),
        ({"limit_price": 0}, "auction_orders_limit_in_range"),
        ({"limit_price": -1}, "auction_orders_limit_in_range"),
        ({"limit_price": MAX_PRICE + 1}, "auction_orders_limit_in_range"),
        ({"limit_bps": 0}, "auction_orders_limit_in_range"),
        ({"limit_bps": -1}, "auction_orders_limit_in_range"),
        ({"limit_bps": MAX_PERCENT_BPS + 1}, "auction_orders_limit_in_range"),
        ({"quantity": 0, "open_quantity": 0}, "auction_orders_quantities"),
        ({"open_quantity": -1}, "auction_orders_quantities"),
        (
            {"status": "canceled", "open_quantity": 0, "granted_quantity": -1, "done_quantity": 1},
            "auction_orders_quantities",
        ),
        (
            {"status": "canceled", "open_quantity": 0, "granted_quantity": 1, "done_quantity": -1},
            "auction_orders_quantities",
        ),
        (
            {"quantity": MAX_ORDER_REQUESTS + 1, "open_quantity": MAX_ORDER_REQUESTS + 1},
            "auction_orders_quantities",
        ),
        ({**SOME_DONE, "charged_microdollars": 1_000_001}, "auction_orders_charge_within_hold"),
        ({**SOME_DONE, "charged_microdollars": -1}, "auction_orders_charge_within_hold"),
        ({"charged_microdollars": 1}, "auction_orders_charge_needs_delivery"),
        (
            {"status": "canceled", "open_quantity": 0, "granted_quantity": 3, "charged_microdollars": 1},
            "auction_orders_charge_needs_delivery",
        ),
        ({"hold_microdollars": MAX_HOLD_MICRODOLLARS + 1}, "auction_orders_hold_in_range"),
    ],
)
def test_a_bad_order_is_refused(db: psycopg.Connection, columns: dict[str, object], constraint: str) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        _order(db, **columns)

    assert refused.value.diag.constraint_name == constraint


def test_an_orders_deadline_is_after_creation_and_at_most_31_days_out(db: psycopg.Connection) -> None:
    """Exact edges of the deadline CHECK, including across DST transitions."""
    created = datetime(2030, 1, 1, tzinfo=UTC)
    _order(db, created_at=created, deadline=created + timedelta(microseconds=1), on_deadline="cancel")
    _order(db, created_at=created, deadline=created + timedelta(seconds=60), on_deadline="spot")
    _order(db, created_at=created, deadline=created + timedelta(seconds=MAX_ORDER_DEADLINE_SECONDS))

    with db.transaction():
        db.execute("SET LOCAL timezone = 'America/Los_Angeles'")
        for start in (datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)):
            _order(db, created_at=start, deadline=start + timedelta(seconds=MAX_ORDER_DEADLINE_SECONDS))
            with pytest.raises(errors.CheckViolation) as refused, db.transaction():
                _order(
                    db,
                    created_at=start,
                    deadline=start + timedelta(seconds=MAX_ORDER_DEADLINE_SECONDS, microseconds=1),
                )
            assert refused.value.diag.constraint_name == "auction_orders_deadline_in_range"


def test_an_order_is_charged_only_once_some_of_its_work_is_done(db: psycopg.Connection) -> None:
    """One delivered request is enough for a charge up to the whole hold. Work
    can also be done and cost nothing: a charge rounds to the microdollar."""
    _order(db, **SOME_DONE, charged_microdollars=1_000_000)
    _order(db, **SOME_DONE, charged_microdollars=0)


def test_an_order_always_has_a_ceiling_and_may_have_a_peg(db: psycopg.Connection) -> None:
    _order(db, limit_bps=None)
    _order(db, limit_price=1, limit_bps=None)
    _order(db, limit_price=MAX_PRICE, hold_microdollars=MAX_HOLD_MICRODOLLARS)
    _order(db, limit_bps=1)
    _order(db, limit_bps=MAX_PERCENT_BPS)
    _order(db, quantity=MAX_ORDER_REQUESTS, open_quantity=MAX_ORDER_REQUESTS)

    with pytest.raises(errors.NotNullViolation), db.transaction():
        _order(db, limit_price=None)


def test_an_order_stores_the_largest_quantity_wherever_its_requests_are(db: psycopg.Connection) -> None:
    """Open, granted or done, and charged up to the largest hold."""
    largest = MAX_ORDER_REQUESTS

    _order(db, status="filled", quantity=largest, open_quantity=0, granted_quantity=largest)
    _order(
        db,
        status="filled",
        quantity=largest,
        open_quantity=0,
        done_quantity=largest,
        hold_microdollars=MAX_HOLD_MICRODOLLARS,
        charged_microdollars=MAX_HOLD_MICRODOLLARS,
    )


def test_a_batch_has_one_order(db: psycopg.Connection) -> None:
    _order(db, batch_id="batch-twice")

    with pytest.raises(errors.UniqueViolation), db.transaction():
        _order(db, batch_id="batch-twice")


@pytest.mark.parametrize(
    ("columns", "constraint"),
    [
        ({"status": "open"}, "auction_offers_status"),
        ({"status": "paused", "paused_for": "overload"}, "auction_offers_paused_for"),
        ({"status": "live", "paused_for": "errors"}, "auction_offers_paused_for_only_when_paused"),
        ({"status": "suspended", "paused_for": "errors"}, "auction_offers_paused_for_only_when_paused"),
        ({"status": "withdrawn", "paused_for": "errors"}, "auction_offers_paused_for_only_when_paused"),
        ({"limit_bps": None}, "auction_offers_one_limit"),
        ({"limit_price": 1, "limit_bps": 1}, "auction_offers_one_limit"),
        ({"limit_bps": -5}, "auction_offers_limit_in_range"),
        ({"limit_bps": 0}, "auction_offers_limit_in_range"),
        ({"limit_bps": MAX_PERCENT_BPS + 1}, "auction_offers_limit_in_range"),
        ({"limit_bps": None, "limit_price": 0}, "auction_offers_limit_in_range"),
        ({"limit_bps": None, "limit_price": -1}, "auction_offers_limit_in_range"),
        ({"limit_bps": None, "limit_price": MAX_PRICE + 1}, "auction_offers_limit_in_range"),
        ({"max_concurrency": -1}, "auction_offers_capacity"),
        ({"in_flight": -1}, "auction_offers_capacity"),
        ({"max_concurrency": MAX_OFFER_CONCURRENCY + 1}, "auction_offers_capacity"),
        ({"in_flight": MAX_OFFER_CONCURRENCY + 1}, "auction_offers_capacity"),
    ],
)
def test_a_bad_offer_is_refused(db: psycopg.Connection, columns: dict[str, object], constraint: str) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        _offer(db, **columns)

    assert refused.value.diag.constraint_name == constraint


def test_an_offer_is_priced_by_a_peg_or_by_a_fixed_price_up_to_the_largest(db: psycopg.Connection) -> None:
    _offer(db, limit_bps=1)
    _offer(db, limit_bps=MAX_PERCENT_BPS)
    _offer(db, limit_bps=None, limit_price=1)
    _offer(db, limit_bps=None, limit_price=MAX_PRICE)


def test_an_offer_can_run_the_largest_number_of_requests_at_once(db: psycopg.Connection) -> None:
    _offer(db, max_concurrency=MAX_OFFER_CONCURRENCY, in_flight=MAX_OFFER_CONCURRENCY)
    _offer(db, max_concurrency=0)


def test_an_offers_pause_cause_is_only_recorded_while_paused(db: psycopg.Connection) -> None:
    for status in ("live", "paused", "suspended", "withdrawn"):
        _offer(db, status=status, paused_for="")

    offer_id = _offer(db, status="paused", paused_for=OFFER_PAUSED_FOR_ERRORS)

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute("UPDATE auction_offers SET status = 'live' WHERE offer_id = %s", [offer_id])
    assert refused.value.diag.constraint_name == "auction_offers_paused_for_only_when_paused"

    db.execute("UPDATE auction_offers SET status = 'live', paused_for = '' WHERE offer_id = %s", [offer_id])

    with pytest.raises(errors.NotNullViolation), db.transaction():
        _offer(db, paused_for=None)


def test_an_offer_hides_its_provider_by_default_and_refuses_null(db: psycopg.Connection) -> None:
    default_offer = _offer(db)
    opted_in = _offer(db, reveal_provider=True)

    assert db.execute(
        "SELECT reveal_provider FROM auction_offers WHERE offer_id = %s", [default_offer]
    ).fetchone() == (False,)
    assert db.execute(
        "SELECT reveal_provider FROM auction_offers WHERE offer_id = %s", [opted_in]
    ).fetchone() == (True,)

    with pytest.raises(errors.NotNullViolation), db.transaction():
        _offer(db, reveal_provider=None)


@pytest.mark.parametrize("status", [status.value for status in OfferStatus])
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("offer_id", "renamed-offer"),
        ("grade", "A"),
        ("owner", "ws-other-provider"),
        ("provider", "other-provider"),
        ("model", "example/other-model"),
    ],
)
def test_an_offers_identity_cannot_be_changed(
    db: psycopg.Connection, status: str, column: str, value: str
) -> None:
    """In every status: a withdrawn offer's row is kept for the grants that name it."""
    db.execute("INSERT INTO auction_grades (grade) VALUES ('A') ON CONFLICT DO NOTHING")
    offer_id = _offer(db, status=status)

    with pytest.raises(errors.RestrictViolation, match="cannot be changed"), db.transaction():
        db.execute(
            f"UPDATE auction_offers SET {column} = %s WHERE offer_id = %s",  # noqa: S608
            [value, offer_id],
        )

    # A settled grant joined to this offer still cannot have its provider or model rewritten.
    _grant(db, offer_id=offer_id, status="settled", **DELIVERED_ONE)
    with pytest.raises(errors.RestrictViolation, match="cannot be changed"), db.transaction():
        db.execute(
            f"UPDATE auction_offers SET {column} = %s WHERE offer_id = %s",  # noqa: S608
            [value, offer_id],
        )


def test_an_offers_ordinary_fields_can_still_be_changed(db: psycopg.Connection) -> None:
    offer_id = _offer(db, status="paused", paused_for="", limit_bps=2500, max_concurrency=64, in_flight=0)

    db.execute(
        "UPDATE auction_offers SET status = 'paused', paused_for = 'errors', limit_bps = NULL, "
        "limit_price = 50000, max_concurrency = 32, in_flight = 4, reveal_provider = true, "
        "updated_at = now() WHERE offer_id = %s",
        [offer_id],
    )
    db.execute(
        "UPDATE auction_offers SET status = 'live', paused_for = '', limit_price = NULL, "
        "limit_bps = 3000, sequence = nextval('auction_arrival_seq') WHERE offer_id = %s",
        [offer_id],
    )
    db.execute("UPDATE auction_offers SET status = 'suspended' WHERE offer_id = %s", [offer_id])
    db.execute("UPDATE auction_offers SET status = 'withdrawn' WHERE offer_id = %s", [offer_id])


def test_an_offers_ceiling_can_be_lowered_below_what_is_running(db: psycopg.Connection) -> None:
    """It then has nothing free (lifecycle.free_capacity) until granted work settles or lapses."""
    offer_id = _offer(db, max_concurrency=8, in_flight=8)

    db.execute("UPDATE auction_offers SET max_concurrency = 2 WHERE offer_id = %s", [offer_id])


def test_a_provider_has_one_offer_per_model_in_a_grade(db: psycopg.Connection) -> None:
    _offer(db, provider="provider-once", model="example/model")

    with pytest.raises(errors.UniqueViolation) as refused, db.transaction():
        _offer(db, provider="provider-once", model="example/model")
    assert refused.value.diag.constraint_name == "auction_offers_one_per_model"

    # The rule is about the provider and the model, whichever account owns the offer.
    with pytest.raises(errors.UniqueViolation) as other_owner, db.transaction():
        _offer(db, provider="provider-once", model="example/model", owner="ws-another-owner")
    assert other_owner.value.diag.constraint_name == "auction_offers_one_per_model"

    # Another model in the grade, and the same model in another grade, are other offers.
    elsewhere = uuid.uuid4().hex
    db.execute("INSERT INTO auction_grades (grade) VALUES (%s)", [elsewhere])
    _offer(db, provider="provider-once", model="example/other")
    _offer(db, provider="provider-once", model="example/model", grade=elsewhere)


@pytest.mark.parametrize("status", ["live", "paused", "suspended"])
def test_an_offer_that_is_not_withdrawn_keeps_its_model_to_itself(db: psycopg.Connection, status: str) -> None:
    provider = f"provider-{uuid.uuid4().hex}"
    _offer(db, provider=provider, status=status)

    for second in ("live", "paused", "suspended"):
        with pytest.raises(errors.UniqueViolation) as refused, db.transaction():
            _offer(db, provider=provider, status=second)
        assert refused.value.diag.constraint_name == "auction_offers_one_per_model"


def test_a_withdrawn_offer_stays_for_its_grants_and_the_model_can_be_offered_again(
    db: psycopg.Connection,
) -> None:
    """Withdrawing ends an offer. Its row cannot go while a grant names it, so
    without this the provider could never offer that model again."""
    provider = f"provider-{uuid.uuid4().hex}"
    first = _offer(db, provider=provider, status="live")
    _grant(db, offer_id=first)
    db.execute("UPDATE auction_offers SET status = 'withdrawn' WHERE offer_id = %s", [first])

    with pytest.raises(errors.ForeignKeyViolation) as kept, db.transaction():
        db.execute("DELETE FROM auction_offers WHERE offer_id = %s", [first])
    assert kept.value.diag.constraint_name == "auction_grants_from_the_sellers_offer"

    second = _offer(db, provider=provider, status="live")
    db.execute("UPDATE auction_offers SET status = 'withdrawn' WHERE offer_id = %s", [second])
    _offer(db, provider=provider, status="paused")

    # A withdrawn offer cannot come back while another one stands for the model.
    with pytest.raises(errors.UniqueViolation) as revived, db.transaction():
        db.execute("UPDATE auction_offers SET status = 'live' WHERE offer_id = %s", [first])
    assert revived.value.diag.constraint_name == "auction_offers_one_per_model"


# A claim under a lease, and one request delivered at a price of one
# microdollar per weighted token: a result that is right in itself.
CLAIMED = {"status": "claimed", "claimed_by": "gateway-1", "lease_expires_at": "2030-01-01T00:00:00Z"}
DELIVERED_ONE = {
    "delivered_quantity": 1,
    "price": TOKENS_PER_BILLION,
    "weighted_tokens": 19,
    "charged_microdollars": 19,
}


@pytest.mark.parametrize(
    ("columns", "constraint"),
    [
        ({"status": "running"}, "auction_grants_status"),
        ({"quantity": 0}, "auction_grants_positive"),
        ({"quantity": min(MAX_ORDER_REQUESTS, MAX_OFFER_CONCURRENCY) + 1}, "auction_grants_positive"),
        ({"price": 0}, "auction_grants_positive"),
        ({"status": "claimed"}, "auction_grants_lease_only_when_claimed"),
        ({"status": "claimed", "lease_expires_at": "2030-01-01T00:00:00Z"}, "auction_grants_lease_only_when_claimed"),
        ({"status": "lapsed", "lease_expires_at": "2030-01-01T00:00:00Z"}, "auction_grants_lease_only_when_claimed"),
        (
            {"status": "lapsed", "claimed_by": "gateway-1", "lease_expires_at": "2030-01-01T00:00:00Z"},
            "auction_grants_lease_only_when_claimed",
        ),
        ({"status": "settled", "lease_expires_at": "2030-01-01T00:00:00Z"}, "auction_grants_lease_only_when_claimed"),
        (
            {"status": "settled", "claimed_by": None, "lease_expires_at": "2030-01-01T00:00:00Z"},
            "auction_grants_lease_only_when_claimed",
        ),
        ({"lease_expires_at": "2030-01-01T00:00:00Z"}, "auction_grants_lease_only_when_claimed"),
        ({"claimed_by": "gateway-1"}, "auction_grants_lease_only_when_claimed"),
        (
            {"claimed_by": "gateway-1", "lease_expires_at": "2030-01-01T00:00:00Z"},
            "auction_grants_lease_only_when_claimed",
        ),
        ({"status": "claimed", "claimed_by": "gateway-1"}, "auction_grants_lease_only_when_claimed"),
        ({"status": "settled", "claimed_by": None}, "auction_grants_lease_only_when_claimed"),
        (
            {"status": "settled", "claimed_by": None, **DELIVERED_ONE},
            "auction_grants_lease_only_when_claimed",
        ),
        ({"status": "settled", "delivered_quantity": 6}, "auction_grants_delivery"),
        ({"status": "settled", "delivered_quantity": -1}, "auction_grants_delivery"),
        ({"status": "settled", "delivered_quantity": 1, "weighted_tokens": -1}, "auction_grants_delivery"),
        ({"status": "settled", "delivered_quantity": 1, "charged_microdollars": -1}, "auction_grants_delivery"),
        ({"weighted_tokens": 1}, "auction_grants_results_only_when_settled"),
        ({"delivered_quantity": 1}, "auction_grants_results_only_when_settled"),
        ({"charged_microdollars": 1}, "auction_grants_results_only_when_settled"),
        # Results that would pass every other rule are still refused before the grant settles.
        (DELIVERED_ONE, "auction_grants_results_only_when_settled"),
        ({**CLAIMED, **DELIVERED_ONE}, "auction_grants_results_only_when_settled"),
        ({"status": "lapsed", **DELIVERED_ONE}, "auction_grants_results_only_when_settled"),
        ({"status": "lapsed", "claimed_by": "gateway-1", **DELIVERED_ONE}, "auction_grants_results_only_when_settled"),
        ({"status": "settled", "charged_microdollars": 1}, "auction_grants_settled_charge_needs_delivery"),
        ({"status": "settled", "weighted_tokens": 1}, "auction_grants_settled_charge_needs_delivery"),
        (
            {"status": "settled", "delivered_quantity": 1, "charged_microdollars": 1},
            "auction_grants_settled_charge_tokens_at_price",
        ),
        (
            {"status": "settled", "delivered_quantity": 1, "weighted_tokens": 1_380_000_000, "charged_microdollars": 19_841},
            "auction_grants_settled_charge_tokens_at_price",
        ),
        (
            {"status": "settled", "delivered_quantity": 1, "weighted_tokens": MAX_WEIGHTED_TOKENS + 1},
            "auction_grants_delivery",
        ),
    ],
)
def test_a_bad_grant_is_refused(db: psycopg.Connection, columns: dict[str, object], constraint: str) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        _grant(db, **columns)

    assert refused.value.diag.constraint_name == constraint


@pytest.mark.parametrize(
    ("elsewhere", "constraint"),
    [
        ("round", "auction_grants_at_the_rounds_price"),
        ("order", "auction_grants_for_the_buyers_order"),
        ("offer", "auction_grants_from_the_sellers_offer"),
    ],
)
def test_a_grant_stays_inside_one_grade(db: psycopg.Connection, elsewhere: str, constraint: str) -> None:
    """The round, the order and the offer of a grant are all in its grade."""
    db.execute("INSERT INTO auction_grades (grade) VALUES ('A') ON CONFLICT DO NOTHING")

    def grade(part: str) -> str:
        return "A" if part == elsewhere else "B"

    with pytest.raises(errors.ForeignKeyViolation) as refused, db.transaction():
        _grant(
            db,
            clear_id=_round(db, grade=grade("round")),
            order_id=_order(db, grade=grade("order")),
            offer_id=_offer(db, grade=grade("offer")),
        )

    assert refused.value.diag.constraint_name == constraint


def test_a_grant_carries_from_one_request_to_as_many_as_an_order_or_an_offer_holds(
    db: psycopg.Connection,
) -> None:
    largest = min(MAX_ORDER_REQUESTS, MAX_OFFER_CONCURRENCY)

    _grant(db, quantity=1)
    _grant(db, quantity=largest)
    _grant(db, quantity=largest, status="settled", delivered_quantity=largest)


def test_a_grant_never_joins_one_accounts_order_and_offer(db: psycopg.Connection) -> None:
    order_id, offer_id = _order(db, owner="ws-both"), _offer(db, owner="ws-both")

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        _grant(db, order_id=order_id, buyer="ws-both", offer_id=offer_id, seller="ws-both")

    assert refused.value.diag.constraint_name == "auction_grants_two_parties"


@pytest.mark.parametrize(
    ("party", "constraint"),
    [("buyer", "auction_grants_for_the_buyers_order"), ("seller", "auction_grants_from_the_sellers_offer")],
)
def test_a_grant_names_the_accounts_that_own_its_order_and_offer(
    db: psycopg.Connection, party: str, constraint: str
) -> None:
    with pytest.raises(errors.ForeignKeyViolation) as refused, db.transaction():
        _grant(db, **{party: "ws-someone-else"})

    assert refused.value.diag.constraint_name == constraint


def test_a_settled_grant_with_its_gateway_and_results_is_accepted(db: psycopg.Connection) -> None:
    """The rows refused above differ from this one in a single respect each."""
    _grant(db, status="settled", claimed_by="gateway-1", **DELIVERED_ONE)
    _grant(db, **CLAIMED)


def test_a_grant_can_lapse_before_or_after_it_is_claimed(db: psycopg.Connection) -> None:
    unclaimed, claimed = _grant(db), _grant(db)
    db.execute(
        "UPDATE auction_grants SET status = 'claimed', claimed_by = 'gateway-1', "
        "lease_expires_at = now() WHERE grant_id = %s",
        [claimed],
    )

    with pytest.raises(errors.CheckViolation) as kept_lease, db.transaction():
        db.execute("UPDATE auction_grants SET status = 'lapsed' WHERE grant_id = %s", [claimed])
    assert kept_lease.value.diag.constraint_name == "auction_grants_lease_only_when_claimed"

    db.execute(
        "UPDATE auction_grants SET status = 'lapsed', lease_expires_at = NULL WHERE grant_id = ANY(%s)",
        [[unclaimed, claimed]],
    )

    rows = db.execute(
        "SELECT status, claimed_by FROM auction_grants WHERE grant_id = ANY(%s) ORDER BY claimed_by NULLS FIRST",
        [[unclaimed, claimed]],
    ).fetchall()
    assert rows == [("lapsed", None), ("lapsed", "gateway-1")]


def test_every_grant_status_and_lease_combination_is_checked(db: psycopg.Connection) -> None:
    """All 16 combinations of (status, claimed_by set?, lease set?): the exact
    5 allowed ones succeed and the other 11 fail the lease CHECK."""
    allowed = {
        ("offered", False, False),
        ("claimed", True, True),
        ("settled", True, False),
        ("lapsed", False, False),
        ("lapsed", True, False),
    }
    accepted = set()
    for status, has_gateway, has_lease in product(
        [s.value for s in GrantStatus], [False, True], [False, True]
    ):
        cols: dict[str, object] = {
            "status": status,
            "claimed_by": "gateway-1" if has_gateway else None,
            "lease_expires_at": "2030-01-01T00:00:00Z" if has_lease else None,
        }
        try:
            with db.transaction():
                _grant(db, **cols)
        except errors.CheckViolation as refused:
            assert refused.diag.constraint_name == "auction_grants_lease_only_when_claimed"
            continue
        accepted.add((status, has_gateway, has_lease))

    assert accepted == allowed


def test_a_grant_trades_at_its_rounds_price(db: psycopg.Connection) -> None:
    clear_id = _round(db, 30)

    _grant(db, clear_id=clear_id, price=30)

    with pytest.raises(errors.ForeignKeyViolation) as refused, db.transaction():
        _grant(db, clear_id=clear_id, price=31)
    assert refused.value.diag.constraint_name == "auction_grants_at_the_rounds_price"


def test_a_grant_can_be_claimed_under_a_lease_and_settled(db: psycopg.Connection) -> None:
    grant_id = _grant(db)

    db.execute(
        "UPDATE auction_grants SET status = 'claimed', claimed_by = 'gateway-1', "
        "lease_expires_at = now() + interval '2 minutes' WHERE grant_id = %s",
        [grant_id],
    )
    usage = {"input_tokens": 120_000_000, "output_tokens": 4_500_000}
    db.execute(
        "UPDATE auction_grants SET status = 'settled', lease_expires_at = NULL, delivered_quantity = 4, "
        "weighted_tokens = %s, charged_microdollars = %s WHERE grant_id = %s",
        [weighted_tokens(**usage), usage_cost_microdollars(14_378_378, **usage), grant_id],
    )

    row = db.execute(
        "SELECT status, delivered_quantity, weighted_tokens, charged_microdollars FROM auction_grants "
        "WHERE grant_id = %s",
        [grant_id],
    ).fetchone()
    assert row == ("settled", 4, 1_380_000_000, 19_842_162)


@pytest.mark.parametrize(
    ("price", "usage"),
    [
        (50_000_000, {"input_tokens": 1, "output_tokens": 0}),  # exactly half a microdollar
        (250_000_000, {"input_tokens": 1, "output_tokens": 0}),  # 2.5: half up, not half to even
        (49_999_999, {"input_tokens": 1, "output_tokens": 0}),  # rounds to nothing
        (14_378_378, {"input_tokens": 120_000_000, "output_tokens": 4_500_000}),
        (1, {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 1}),
        # The largest price and usage the columns hold comfortably: the product passes bigint.
        (2_000_000_000, {"input_tokens": 50_000_000_000, "output_tokens": 50_000_000_000}),
        # 1,500,000,000.999999999 microdollars before the half is added and dropped
        # again: a division that rounds its result reports one more.
        (1_000_000_001, {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 1_499_999_999}),
        # The largest price and the most one grant can carry: 10**18 microdollars.
        (MAX_PRICE, {"input_tokens": 0, "output_tokens": 0, "cached_tokens": MAX_WEIGHTED_TOKENS}),
    ],
)
def test_a_settled_grant_is_charged_exactly_what_the_pricing_function_says(
    db: psycopg.Connection, price: int, usage: dict[str, int]
) -> None:
    """The table repeats pricing.usage_cost_microdollars: it stores that amount
    and refuses a microdollar either side of it."""
    units, charge = weighted_tokens(**usage), usage_cost_microdollars(price, **usage)
    settled = {"status": "settled", "delivered_quantity": 1, "price": price, "weighted_tokens": units}

    _grant(db, **settled, charged_microdollars=charge)

    for wrong in (charge - 1, charge + 1):
        if wrong < 0:
            continue
        with pytest.raises(errors.CheckViolation) as refused, db.transaction():
            _grant(db, **settled, charged_microdollars=wrong)
        assert refused.value.diag.constraint_name == "auction_grants_settled_charge_tokens_at_price"


@pytest.mark.parametrize(
    ("price", "volume", "demand", "supply"),
    [
        (None, 3, 3, 3),
        (None, 1, 0, 0),
        (None, -1, 0, 0),
        (None, 0, 1, 0),
        (None, 0, 0, 1),
        (None, 0, -1, 0),
        (None, 0, 0, -1),
        (14_378_378, 0, 0, 0),
        (0, 3, 3, 3),
        (-1, 3, 3, 3),
        (14_378_378, 3, 2, 3),
        (14_378_378, 3, 3, 2),
        (14_378_378, 1, 2, 2),
        (14_378_378, 3, -1, -1),
        (14_378_378, 3, 0, 0),
    ],
)
def test_a_round_is_recorded_only_as_the_auction_can_report_it(
    db: psycopg.Connection, price: int | None, volume: int, demand: int, supply: int
) -> None:
    """A price exactly when something traded, and a volume that is all the
    demand or all the supply at that price, whichever is smaller."""
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(
            "INSERT INTO auction_clears (grade, cleared_at, index_level, price, volume, demand_at_price, "
            "supply_at_price) VALUES ('B', clock_timestamp(), 133000000, %s, %s, %s, %s)",
            [price, volume, demand, supply],
        )

    assert refused.value.diag.constraint_name == "auction_clears_price_with_volume"


def test_a_rounds_totals_can_pass_what_one_order_or_offer_may_hold(db: psycopg.Connection) -> None:
    """Three thousand orders of a million requests each are three billion
    requests of demand, more than a 32-bit column holds. The same goes for
    supply and volume."""
    stored = db.execute(
        "INSERT INTO auction_clears (grade, cleared_at, index_level, price, volume, "
        "demand_at_price, supply_at_price) VALUES ('B', clock_timestamp(), 133000000, 30, 3000000000, "
        "3000000001, 3000000000) RETURNING volume, demand_at_price, supply_at_price"
    ).fetchone()

    assert stored == (3_000_000_000, 3_000_000_001, 3_000_000_000)


def test_a_rounds_price_stays_inside_the_bound(db: psycopg.Connection) -> None:
    insert = (
        "INSERT INTO auction_clears (grade, cleared_at, price, volume, demand_at_price, supply_at_price) "
        "VALUES ('B', clock_timestamp(), %s, 1, 1, 1)"
    )

    db.execute(insert, [MAX_PRICE])

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(insert, [MAX_PRICE + 1])
    assert refused.value.diag.constraint_name == "auction_clears_price_in_range"


@pytest.mark.parametrize("index_level", [None, 1, MAX_INDEX_LEVEL])
def test_a_round_records_the_index_level_it_used_or_none(db: psycopg.Connection, index_level: int | None) -> None:
    """None for a round of fixed limits while the index was unpublished."""
    db.execute(
        "INSERT INTO auction_clears (grade, cleared_at, index_level, price, volume, demand_at_price, "
        "supply_at_price) VALUES ('B', clock_timestamp(), %s, 30, 3, 3, 64)",
        [index_level],
    )


@pytest.mark.parametrize("index_level", [0, -1, MAX_INDEX_LEVEL + 1])
def test_a_rounds_index_level_stays_inside_the_bound(db: psycopg.Connection, index_level: int) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(
            "INSERT INTO auction_clears (grade, cleared_at, index_level, price, volume, demand_at_price, "
            "supply_at_price) VALUES ('B', clock_timestamp(), %s, 30, 3, 3, 64)",
            [index_level],
        )
    assert refused.value.diag.constraint_name == "auction_clears_index_in_range"


def test_a_grade_clears_once_per_round(db: psycopg.Connection) -> None:
    insert = (
        "INSERT INTO auction_clears (grade, cleared_at, index_level) "
        "VALUES ('B', '2030-01-01T00:00:00Z', 133000000)"
    )
    db.execute(insert)

    with pytest.raises(errors.UniqueViolation), db.transaction():
        db.execute(insert)

    # Another grade clears at the same instant.
    elsewhere = uuid.uuid4().hex
    db.execute("INSERT INTO auction_grades (grade) VALUES (%s)", [elsewhere])
    db.execute(
        "INSERT INTO auction_clears (grade, cleared_at, index_level) VALUES (%s, '2030-01-01T00:00:00Z', 133000000)",
        [elsewhere],
    )


CHARGE = (
    "INSERT INTO auction_ledger_outbox (kind, order_id, grant_id, amount_microdollars, "
    "provider_microdollars, fee_microdollars, idempotency_key) VALUES ('charge', %s, %s, %s, %s, %s, %s)"
)


def _order_of(db: psycopg.Connection, grant_id: str) -> str:
    order_id = db.execute("SELECT order_id FROM auction_grants WHERE grant_id = %s", [grant_id]).fetchone()
    assert order_id is not None
    return str(order_id[0])


def _settled_grant(db: psycopg.Connection, charge: int) -> tuple[str, str]:
    """A settled grant that cost exactly ``charge``, and its order. At a price
    of one microdollar per weighted token the charge is the token count."""
    grant_id = _grant(
        db,
        status="settled",
        delivered_quantity=1,
        price=TOKENS_PER_BILLION,
        weighted_tokens=charge,
        charged_microdollars=charge,
    )
    return grant_id, _order_of(db, grant_id)


@pytest.mark.parametrize("fee_bps", [0, 1, 500, 3333, 10_000])
@pytest.mark.parametrize("cost", [1, 19, 19_861_716, 9_999_999_999])
def test_the_outbox_takes_the_split_the_code_computes_and_no_other(
    db: psycopg.Connection, cost: int, fee_bps: int
) -> None:
    provider, fee = split_fee(cost, fee_bps)
    grant_id, order_id = _settled_grant(db, cost)
    too_much = (provider + 1, fee)
    too_little = (provider - 1, fee) if provider else (provider, fee - 1)

    for wrong in (too_much, too_little):
        with pytest.raises(errors.CheckViolation) as refused, db.transaction():
            db.execute(CHARGE, [order_id, grant_id, cost, *wrong, f"charge:{grant_id}:skewed"])
        assert refused.value.diag.constraint_name == "auction_ledger_outbox_charge_splits_exactly"

    db.execute(CHARGE, [order_id, grant_id, cost, provider, fee, f"charge:{grant_id}"])


@pytest.mark.parametrize(("provider", "fee"), [(-1, 20), (20, -1)])
def test_neither_side_of_a_split_can_be_negative_even_when_the_sum_is_exact(
    db: psycopg.Connection, provider: int, fee: int
) -> None:
    grant_id, order_id = _settled_grant(db, 19)

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(CHARGE, [order_id, grant_id, 19, provider, fee, uuid.uuid4().hex])

    assert refused.value.diag.constraint_name == "auction_ledger_outbox_amounts"


def test_a_grant_is_charged_once_whatever_key_the_second_attempt_carries(db: psycopg.Connection) -> None:
    grant_id, order_id = _settled_grant(db, 19)
    db.execute(CHARGE, [order_id, grant_id, 19, 19, 0, f"charge:{grant_id}"])

    with pytest.raises(errors.UniqueViolation) as refused, db.transaction():
        db.execute(CHARGE, [order_id, grant_id, 19, 19, 0, f"charge:{grant_id}:again"])
    assert refused.value.diag.constraint_name == "auction_ledger_outbox_one_charge_per_grant"

    other, other_order = _settled_grant(db, 19)
    with pytest.raises(errors.UniqueViolation) as refused, db.transaction():
        db.execute(CHARGE, [other_order, other, 19, 19, 0, f"charge:{grant_id}"])
    assert refused.value.diag.constraint_name == "auction_ledger_outbox_once"


def test_an_order_is_charged_once_for_each_of_its_grants(db: psycopg.Connection) -> None:
    """One hold and one release per order, and as many charges as it has grants."""
    first, order_id = _settled_grant(db, 19)
    second = _grant(
        db,
        order_id=order_id,
        status="settled",
        delivered_quantity=1,
        price=TOKENS_PER_BILLION,
        weighted_tokens=7,
        charged_microdollars=7,
    )

    db.execute(CHARGE, [order_id, first, 19, 19, 0, f"charge:{first}"])
    db.execute(CHARGE, [order_id, second, 7, 7, 0, f"charge:{second}"])


def test_a_ledger_instruction_names_an_order_that_exists(db: psycopg.Connection) -> None:
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        db.execute(
            "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
            "VALUES ('hold', 'no-such-order', 1000000, %s)",
            [uuid.uuid4().hex],
        )


def test_a_charge_is_for_its_grants_order_and_exactly_what_the_grant_recorded(db: psycopg.Connection) -> None:
    grant_id, order_id = _settled_grant(db, 19)

    for amount, order in ((18, order_id), (20, order_id), (19, _order(db))):
        with pytest.raises(errors.ForeignKeyViolation) as refused, db.transaction():
            db.execute(CHARGE, [order, grant_id, amount, amount, 0, uuid.uuid4().hex])
        assert refused.value.diag.constraint_name == "auction_ledger_outbox_charges_what_the_grant_recorded"


def test_a_grant_that_has_not_settled_cannot_be_charged(db: psycopg.Connection) -> None:
    grant_id = _grant(db)
    order_id = _order_of(db, grant_id)

    with pytest.raises(errors.ForeignKeyViolation) as unsettled, db.transaction():
        db.execute(CHARGE, [order_id, grant_id, 999, 999, 0, uuid.uuid4().hex])
    assert unsettled.value.diag.constraint_name == "auction_ledger_outbox_charges_what_the_grant_recorded"

    with pytest.raises(errors.CheckViolation) as nothing, db.transaction():
        db.execute(CHARGE, [order_id, grant_id, 0, 0, 0, uuid.uuid4().hex])
    assert nothing.value.diag.constraint_name == "auction_ledger_outbox_charge_moves_money"


@pytest.mark.parametrize(
    "final",
    [
        {"status": "settled", "claimed_by": "gateway-1"},
        {"status": "lapsed"},
        {"status": "lapsed", "claimed_by": "gateway-1"},
    ],
    ids=["settled", "lapsed-unclaimed", "lapsed-after-a-claim"],
)
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE auction_grants SET updated_at = now() WHERE grant_id = %s",
        "UPDATE auction_grants SET status = 'offered', claimed_by = NULL WHERE grant_id = %s",
        "UPDATE auction_grants SET quantity = quantity + 1 WHERE grant_id = %s",
        "DELETE FROM auction_grants WHERE grant_id = %s",
    ],
)
def test_a_settled_or_lapsed_grant_never_changes(
    db: psycopg.Connection, final: dict[str, object], change: str
) -> None:
    """Whether or not a gateway ever claimed it."""
    grant_id = _grant(db, **final)

    with pytest.raises(errors.RestrictViolation, match="cannot be changed"), db.transaction():
        db.execute(change, [grant_id])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "change",
    [
        # Each keeps the charge the same and so would pass every other constraint.
        "UPDATE auction_grants SET delivered_quantity = 2 WHERE grant_id = %s",
        "UPDATE auction_grants SET weighted_tokens = 21 WHERE grant_id = %s",
        "UPDATE auction_grants SET claimed_by = 'someone-else' WHERE grant_id = %s",
    ],
)
def test_a_charged_grant_cannot_be_rewritten_around_its_charge(db: psycopg.Connection, change: str) -> None:
    """20 weighted tokens at 100,000,000 cost 2 microdollars, and so do 21."""
    grant_id = _grant(
        db, status="settled", delivered_quantity=1, price=100_000_000, weighted_tokens=20, charged_microdollars=2
    )
    db.execute(CHARGE, [_order_of(db, grant_id), grant_id, 2, 2, 0, uuid.uuid4().hex])

    with pytest.raises(errors.RestrictViolation, match="cannot be changed"), db.transaction():
        db.execute(change, [grant_id])  # type: ignore[arg-type]


def _charged(db: psycopg.Connection) -> int:
    grant_id, order_id = _settled_grant(db, 19)
    outbox_id = db.execute(CHARGE + " RETURNING outbox_id", [order_id, grant_id, 19, 19, 0, uuid.uuid4().hex]).fetchone()
    assert outbox_id is not None
    return int(outbox_id[0])


def test_a_ledger_instruction_is_marked_applied_once(db: psycopg.Connection) -> None:
    outbox_id = _charged(db)

    db.execute("UPDATE auction_ledger_outbox SET applied_at = now() WHERE outbox_id = %s", [outbox_id])

    for again in ("now()", "NULL"):
        with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
            db.execute(
                f"UPDATE auction_ledger_outbox SET applied_at = {again} WHERE outbox_id = %s",  # noqa: S608
                [outbox_id],
            )


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE auction_ledger_outbox SET idempotency_key = 'another' WHERE outbox_id = %s",
        "UPDATE auction_ledger_outbox SET provider_microdollars = 18, fee_microdollars = 1 WHERE outbox_id = %s",
        "UPDATE auction_ledger_outbox SET applied_at = now(), idempotency_key = 'another' WHERE outbox_id = %s",
        "UPDATE auction_ledger_outbox SET created_at = now() - interval '1 day' WHERE outbox_id = %s",
        "UPDATE auction_ledger_outbox SET applied_at = applied_at WHERE outbox_id = %s",
        "DELETE FROM auction_ledger_outbox WHERE outbox_id = %s",
    ],
)
def test_a_ledger_instruction_cannot_be_rewritten_or_removed(db: psycopg.Connection, change: str) -> None:
    """So a grant cannot be charged again by deleting its charge, or requeued
    under another key."""
    outbox_id = _charged(db)

    with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
        db.execute(change, [outbox_id])  # type: ignore[arg-type]


# Every column of a ledger instruction except applied_at and refused, with a
# change to try on it. outbox_id is an identity column: PostgreSQL lets a
# statement set it to DEFAULT, which draws a new number, and to nothing else.
OUTBOX_CHANGES = {
    "outbox_id": "DEFAULT",
    "kind": "'release'",
    "order_id": "order_id || 'x'",
    "grant_id": "NULL",
    "amount_microdollars": "amount_microdollars + 1",
    "provider_microdollars": "provider_microdollars + 1",
    "fee_microdollars": "fee_microdollars + 1",
    "idempotency_key": "idempotency_key || 'x'",
    "created_at": "created_at - interval '1 day'",
}


def test_every_column_of_a_ledger_instruction_is_covered(db: psycopg.Connection) -> None:
    """A column added later has to be added to the list above, so the next
    test tries it."""
    columns = {
        str(row[0])
        for row in db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'auction_ledger_outbox'"
        )
    }

    assert columns == set(OUTBOX_CHANGES) | {"applied_at", "refused"}
    with pytest.raises(errors.GeneratedAlways), db.transaction():
        db.execute("UPDATE auction_ledger_outbox SET outbox_id = outbox_id + 1000000")


@pytest.mark.parametrize("column", sorted(OUTBOX_CHANGES))
def test_marking_a_ledger_instruction_applied_changes_nothing_else(db: psycopg.Connection, column: str) -> None:
    outbox_id = _charged(db)
    change = f"{column} = {OUTBOX_CHANGES[column]}"

    for assignments in (f"applied_at = now(), {change}", change):
        with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
            db.execute(
                f"UPDATE auction_ledger_outbox SET {assignments} WHERE outbox_id = %s",  # noqa: S608
                [outbox_id],
            )

    hold_row = db.execute(
        "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
        "VALUES ('hold', %s, 1000000, %s) RETURNING outbox_id",
        [_order(db), uuid.uuid4().hex],
    ).fetchone()
    assert hold_row is not None
    hold_change = "grant_id = 'some-grant'" if column == "grant_id" else change
    with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
        db.execute(
            f"UPDATE auction_ledger_outbox SET applied_at = now(), refused = true, {hold_change} "  # noqa: S608
            "WHERE outbox_id = %s",
            [hold_row[0]],
        )


def test_a_hold_can_be_marked_applied_and_refused_once(db: psycopg.Connection) -> None:
    hold = db.execute(
        "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
        "VALUES ('hold', %s, 1000000, %s) RETURNING outbox_id, refused",
        [_order(db), uuid.uuid4().hex],
    ).fetchone()
    assert hold is not None and hold[1] is False
    hold_id = int(hold[0])

    # Cannot set refused without applied_at.
    for assignment in ("refused = true", "refused = false"):
        with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
            db.execute(
                f"UPDATE auction_ledger_outbox SET {assignment} WHERE outbox_id = %s",  # noqa: S608
                [hold_id],
            )

    # Marking applied and refused together succeeds.
    db.execute(
        "UPDATE auction_ledger_outbox SET applied_at = now(), refused = true WHERE outbox_id = %s",
        [hold_id],
    )
    assert db.execute("SELECT refused FROM auction_ledger_outbox WHERE outbox_id = %s", [hold_id]).fetchone() == (
        True,
    )

    # Once applied, refused cannot be changed back or updated again.
    for assignment in ("refused = false", "applied_at = now(), refused = false", "applied_at = NULL, refused = false"):
        with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
            db.execute(
                f"UPDATE auction_ledger_outbox SET {assignment} WHERE outbox_id = %s",  # noqa: S608
                [hold_id],
            )

    # An accepted hold also cannot be marked refused after it was applied.
    accepted = db.execute(
        "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
        "VALUES ('hold', %s, 1000000, %s) RETURNING outbox_id",
        [_order(db), uuid.uuid4().hex],
    ).fetchone()
    assert accepted is not None
    db.execute("UPDATE auction_ledger_outbox SET applied_at = now() WHERE outbox_id = %s", [accepted[0]])
    with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
        db.execute("UPDATE auction_ledger_outbox SET refused = true WHERE outbox_id = %s", [accepted[0]])

    # Inserting an already-applied refused hold is allowed.
    db.execute(
        "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key, "
        "applied_at, refused) VALUES ('hold', %s, 1000000, %s, now(), true)",
        [_order(db), uuid.uuid4().hex],
    )


def test_refused_is_only_allowed_on_an_applied_hold(db: psycopg.Connection) -> None:
    order_id = _order(db)
    grant_id, charge_order = _settled_grant(db, 19)

    # Unapplied hold with refused = true.
    with pytest.raises(errors.CheckViolation) as unapplied_hold, db.transaction():
        db.execute(
            "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key, refused) "
            "VALUES ('hold', %s, 1000000, %s, true)",
            [order_id, uuid.uuid4().hex],
        )
    assert unapplied_hold.value.diag.constraint_name == "auction_ledger_outbox_refused_only_on_applied_hold"

    # Non-hold inserts (applied or unapplied) with refused = true.
    for applied in (None, datetime.now(UTC)):
        with pytest.raises(errors.CheckViolation) as release_refused, db.transaction():
            db.execute(
                "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key, "
                "applied_at, refused) VALUES ('release', %s, 1000000, %s, %s, true)",
                [order_id, uuid.uuid4().hex, applied],
            )
        assert release_refused.value.diag.constraint_name == "auction_ledger_outbox_refused_only_on_applied_hold"

        with pytest.raises(errors.CheckViolation) as charge_refused, db.transaction():
            db.execute(
                "INSERT INTO auction_ledger_outbox (kind, order_id, grant_id, amount_microdollars, "
                "provider_microdollars, fee_microdollars, idempotency_key, applied_at, refused) "
                "VALUES ('charge', %s, %s, 19, 19, 0, %s, %s, true)",
                [charge_order, grant_id, uuid.uuid4().hex, applied],
            )
        assert charge_refused.value.diag.constraint_name == "auction_ledger_outbox_refused_only_on_applied_hold"

    # Marking a non-hold row applied with refused = true is refused by the CHECK.
    release_row = db.execute(
        "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
        "VALUES ('release', %s, 1000000, %s) RETURNING outbox_id",
        [order_id, uuid.uuid4().hex],
    ).fetchone()
    assert release_row is not None
    with pytest.raises(errors.CheckViolation) as upd_release, db.transaction():
        db.execute(
            "UPDATE auction_ledger_outbox SET applied_at = now(), refused = true WHERE outbox_id = %s",
            [release_row[0]],
        )
    assert upd_release.value.diag.constraint_name == "auction_ledger_outbox_refused_only_on_applied_hold"

    charge_id = _charged(db)
    with pytest.raises(errors.CheckViolation) as upd_charge, db.transaction():
        db.execute(
            "UPDATE auction_ledger_outbox SET applied_at = now(), refused = true WHERE outbox_id = %s",
            [charge_id],
        )
    assert upd_charge.value.diag.constraint_name == "auction_ledger_outbox_refused_only_on_applied_hold"

    # NULL is refused on insert and update.
    with pytest.raises(errors.NotNullViolation), db.transaction():
        db.execute(
            "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key, refused) "
            "VALUES ('hold', %s, 1000000, %s, NULL)",
            [order_id, uuid.uuid4().hex],
        )
    hold_row = db.execute(
        "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
        "VALUES ('hold', %s, 1000000, %s) RETURNING outbox_id",
        [order_id, uuid.uuid4().hex],
    ).fetchone()
    assert hold_row is not None
    with pytest.raises(errors.NotNullViolation), db.transaction():
        db.execute(
            "UPDATE auction_ledger_outbox SET applied_at = now(), refused = NULL WHERE outbox_id = %s",
            [hold_row[0]],
        )


def test_the_ledger_instructions_cannot_be_emptied(db: psycopg.Connection) -> None:
    _charged(db)

    with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
        db.execute("TRUNCATE auction_ledger_outbox")
    with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
        db.execute("TRUNCATE auction_grants CASCADE")


def test_an_order_has_one_hold_and_one_release(db: psycopg.Connection) -> None:
    order_id = _order(db)
    instruction = (
        "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
        "VALUES (%s, %s, 1000000, %s)"
    )
    db.execute(instruction, ["hold", order_id, f"hold:{order_id}"])
    db.execute(instruction, ["release", order_id, f"release:{order_id}"])

    for kind in ("hold", "release"):
        with pytest.raises(errors.UniqueViolation) as refused, db.transaction():
            db.execute(instruction, [kind, order_id, uuid.uuid4().hex])
        assert refused.value.diag.constraint_name == "auction_ledger_outbox_one_hold_one_release"


@pytest.mark.parametrize("kind", ["hold", "release"])
@pytest.mark.parametrize(
    ("amount", "fee", "constraint"),
    [
        (-1, 0, "auction_ledger_outbox_amounts"),
        (5, 1, "auction_ledger_outbox_charge_splits_exactly"),
    ],
)
def test_a_hold_or_a_release_moves_no_negative_amount_and_carries_no_fee(
    db: psycopg.Connection, kind: str, amount: int, fee: int, constraint: str
) -> None:
    order_id = _order(db)

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(
            "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, fee_microdollars, "
            "idempotency_key) VALUES (%s, %s, %s, %s, %s)",
            [kind, order_id, amount, fee, uuid.uuid4().hex],
        )

    assert refused.value.diag.constraint_name == constraint


@pytest.mark.parametrize(
    ("kind", "with_grant", "provider", "constraint"),
    [
        ("refund", False, 0, "auction_ledger_outbox_kind"),
        ("charge", False, 0, "auction_ledger_outbox_charge_names_grant"),
        ("hold", True, 0, "auction_ledger_outbox_charge_names_grant"),
        ("hold", False, 5, "auction_ledger_outbox_charge_splits_exactly"),
        ("release", True, 0, "auction_ledger_outbox_charge_names_grant"),
        ("release", False, 5, "auction_ledger_outbox_charge_splits_exactly"),
    ],
)
def test_a_bad_ledger_instruction_is_refused(
    db: psycopg.Connection, kind: str, with_grant: bool, provider: int, constraint: str
) -> None:
    grant_id = _grant(db)

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(
            "INSERT INTO auction_ledger_outbox (kind, order_id, grant_id, amount_microdollars, "
            "provider_microdollars, idempotency_key) VALUES (%s, %s, %s, 5, %s, %s)",
            [kind, _order_of(db, grant_id), grant_id if with_grant else None, provider, uuid.uuid4().hex],
        )

    assert refused.value.diag.constraint_name == constraint


@pytest.mark.parametrize("column", ["kind", "order_id", "amount_microdollars", "idempotency_key"])
def test_a_ledger_instruction_always_says_what_it_moves_and_carries_its_key(
    db: psycopg.Connection, column: str
) -> None:
    """A charge with no amount would escape the amount its grant recorded, and
    instructions with no key could repeat."""
    grant_id, order_id = _settled_grant(db, 19)
    row: dict[str, object] = {
        "kind": "charge",
        "order_id": order_id,
        "grant_id": grant_id,
        "amount_microdollars": 19,
        "provider_microdollars": 19,
        "idempotency_key": uuid.uuid4().hex,
    } | {column: None}

    with pytest.raises(errors.NotNullViolation), db.transaction():
        db.execute(
            f"INSERT INTO auction_ledger_outbox ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",  # noqa: S608
            list(row.values()),
        )


def test_a_halt_reason_needs_a_halt(db: psycopg.Connection) -> None:
    with pytest.raises(errors.CheckViolation), db.transaction():
        db.execute("INSERT INTO auction_grades (grade, halted_reason) VALUES ('C', 'provider outage')")

    db.execute("INSERT INTO auction_grades (grade, halted, halted_reason) VALUES ('C', true, 'provider outage')")
    # A halt comes first; the reason can be written after.
    db.execute("INSERT INTO auction_grades (grade, halted) VALUES ('C-halted-first', true)")


def test_a_round_can_hold_its_grade_without_keeping_new_orders_out(db: psycopg.Connection) -> None:
    """A round locks its grade's row so that one matcher clears it at a time.
    FOR NO KEY UPDATE does that and lets a new order in: its foreign key only
    needs the row to keep its key. FOR UPDATE would make every new order and
    offer in the grade wait until the round was over."""
    dsn = os.environ["TR_CONFORMANCE_POSTGRES_DSN"]
    schema = db.execute("SELECT current_schema()").fetchone()
    assert schema is not None
    grade = f"locked-{uuid.uuid4().hex}"
    db.execute("INSERT INTO auction_grades (grade) VALUES (%s)", [grade])

    with psycopg.connect(dsn, autocommit=True) as matcher:
        matcher.execute(f'SET search_path TO "{schema[0]}"')
        db.execute("SET lock_timeout = '300ms'")
        try:
            with matcher.transaction():
                matcher.execute("SELECT 1 FROM auction_grades WHERE grade = %s FOR NO KEY UPDATE", [grade])
                _order(db, grade=grade)
                _offer(db, grade=grade)
                # A second matcher for the grade does have to wait.
                with pytest.raises(errors.LockNotAvailable), db.transaction():
                    db.execute("SELECT 1 FROM auction_grades WHERE grade = %s FOR NO KEY UPDATE", [grade])

            with matcher.transaction():
                matcher.execute("SELECT 1 FROM auction_grades WHERE grade = %s FOR UPDATE", [grade])
                with pytest.raises(errors.LockNotAvailable), db.transaction():
                    _order(db, grade=grade)
        finally:
            db.execute("RESET lock_timeout")


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE auction_events SET kind = 'rewritten'",
        "DELETE FROM auction_events",
        "TRUNCATE auction_events",
    ],
)
def test_the_audit_trail_cannot_be_changed(db: psycopg.Connection, change: str) -> None:
    db.execute("INSERT INTO auction_events (kind, grade, detail) VALUES ('order_accepted', 'B', '{\"n\": 1}')")
    before = db.execute("SELECT count(*) FROM auction_events").fetchone()

    with pytest.raises(errors.RestrictViolation, match="append-only"), db.transaction():
        db.execute(change)  # type: ignore[arg-type]

    assert db.execute("SELECT count(*) FROM auction_events").fetchone() == before


def test_ids_and_arrival_numbers_are_not_limited_to_32_bits(db: psycopg.Connection) -> None:
    """Arrivals, rounds, ledger instructions and events are numbered for the
    life of the exchange, and a busy one passes two billion of each."""
    beyond = 2**31
    db.execute("SELECT setval('auction_arrival_seq', %s)", [beyond])
    for table, column in (
        ("auction_clears", "clear_id"),
        ("auction_ledger_outbox", "outbox_id"),
        ("auction_events", "event_id"),
    ):
        db.execute("SELECT setval(pg_get_serial_sequence(%s, %s)::regclass, %s)", [table, column, beyond])

    grant_id = _grant(db)
    order_id = _order_of(db, grant_id)
    numbered = db.execute(
        "SELECT g.clear_id, o.sequence, f.sequence FROM auction_grants g "
        "JOIN auction_orders o USING (order_id) JOIN auction_offers f USING (offer_id) WHERE g.grant_id = %s",
        [grant_id],
    ).fetchone()
    assert numbered is not None
    outbox = db.execute(
        "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
        "VALUES ('hold', %s, 1000000, %s) RETURNING outbox_id",
        [order_id, f"hold:{order_id}"],
    ).fetchone()
    event = db.execute(
        "INSERT INTO auction_events (kind, grade, clear_id) VALUES ('round_cleared', 'B', %s) "
        "RETURNING event_id, clear_id",
        [numbered[0]],
    ).fetchone()
    assert outbox is not None and event is not None

    assert min(*numbered, *outbox, *event) > beyond


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE auction_book_identity SET book_id = '000000000000'",
        "DELETE FROM auction_book_identity",
        "TRUNCATE auction_book_identity",
    ],
)
def test_book_identity_cannot_be_changed_or_emptied(db: psycopg.Connection, change: str) -> None:
    before = db.execute("SELECT book_id FROM auction_book_identity").fetchall()
    assert len(before) == 1

    with pytest.raises(errors.RestrictViolation, match="cannot be changed"), db.transaction():
        db.execute(change)  # type: ignore[arg-type]

    assert db.execute("SELECT book_id FROM auction_book_identity").fetchall() == before


def test_book_identity_is_idempotent_constrained_and_distinct_per_schema(db: psycopg.Connection) -> None:
    rows = db.execute("SELECT singleton, book_id FROM auction_book_identity").fetchall()
    assert len(rows) == 1
    assert rows[0][0] is True
    first_id = rows[0][1]
    assert re.fullmatch(r"[0-9a-f]{12}", first_id)

    # Re-applying the schema keeps the single row and the same id.
    db.execute(SCHEMA)
    rows_after = db.execute("SELECT singleton, book_id FROM auction_book_identity").fetchall()
    assert rows_after == [(True, first_id)]

    # A second row (whether singleton=false or singleton=true) is refused.
    with pytest.raises(errors.CheckViolation) as bad_singleton, db.transaction():
        db.execute(
            "INSERT INTO auction_book_identity (singleton, book_id) VALUES (false, '0123456789ab')"
        )
    assert bad_singleton.value.diag.constraint_name == "auction_book_identity_singleton"

    with pytest.raises(errors.UniqueViolation), db.transaction():
        db.execute(
            "INSERT INTO auction_book_identity (singleton, book_id) VALUES (true, '0123456789ab')"
        )

    # A second schema gets a distinct id, and invalid book_id formats are refused.
    dsn = os.environ["TR_CONFORMANCE_POSTGRES_DSN"]
    other_schema = f"auction_identity_test_{uuid.uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as other:
        other.execute(f'CREATE SCHEMA "{other_schema}"')
        other.execute(f'SET search_path TO "{other_schema}"')
        try:
            other.execute(SCHEMA)
            other_row = other.execute("SELECT book_id FROM auction_book_identity").fetchone()
            assert other_row is not None
            assert re.fullmatch(r"[0-9a-f]{12}", other_row[0])
            assert other_row[0] != first_id
        finally:
            other.execute(f'DROP SCHEMA "{other_schema}" CASCADE')

    # The table's own CHECK refuses an id that is not 12 lowercase hex characters.
    # The one row cannot be replaced while its trigger is on, so the trigger is
    # switched off inside a transaction that is then rolled back.
    with db.transaction():
        db.execute(
            "ALTER TABLE auction_book_identity DISABLE TRIGGER auction_book_identity_immutable"
        )
        db.execute("DELETE FROM auction_book_identity")
        for bad_id in ("", "0123456789a", "0123456789abc", "0123456789AB", "0123456789ag"):
            with pytest.raises(errors.CheckViolation) as bad, db.transaction():
                db.execute("INSERT INTO auction_book_identity (book_id) VALUES (%s)", [bad_id])
            assert bad.value.diag.constraint_name == "auction_book_identity_book_id"
        db.execute("INSERT INTO auction_book_identity (book_id) VALUES ('0123456789ab')")
        assert db.execute("SELECT book_id FROM auction_book_identity").fetchall() == [
            ("0123456789ab",)
        ]
        raise psycopg.Rollback
    assert db.execute("SELECT singleton, book_id FROM auction_book_identity").fetchall() == [
        (True, first_id)
    ]


def test_auction_book_id_method_reads_identity_and_raises_not_found_when_missing(
    db: psycopg.Connection,
) -> None:
    dsn = os.environ["TR_CONFORMANCE_POSTGRES_DSN"]
    schema_name = f"auction_book_id_test_{uuid.uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema_name}"')
        pool = ConnectionPool(
            conninfo=dsn,
            kwargs={"options": f"-c search_path={schema_name}"},
            min_size=1,
            max_size=2,
            open=True,
        )
        try:
            book = AuctionBook(pool)
            book.apply_schema()
            first = book.book_id()
            assert re.fullmatch(r"[0-9a-f]{12}", first)
            book.apply_schema()
            assert book.book_id() == first
        finally:
            pool.close()
            admin.execute(f'DROP SCHEMA "{schema_name}" CASCADE')

    # Missing row raises NotFoundError.
    missing_schema = f"auction_book_id_missing_{uuid.uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{missing_schema}"')
        admin.execute(
            f'CREATE TABLE "{missing_schema}".auction_book_identity ('
            "singleton boolean PRIMARY KEY DEFAULT true, "
            "book_id text NOT NULL, "
            "created_at timestamptz NOT NULL DEFAULT now())"
        )
        pool = ConnectionPool(
            conninfo=dsn,
            kwargs={"options": f"-c search_path={missing_schema}"},
            min_size=1,
            max_size=2,
            open=True,
        )
        try:
            with pytest.raises(NotFoundError):
                AuctionBook(pool).book_id()
        finally:
            pool.close()
            admin.execute(f'DROP SCHEMA "{missing_schema}" CASCADE')


def test_overload_provider_account_and_account_reports_defaults_and_bounds(
    db: psycopg.Connection,
) -> None:
    offer_id = _offer(db)
    grant_id = _grant(db, offer_id=offer_id)

    default_report = db.execute(
        "INSERT INTO auction_overload_reports (offer_id, grant_id, gateway_id, status_code, counted) "
        "VALUES (%s, %s, 'gw-1', 503, true) RETURNING provider_account",
        [offer_id, grant_id],
    ).fetchone()
    assert default_report == (False,)

    flagged_report = db.execute(
        "INSERT INTO auction_overload_reports "
        "(offer_id, grant_id, gateway_id, status_code, counted, provider_account) "
        "VALUES (%s, %s, 'gw-1', 400, true, true) RETURNING provider_account",
        [offer_id, grant_id],
    ).fetchone()
    assert flagged_report == (True,)

    with pytest.raises(errors.NotNullViolation), db.transaction():
        db.execute(
            "INSERT INTO auction_overload_reports "
            "(offer_id, grant_id, gateway_id, status_code, counted, provider_account) "
            "VALUES (%s, %s, 'gw-1', 400, false, NULL)",
            [offer_id, grant_id],
        )

    default_pause = db.execute(
        "INSERT INTO auction_overload_pauses "
        "(offer_id, resume_event_id, report_count, window_seconds, status_codes, last_status_code) "
        "VALUES (%s, 0, 3, 300, '503', 503) RETURNING account_reports",
        [offer_id],
    ).fetchone()
    assert default_pause == (0,)

    for resume_id, count in ((1, 0), (2, 1), (3, 3)):
        stored = db.execute(
            "INSERT INTO auction_overload_pauses "
            "(offer_id, resume_event_id, report_count, account_reports, window_seconds, "
            "status_codes, last_status_code) "
            "VALUES (%s, %s, 3, %s, 300, '400, 503', 400) RETURNING account_reports",
            [offer_id, resume_id, count],
        ).fetchone()
        assert stored == (count,)

    for bad_count in (-1, 4):
        with pytest.raises(errors.CheckViolation) as refused, db.transaction():
            db.execute(
                "INSERT INTO auction_overload_pauses "
                "(offer_id, resume_event_id, report_count, account_reports, window_seconds, "
                "status_codes, last_status_code) "
                "VALUES (%s, 10, 3, %s, 300, '400', 400)",
                [offer_id, bad_count],
            )
        assert refused.value.diag.constraint_name == "auction_overload_pauses_counts"

    with pytest.raises(errors.NotNullViolation), db.transaction():
        db.execute(
            "INSERT INTO auction_overload_pauses "
            "(offer_id, resume_event_id, report_count, account_reports, window_seconds, "
            "status_codes, last_status_code) "
            "VALUES (%s, 11, 3, NULL, 300, '400', 400)",
            [offer_id],
        )


def _fence(db: psycopg.Connection) -> list[tuple[object, ...]]:
    return db.execute(
        "SELECT singleton, mark, verified_at, stopped_at, stop_reason, stop_ledger_mark FROM auction_fence"
    ).fetchall()


def test_a_new_book_has_one_fence_row_which_applying_the_file_again_leaves_alone() -> None:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to check the schema against PostgreSQL")
    schema = f"auction_fence_test_{uuid.uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        try:
            conn.execute(SCHEMA)
            assert _fence(conn) == [(True, 0, None, None, "", None)]

            conn.execute(
                "UPDATE auction_fence SET mark = 7, stopped_at = '2030-01-01T00:00:00Z', "
                "stop_reason = 'restored', stop_ledger_mark = 9"
            )
            stopped = _fence(conn)
            conn.execute(SCHEMA)

            assert _fence(conn) == stopped
        finally:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE auction_fence SET mark = mark - 1",
        "UPDATE auction_fence SET mark = 0, verified_at = now()",
        "DELETE FROM auction_fence",
        "DELETE FROM auction_fence WHERE false",
        "TRUNCATE auction_fence",
    ],
)
def test_the_fence_row_stays_and_its_mark_never_goes_down(db: psycopg.Connection, change: str) -> None:
    db.execute("UPDATE auction_fence SET mark = GREATEST(mark, 5)")
    before = _fence(db)

    with pytest.raises(errors.RestrictViolation, match="never goes down"), db.transaction():
        db.execute(change)  # type: ignore[arg-type]

    assert _fence(db) == before


def test_the_fence_mark_may_rise_and_may_stay(db: psycopg.Connection) -> None:
    start = db.execute("SELECT mark FROM auction_fence").fetchone()
    assert start is not None
    db.execute("UPDATE auction_fence SET mark = mark + 1")
    db.execute("UPDATE auction_fence SET mark = mark")

    assert db.execute("SELECT mark FROM auction_fence").fetchone() == (start[0] + 1,)


@pytest.mark.parametrize(
    ("stopped_at", "stop_reason", "stop_ledger_mark", "constraint"),
    [
        (None, "restored", None, "auction_fence_stop_is_whole"),
        (None, "", 3, "auction_fence_stop_is_whole"),
        (None, "operator", 3, "auction_fence_stop_is_whole"),
        ("2030-01-01T00:00:00Z", "", 3, "auction_fence_stop_is_whole"),
        ("2030-01-01T00:00:00Z", "restored", None, "auction_fence_stop_is_whole"),
        ("2030-01-01T00:00:00Z", "", None, "auction_fence_stop_is_whole"),
        ("2030-01-01T00:00:00Z", "halted", 3, "auction_fence_stop_reason"),
    ],
)
def test_a_stop_is_recorded_whole_or_not_at_all(
    db: psycopg.Connection,
    stopped_at: str | None,
    stop_reason: str,
    stop_ledger_mark: int | None,
    constraint: str,
) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(
            "UPDATE auction_fence SET stopped_at = %s, stop_reason = %s, stop_ledger_mark = %s",
            [stopped_at, stop_reason, stop_ledger_mark],
        )

    assert refused.value.diag.constraint_name == constraint


@pytest.mark.parametrize("reason", ["restored", "operator"])
def test_a_whole_stop_and_its_clearing_are_stored(db: psycopg.Connection, reason: str) -> None:
    db.execute(
        "UPDATE auction_fence SET stopped_at = now(), stop_reason = %s, stop_ledger_mark = 3",
        [reason],
    )
    assert db.execute("SELECT stop_reason, stop_ledger_mark FROM auction_fence").fetchone() == (reason, 3)

    db.execute("UPDATE auction_fence SET stopped_at = NULL, stop_reason = '', stop_ledger_mark = NULL")
    assert db.execute("SELECT stopped_at, stop_reason, stop_ledger_mark FROM auction_fence").fetchone() == (
        None,
        "",
        None,
    )


@pytest.mark.parametrize(
    ("insert", "constraint"),
    [
        ("INSERT INTO auction_fence (singleton) VALUES (false)", "auction_fence_singleton"),
        ("INSERT INTO auction_fence (mark) VALUES (-1)", "auction_fence_mark"),
    ],
)
def test_a_second_fence_row_or_a_negative_mark_is_refused(
    db: psycopg.Connection, insert: str, constraint: str
) -> None:
    before = _fence(db)

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(insert)  # type: ignore[arg-type]
    assert refused.value.diag.constraint_name == constraint

    with pytest.raises(errors.UniqueViolation), db.transaction():
        db.execute("INSERT INTO auction_fence (singleton) VALUES (true)")

    assert _fence(db) == before
