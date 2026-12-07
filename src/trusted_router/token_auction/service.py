"""Service wiring for the token auction ("Pool").

Builds the exchange database connection pools (one for ``AuctionBook`` and a
separate one for ``AuctionLedgerWorker`` advisory locks), resolves grade index
levels, runs the once-a-minute market tick, and provides a process-wide lazy
singleton via ``get_auction_service``.

Schema application is never automatic: only ``AuctionService.apply_schema``
calls ``AuctionBook.apply_schema``, invoked explicitly by ``schema_cli``.
"""

from __future__ import annotations

import logging
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Protocol

import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool

from trusted_router.config import (
    Settings,
    validate_auction_ca_pem,
    validate_auction_database_schema,
)
from trusted_router.content import token_index
from trusted_router.storage_postgres import (
    _IamTokenConnectionPool,  # Reused from storage_postgres for per-connection IAM password refresh.
)
from trusted_router.token_auction import GRADE_INDEX_CODES
from trusted_router.token_auction.book import (
    DEFAULT_LAPSE_LIMIT,
    AuctionBook,
    ConflictError,
)
from trusted_router.token_auction.ledger import (
    AuctionLedgerWorker,
    CreditStore,
    StoreAuctionLedger,
)
from trusted_router.token_auction.pricing import MAX_INDEX_LEVEL

logger = logging.getLogger(__name__)

GCP_SQL_LOGIN_SCOPE = "https://www.googleapis.com/auth/sqlservice.login"
_GCP_IAM_REFRESH_MARGIN = timedelta(minutes=5)
_MICRODOLLARS_PER_DOLLAR = Decimal(1_000_000)
_WHOLE_MICRODOLLAR = Decimal("1")
_MAX_INDEX_DECIMAL = Decimal(MAX_INDEX_LEVEL)
DEFAULT_DRAIN_LIMIT = 100

__all__ = [
    "AuctionDrainWorker",
    "AuctionService",
    "AuctionUnavailable",
    "DEFAULT_DRAIN_LIMIT",
    "DrainPassReport",
    "GCP_SQL_LOGIN_SCOPE",
    "GRADE_INDEX_CODES",
    "GradeRoundReport",
    "LedgerDrainReport",
    "RoundOutcome",
    "SchemaApplyReport",
    "SweepReport",
    "TickReport",
    "build_auction_service",
    "get_auction_service",
    "reset_auction_service_for_tests",
]


class AuctionUnavailable(Exception):
    """Raised when the token auction feature is disabled or not configured."""


class DrainPassReport(Protocol):
    """Result shape returned by one ``AuctionDrainWorker.drain`` call."""

    @property
    def applied(self) -> int: ...

    @property
    def refused(self) -> int: ...

    @property
    def skipped(self) -> int: ...

    @property
    def failed(self) -> int: ...

    @property
    def next_after_outbox_id(self) -> int | None: ...


class AuctionDrainWorker(Protocol):
    """Cursor-based ledger outbox drain contract consumed by ``AuctionService.tick``."""

    def drain(
        self,
        *,
        limit: int = 100,
        after_outbox_id: int = 0,
    ) -> DrainPassReport: ...


class RoundOutcome(StrEnum):
    """Per-grade outcome recorded by ``AuctionService.tick``."""

    CLEARED = "cleared"
    NO_TRADE = "no_trade"
    HALTED = "halted"
    REFUSED = "refused"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class GradeRoundReport:
    """Identity-free summary of one grade's round in a tick."""

    grade: str
    outcome: RoundOutcome
    index_level: int | None
    price: int | None
    volume: int
    grants: int
    expired_orders: int
    self_match_blocked: int
    refused_reason: str | None
    error_type: str | None
    duration_ms: int


@dataclass(frozen=True, slots=True)
class SweepReport:
    """Identity-free summary of the grant-lapse sweep in a tick."""

    lapsed_grants: int
    calls: int
    more_remain: bool
    budget_exhausted: bool
    error_type: str | None
    duration_ms: int


@dataclass(frozen=True, slots=True)
class LedgerDrainReport:
    """Identity-free summary of the ledger outbox drain in a tick."""

    applied: int
    refused: int
    skipped: int
    failed: int
    calls: int
    reached_end: bool
    budget_exhausted: bool
    error_type: str | None
    duration_ms: int


@dataclass(frozen=True, slots=True)
class SchemaApplyReport:
    """Result of ``AuctionService.apply_schema``."""

    schema: str
    schema_created: bool
    added_grades: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TickReport:
    """Frozen, identity-free summary of one ``AuctionService.tick`` pass."""

    rounds: tuple[GradeRoundReport, ...]
    sweep: SweepReport
    ledger: LedgerDrainReport
    error_count: int
    rounds_duration_ms: int
    duration_ms: int

    @property
    def has_errors(self) -> bool:
        return self.error_count > 0

    @property
    def all_failed(self) -> bool:
        if self.error_count == 0:
            return False
        any_round_ok = any(r.outcome is not RoundOutcome.ERROR for r in self.rounds)
        sweep_ok = self.sweep.error_type is None and not (
            self.sweep.calls == 0 and self.sweep.budget_exhausted
        )
        ledger_ok = self.ledger.error_type is None and not (
            self.ledger.calls == 0 and self.ledger.budget_exhausted
        )
        return not (any_round_ok or sweep_ok or ledger_ok)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rounds": [
                {
                    "grade": r.grade,
                    "outcome": r.outcome.value,
                    "index_level": r.index_level,
                    "price": r.price,
                    "volume": r.volume,
                    "grants": r.grants,
                    "expired_orders": r.expired_orders,
                    "self_match_blocked": r.self_match_blocked,
                    "refused_reason": r.refused_reason,
                    "error_type": r.error_type,
                    "duration_ms": r.duration_ms,
                }
                for r in self.rounds
            ],
            "rounds_duration_ms": self.rounds_duration_ms,
            "sweep": {
                "lapsed_grants": self.sweep.lapsed_grants,
                "calls": self.sweep.calls,
                "more_remain": self.sweep.more_remain,
                "budget_exhausted": self.sweep.budget_exhausted,
                "error_type": self.sweep.error_type,
                "duration_ms": self.sweep.duration_ms,
            },
            "ledger": {
                "applied": self.ledger.applied,
                "refused": self.ledger.refused,
                "skipped": self.ledger.skipped,
                "failed": self.ledger.failed,
                "calls": self.ledger.calls,
                "reached_end": self.ledger.reached_end,
                "budget_exhausted": self.ledger.budget_exhausted,
                "error_type": self.ledger.error_type,
                "duration_ms": self.ledger.duration_ms,
            },
            "error_count": self.error_count,
            "duration_ms": self.duration_ms,
        }


def _elapsed_ms(start: float, end: float) -> int:
    return int(round(max(0.0, end - start) * 1000))


def _make_connection_configurer(schema: str) -> Callable[[psycopg.Connection[Any]], None]:
    """Build a pool configure callback setting UTC timezone and dedicated search_path."""
    validated = validate_auction_database_schema(schema)
    set_search_path = sql.SQL("SET search_path = {}").format(sql.Identifier(validated))

    def _configure_connection(conn: psycopg.Connection[Any]) -> None:
        """Configure each physical PostgreSQL session to use UTC and the exchange schema."""
        with conn.transaction():
            conn.execute("SET TIME ZONE 'UTC'")
            conn.execute(set_search_path)

    return _configure_connection


def _gcp_iam_token_provider(
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> Callable[[], str]:
    """Return a thread-safe callable producing a GCP Cloud SQL IAM access token.

    Loads ADC lazily on first call with ``GCP_SQL_LOGIN_SCOPE`` and refreshes
    whenever the token is missing or within five minutes of expiry.
    """
    lock = threading.Lock()
    credentials: Any = None
    clock = now_fn or (lambda: datetime.now(UTC))

    def _get_token() -> str:
        nonlocal credentials
        with lock:
            if credentials is None:
                try:
                    import google.auth
                except ImportError as exc:
                    raise RuntimeError(
                        "google-auth is required for TR_AUCTION_DATABASE_AUTH=gcp-iam"
                    ) from exc
                credentials, _ = google.auth.default(scopes=[GCP_SQL_LOGIN_SCOPE])

            expiry = getattr(credentials, "expiry", None)
            needs_refresh = not getattr(credentials, "token", None)
            if not needs_refresh and isinstance(expiry, datetime):
                expiry_utc = (
                    expiry.replace(tzinfo=UTC)
                    if expiry.tzinfo is None
                    else expiry.astimezone(UTC)
                )
                if expiry_utc - clock() <= _GCP_IAM_REFRESH_MARGIN:
                    needs_refresh = True

            if needs_refresh:
                from google.auth.transport.requests import Request

                credentials.refresh(Request())

            token = getattr(credentials, "token", None)
            if not isinstance(token, str) or not token:
                raise RuntimeError("Google ADC did not return an access token")
            return token

    return _get_token


def _write_ca_pem_tempfile(ca_pem: str) -> str:
    """Write validated CA PEM certificates to a private (0600) temporary file."""
    normalized = validate_auction_ca_pem(ca_pem)
    fd, path = tempfile.mkstemp(prefix="tr-auction-ca-", suffix=".pem")
    fd_owned = True
    try:
        os.fchmod(fd, 0o600)
        fd_owned = False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(normalized)
    except BaseException:
        if fd_owned:
            os.close(fd)
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _make_pool(
    *,
    dsn: str,
    auth: str,
    schema: str,
    max_size: int,
    name: str,
    token_provider: Callable[[], str] | None,
    ca_cert_path: str | None = None,
) -> ConnectionPool[Any]:
    configure = _make_connection_configurer(schema)
    conn_kwargs: dict[str, Any] | None = (
        {"sslrootcert": ca_cert_path} if ca_cert_path is not None else None
    )
    if auth == "password":
        return ConnectionPool(
            conninfo=dsn,
            kwargs=conn_kwargs,
            min_size=1,
            max_size=max_size,
            open=False,
            configure=configure,
            name=name,
        )
    if auth == "gcp-iam":
        provider = token_provider or _gcp_iam_token_provider()
        return _IamTokenConnectionPool(
            conninfo=dsn,
            token_provider=provider,
            kwargs=conn_kwargs,
            min_size=1,
            max_size=max_size,
            open=False,
            configure=configure,
            name=name,
        )
    raise ValueError(f"unsupported TR_AUCTION_DATABASE_AUTH: {auth!r}")


class AuctionService:
    """Owns the exchange book, ledger worker, pools, and market tick."""

    def __init__(
        self,
        *,
        book: AuctionBook,
        worker: AuctionDrainWorker,
        fee_bps: int,
        grades: tuple[str, ...],
        schema: str = "auction",
        index_max_age_days: int = 7,
        offered_grant_max_age_seconds: int = 180,
        round_min_interval_seconds: int = 45,
        book_pool: ConnectionPool[Any] | None = None,
        lock_pool: ConnectionPool[Any] | None = None,
        ca_cert_path: str | None = None,
    ) -> None:
        self._book = book
        self._worker = worker
        self.fee_bps = fee_bps
        self.grades = tuple(grades)
        self.schema = validate_auction_database_schema(schema)
        self._index_max_age_days = index_max_age_days
        self._offered_grant_max_age_seconds = offered_grant_max_age_seconds
        self._round_min_interval_seconds = round_min_interval_seconds
        self._book_pool = book_pool
        self._lock_pool = lock_pool
        self._ca_cert_path = ca_cert_path
        self._pool_lock = threading.Lock()
        self._closed = False

    def _require_not_closed(self) -> None:
        with self._pool_lock:
            if self._closed:
                raise AuctionUnavailable("token auction service is closed")

    def _ensure_pool_open(self, pool: ConnectionPool[Any] | None) -> None:
        with self._pool_lock:
            if self._closed:
                raise AuctionUnavailable("token auction service is closed")
            if pool is not None and pool.closed:
                pool.open()

    @property
    def book(self) -> AuctionBook:
        self._require_not_closed()
        return self._book

    @property
    def worker(self) -> AuctionDrainWorker:
        self._require_not_closed()
        return self._worker

    def open(self) -> None:
        """Open both exchange connection pools. Idempotent; raises if closed."""
        with self._pool_lock:
            if self._closed:
                raise AuctionUnavailable("token auction service is closed")
            for pool in (self._book_pool, self._lock_pool):
                if pool is not None and pool.closed:
                    pool.open()

    def index_level(self, grade: str, today: date | None = None) -> int | None:
        """Return ``grade``'s index level in microdollars per billion tokens, or None.

        Logs one WARNING with the reason whenever None is returned.
        """
        self._require_not_closed()
        code = GRADE_INDEX_CODES.get(grade)
        if code is None:
            logger.warning("auction_index.unavailable grade=%s reason=unknown_grade", grade)
            return None

        as_of_raw = getattr(token_index, "AS_OF_ISO", None)
        if not isinstance(as_of_raw, str):
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=invalid_as_of",
                grade,
                code,
            )
            return None
        try:
            as_of = date.fromisoformat(as_of_raw)
        except ValueError:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=invalid_as_of",
                grade,
                code,
            )
            return None
        if as_of.isoformat() != as_of_raw:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=invalid_as_of",
                grade,
                code,
            )
            return None

        current_day = datetime.now(UTC).date() if today is None else today
        age_days = (current_day - as_of).days
        if age_days > self._index_max_age_days:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=stale_index "
                "as_of=%s age_days=%d max_age_days=%d",
                grade,
                code,
                as_of_raw,
                age_days,
                self._index_max_age_days,
            )
            return None

        quotes = getattr(token_index, "QUOTES", None)
        if not isinstance(quotes, Mapping):
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=missing_quotes",
                grade,
                code,
            )
            return None

        entry = quotes.get(code)
        if not isinstance(entry, Mapping) or "value" not in entry:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=missing_quote",
                grade,
                code,
            )
            return None

        raw_value = entry["value"]
        if raw_value is None:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=missing_value",
                grade,
                code,
            )
            return None
        if isinstance(raw_value, bool):
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=bool_value",
                grade,
                code,
            )
            return None
        if not isinstance(raw_value, (int, float)):
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=not_a_number",
                grade,
                code,
            )
            return None
        if not math.isfinite(raw_value):
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=not_finite",
                grade,
                code,
            )
            return None

        try:
            scaled = Decimal(str(raw_value)) * _MICRODOLLARS_PER_DOLLAR
        except InvalidOperation:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=invalid_decimal",
                grade,
                code,
            )
            return None
        if scaled < 0 or scaled > _MAX_INDEX_DECIMAL + _WHOLE_MICRODOLLAR:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=out_of_range",
                grade,
                code,
            )
            return None
        try:
            level = int(scaled.quantize(_WHOLE_MICRODOLLAR, rounding=ROUND_HALF_UP))
        except InvalidOperation:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=out_of_range",
                grade,
                code,
            )
            return None
        if not 1 <= level <= MAX_INDEX_LEVEL:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=out_of_range",
                grade,
                code,
            )
            return None
        return level

    def _ensure_schema_exists(self) -> bool:
        """Create the configured exchange schema only when it is missing.

        Looks the schema up in ``pg_catalog.pg_namespace`` before issuing
        ``CREATE SCHEMA`` (never ``CREATE SCHEMA IF NOT EXISTS``), because
        PostgreSQL checks ``CREATE ON DATABASE`` before checking whether the
        schema already exists.
        """
        if self._book_pool is None:
            return False
        create_stmt = sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema))
        with self._book_pool.connection() as conn:
            with conn.transaction():
                row = conn.execute(
                    "SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s",
                    [self.schema],
                ).fetchone()
            if row is not None:
                return False
            try:
                with conn.transaction():
                    conn.execute(create_stmt)
                return True
            except psycopg.errors.DuplicateSchema:
                return False
            except psycopg.errors.InsufficientPrivilege as exc:
                raise PermissionError(
                    f"exchange schema {self.schema!r} does not exist and this database "
                    "login cannot create schemas; a person must lend the login the right "
                    "to create a schema once (GRANT CREATE ON DATABASE) and revoke it "
                    "afterwards"
                ) from exc

    def apply_schema(self) -> SchemaApplyReport:
        """Ensure the exchange schema exists, apply ``schema.sql``, and seed grades."""
        self._ensure_pool_open(self._book_pool)
        schema_created = self._ensure_schema_exists()
        self._book.apply_schema()
        added: list[str] = []
        for grade in self.grades:
            if self._book.get_grade(grade) is None:
                try:
                    self._book.add_grade(grade)
                except ConflictError:
                    continue
                added.append(grade)
        return SchemaApplyReport(
            schema=self.schema,
            schema_created=schema_created,
            added_grades=tuple(added),
        )

    def tick(
        self,
        *,
        budget_seconds: float = 40.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> TickReport:
        """Run one isolated market pass: rounds per grade, grant sweep, ledger drain.

        Raises ``AuctionUnavailable`` if the service has been closed. Otherwise
        never raises an ``Exception`` to its caller: failures are logged with
        tracebacks, counted in the returned ``TickReport``, and do not prevent
        later parts from running.
        """
        self._ensure_pool_open(self._book_pool)
        tick_start = clock()
        error_count = 0

        # Part (a): rounds for each configured grade in configured order.
        # Rounds are never skipped for budget.
        rounds_start = clock()
        round_reports: list[GradeRoundReport] = []
        for grade in self.grades:
            round_report = self._run_grade_round(grade, clock=clock)
            if round_report.outcome is RoundOutcome.ERROR:
                error_count += 1
            round_reports.append(round_report)
        rounds_duration_ms = _elapsed_ms(rounds_start, clock())

        # Part (b): grant-lapse sweep, repeated while has_more until budget spent.
        sweep_report = self._run_sweep(
            tick_start=tick_start,
            budget_seconds=budget_seconds,
            clock=clock,
        )
        if sweep_report.error_type is not None:
            error_count += 1

        # Part (c): cursor-based ledger outbox drain until end or budget spent.
        ledger_report = self._run_ledger_drain(
            tick_start=tick_start,
            budget_seconds=budget_seconds,
            clock=clock,
        )
        if ledger_report.error_type is not None:
            error_count += 1

        return TickReport(
            rounds=tuple(round_reports),
            sweep=sweep_report,
            ledger=ledger_report,
            error_count=error_count,
            rounds_duration_ms=rounds_duration_ms,
            duration_ms=_elapsed_ms(tick_start, clock()),
        )

    def _run_grade_round(
        self,
        grade: str,
        *,
        clock: Callable[[], float],
    ) -> GradeRoundReport:
        start = clock()
        idx_level: int | None = None
        try:
            idx_level = self.index_level(grade)
            result = self._book.run_round(
                grade,
                index_level=idx_level,
                min_interval_seconds=self._round_min_interval_seconds,
            )
        except ConflictError as exc:
            logger.warning("auction_tick.round_refused grade=%s reason=%s", grade, exc)
            return GradeRoundReport(
                grade=grade,
                outcome=RoundOutcome.REFUSED,
                index_level=idx_level,
                price=None,
                volume=0,
                grants=0,
                expired_orders=0,
                self_match_blocked=0,
                refused_reason=str(exc),
                error_type=None,
                duration_ms=_elapsed_ms(start, clock()),
            )
        except Exception as exc:
            logger.exception("auction_tick.round_error grade=%s", grade)
            return GradeRoundReport(
                grade=grade,
                outcome=RoundOutcome.ERROR,
                index_level=idx_level,
                price=None,
                volume=0,
                grants=0,
                expired_orders=0,
                self_match_blocked=0,
                refused_reason=None,
                error_type=type(exc).__name__,
                duration_ms=_elapsed_ms(start, clock()),
            )

        duration_ms = _elapsed_ms(start, clock())
        expired_count = len(result.expired_order_ids)
        blocked_count = len(result.self_match_blocked)
        if result.halted:
            return GradeRoundReport(
                grade=grade,
                outcome=RoundOutcome.HALTED,
                index_level=idx_level,
                price=None,
                volume=0,
                grants=0,
                expired_orders=expired_count,
                self_match_blocked=blocked_count,
                refused_reason=None,
                error_type=None,
                duration_ms=duration_ms,
            )
        if result.refused:
            return GradeRoundReport(
                grade=grade,
                outcome=RoundOutcome.REFUSED,
                index_level=idx_level,
                price=None,
                volume=0,
                grants=0,
                expired_orders=expired_count,
                self_match_blocked=blocked_count,
                refused_reason=result.refused_reason,
                error_type=None,
                duration_ms=duration_ms,
            )
        if result.round is None:
            logger.error("auction_tick.round_missing grade=%s", grade)
            return GradeRoundReport(
                grade=grade,
                outcome=RoundOutcome.ERROR,
                index_level=idx_level,
                price=None,
                volume=0,
                grants=0,
                expired_orders=expired_count,
                self_match_blocked=blocked_count,
                refused_reason=None,
                error_type="RuntimeError",
                duration_ms=duration_ms,
            )
        if result.round.price is not None:
            return GradeRoundReport(
                grade=grade,
                outcome=RoundOutcome.CLEARED,
                index_level=idx_level,
                price=result.round.price,
                volume=result.round.volume,
                grants=len(result.grants),
                expired_orders=expired_count,
                self_match_blocked=blocked_count,
                refused_reason=None,
                error_type=None,
                duration_ms=duration_ms,
            )
        return GradeRoundReport(
            grade=grade,
            outcome=RoundOutcome.NO_TRADE,
            index_level=idx_level,
            price=None,
            volume=0,
            grants=0,
            expired_orders=expired_count,
            self_match_blocked=blocked_count,
            refused_reason=None,
            error_type=None,
            duration_ms=duration_ms,
        )

    def _run_sweep(
        self,
        *,
        tick_start: float,
        budget_seconds: float,
        clock: Callable[[], float],
    ) -> SweepReport:
        start = clock()
        lapsed = 0
        calls = 0
        more_remain = False
        budget_exhausted = False
        error_type: str | None = None
        try:
            while True:
                if clock() - tick_start >= budget_seconds:
                    budget_exhausted = True
                    break
                result = self._book.lapse_grants(
                    offered_max_age_seconds=self._offered_grant_max_age_seconds,
                    limit=DEFAULT_LAPSE_LIMIT,
                )
                calls += 1
                lapsed += len(result.grants)
                more_remain = result.has_more
                if not result.has_more:
                    break
        except Exception as exc:
            logger.exception("auction_tick.sweep_error")
            error_type = type(exc).__name__
        return SweepReport(
            lapsed_grants=lapsed,
            calls=calls,
            more_remain=more_remain,
            budget_exhausted=budget_exhausted,
            error_type=error_type,
            duration_ms=_elapsed_ms(start, clock()),
        )

    def _run_ledger_drain(
        self,
        *,
        tick_start: float,
        budget_seconds: float,
        clock: Callable[[], float],
    ) -> LedgerDrainReport:
        start = clock()
        applied = 0
        refused = 0
        skipped = 0
        failed = 0
        calls = 0
        reached_end = False
        budget_exhausted = False
        error_type: str | None = None
        cursor = 0
        try:
            while True:
                if clock() - tick_start >= budget_seconds:
                    budget_exhausted = True
                    break
                self._ensure_pool_open(self._lock_pool)
                pass_report = self._worker.drain(
                    limit=DEFAULT_DRAIN_LIMIT,
                    after_outbox_id=cursor,
                )
                calls += 1
                applied += pass_report.applied
                refused += pass_report.refused
                skipped += pass_report.skipped
                failed += pass_report.failed
                next_cursor = pass_report.next_after_outbox_id
                if next_cursor is None:
                    reached_end = True
                    break
                if next_cursor <= cursor:
                    raise RuntimeError(
                        f"worker drain cursor did not advance: {cursor} -> {next_cursor}"
                    )
                cursor = next_cursor
        except Exception as exc:
            logger.exception("auction_tick.ledger_error")
            error_type = type(exc).__name__
        return LedgerDrainReport(
            applied=applied,
            refused=refused,
            skipped=skipped,
            failed=failed,
            calls=calls,
            reached_end=reached_end,
            budget_exhausted=budget_exhausted,
            error_type=error_type,
            duration_ms=_elapsed_ms(start, clock()),
        )

    def close(self) -> None:
        """Close both exchange connection pools and remove any CA temp file. Idempotent."""
        with self._pool_lock:
            if self._closed:
                return
            self._closed = True
            ca_path = self._ca_cert_path
            self._ca_cert_path = None
            pools = (self._book_pool, self._lock_pool)
        first_error: Exception | None = None
        try:
            for pool in pools:
                if pool is None or pool.closed:
                    continue
                try:
                    pool.close()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
                    logger.warning(
                        "auction_service.pool_close_error error_type=%s",
                        type(exc).__name__,
                    )
        finally:
            if ca_path is not None:
                try:
                    os.unlink(ca_path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    if first_error is None:
                        first_error = exc
                    logger.warning(
                        "auction_service.ca_file_remove_error error_type=%s",
                        type(exc).__name__,
                    )
        if first_error is not None:
            raise first_error


def build_auction_service(
    settings: Settings,
    *,
    store: CreditStore,
    token_provider: Callable[[], str] | None = None,
) -> AuctionService:
    """Construct an ``AuctionService`` with two separate lazy-opening pools."""
    if not settings.auction_enabled:
        raise AuctionUnavailable("token auction is disabled")
    dsn = (settings.auction_database_url or "").strip()
    if not dsn:
        raise AuctionUnavailable("TR_AUCTION_DATABASE_URL is not configured")

    shared_token_provider = (
        token_provider
        if token_provider is not None
        else (_gcp_iam_token_provider() if settings.auction_database_auth == "gcp-iam" else None)
    )
    schema = validate_auction_database_schema(settings.auction_database_schema)
    ca_pem = (settings.auction_database_ca_pem or "").strip()
    ca_cert_path = _write_ca_pem_tempfile(ca_pem) if ca_pem else None
    try:
        book_pool = _make_pool(
            dsn=dsn,
            auth=settings.auction_database_auth,
            schema=schema,
            max_size=settings.auction_pool_max_size,
            name="auction-book",
            token_provider=shared_token_provider,
            ca_cert_path=ca_cert_path,
        )
        lock_pool = _make_pool(
            dsn=dsn,
            auth=settings.auction_database_auth,
            schema=schema,
            max_size=settings.auction_lock_pool_max_size,
            name="auction-lock",
            token_provider=shared_token_provider,
            ca_cert_path=ca_cert_path,
        )
        book = AuctionBook(book_pool)
        worker = AuctionLedgerWorker(book, lock_pool, StoreAuctionLedger(store))
        return AuctionService(
            book=book,
            worker=worker,
            fee_bps=settings.auction_fee_bps,
            grades=settings.auction_grade_list,
            schema=schema,
            index_max_age_days=settings.auction_index_max_age_days,
            offered_grant_max_age_seconds=settings.auction_offered_grant_max_age_seconds,
            round_min_interval_seconds=settings.auction_round_min_interval_seconds,
            book_pool=book_pool,
            lock_pool=lock_pool,
            ca_cert_path=ca_cert_path,
        )
    except BaseException:
        if ca_cert_path is not None:
            try:
                os.unlink(ca_cert_path)
            except OSError:
                pass
        raise


_SERVICE_LOCK = threading.Lock()
_SERVICE_INSTANCE: AuctionService | None = None


def get_auction_service(settings: Settings) -> AuctionService:
    """Return the process-wide ``AuctionService``, building it on first call."""
    if not settings.auction_enabled:
        raise AuctionUnavailable("token auction is disabled")
    global _SERVICE_INSTANCE
    with _SERVICE_LOCK:
        if _SERVICE_INSTANCE is None:
            from trusted_router.storage import STORE

            _SERVICE_INSTANCE = build_auction_service(settings, store=STORE)
        return _SERVICE_INSTANCE


def reset_auction_service_for_tests() -> None:
    """Close and clear the cached process-wide ``AuctionService`` for tests."""
    global _SERVICE_INSTANCE
    with _SERVICE_LOCK:
        instance = _SERVICE_INSTANCE
        _SERVICE_INSTANCE = None
    if instance is not None:
        instance.close()
