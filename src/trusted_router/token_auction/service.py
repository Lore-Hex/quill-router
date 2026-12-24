"""Service wiring for the token auction ("Pool").

Builds the exchange database connection pool for ``AuctionBook``, resolves
grade index levels, runs the once-a-minute market tick, and provides a
process-wide lazy singleton via ``get_auction_service``.

Schema application is never automatic: only ``AuctionService.apply_schema``
calls ``AuctionBook.apply_schema``, invoked explicitly by ``schema_cli``.

Log rule: what this package guarantees about log lines and reports, and where
the guarantee ends.

1. The exchange's own code never logs or reports exception text. Its lines
   carry fixed event names, fixed reason codes, an exception's type name and
   a code location.
2. A failed connection attempt and a failed checkout check are replaced by
   ``AuctionPoolConnectionError`` (fixed text and the original type name, no
   cause, no context) before the connection pool logs them.
3. The round job logs a heartbeat that could not be written as a fixed event
   with the type name and a code location.
4. What the database driver itself logs while it discards a connection that
   is already broken (a rollback or a close that fails on a dead connection,
   for example) is the driver's text and is not sanitized. It can contain
   the driver's and the server's error text for an established connection. It
   does not contain a password, a token or a connection string.
5. The budget-alert check run after a hold booked to a key
   (``_budget_alerts``) is the control plane's own, the one an ordinary
   request's settle runs (``services.budget_alerts``). What it logs about its
   own failures (a mail that could not be sent, a follow-up it could not
   write) it logs as it does there, traceback included. Only a failure that
   escapes it is logged by the ledger, with its type name and a code location.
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
from pathlib import Path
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
    NotFoundError,
    RestingOrders,
)
from trusted_router.token_auction.fence import (
    BookFence,
    BookMarkStore,
    FenceOutcome,
    FenceReport,
    TickFence,
)
from trusted_router.token_auction.ledger import (
    AuctionLedgerWorker,
    CreditStore,
    StoreAuctionLedger,
)
from trusted_router.token_auction.pricing import MAX_INDEX_LEVEL
from trusted_router.token_auction.usage import (
    BuyerUsageRecorder,
    GrantUsageLog,
    PrepaidUsageStore,
)

logger = logging.getLogger(__name__)

GCP_SQL_LOGIN_SCOPE = "https://www.googleapis.com/auth/sqlservice.login"
_GCP_IAM_REFRESH_MARGIN = timedelta(minutes=5)
_MICRODOLLARS_PER_DOLLAR = Decimal(1_000_000)
_WHOLE_MICRODOLLAR = Decimal("1")
_MAX_INDEX_DECIMAL = Decimal(MAX_INDEX_LEVEL)
DEFAULT_DRAIN_LIMIT = 100
DEFAULT_POOL_TIMEOUT_SECONDS = 10.0

__all__ = [
    "AuctionDrainWorker",
    "AuctionPoolConnectionError",
    "AuctionService",
    "AuctionStore",
    "AuctionUnavailable",
    "DEFAULT_DRAIN_LIMIT",
    "DEFAULT_POOL_TIMEOUT_SECONDS",
    "DrainPassReport",
    "GCP_SQL_LOGIN_SCOPE",
    "GRADE_INDEX_CODES",
    "GradeRoundReport",
    "LedgerDrainReport",
    "RoundOutcome",
    "RoundRefusedReason",
    "SchemaApplyReport",
    "SweepReport",
    "TickReport",
    "build_auction_service",
    "get_auction_service",
    "reset_auction_service_for_tests",
]


class _UnavailableDrainError(Exception):
    """Internal sentinel carrying the error_type from a failed credit-store startup."""

    def __init__(self, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(f"credit store unavailable (error_type={error_type})")


class _UnavailableCreditStore:
    """CreditStore stand-in passed when tick_cli could not initialize the credit store."""

    def __init__(self, error_type: str) -> None:
        self.error_type = error_type

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        remember_refusal: bool = False,
        pool_key_hash: str | None = None,
    ) -> str:
        _ = (workspace_id, amount_microdollars, event_id, kind, remember_refusal)
        raise _UnavailableDrainError(self.error_type)

    def settle_pool_key(
        self, workspace_id: str, key_hash: str, event_id: str, held: int, actual: int,
    ) -> None:
        raise _UnavailableDrainError(self.error_type)

    def credit_workspace_once(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool:
        _ = (workspace_id, amount_microdollars, event_id)
        raise _UnavailableDrainError(self.error_type)

    def get_pool_book_mark(self, book_id: str) -> int | None:
        _ = book_id
        raise _UnavailableDrainError(self.error_type)

    def put_pool_book_mark(self, book_id: str, mark: int) -> None:
        _ = (book_id, mark)
        raise _UnavailableDrainError(self.error_type)

    def get_pool_rounds_paused(self) -> bool:
        raise _UnavailableDrainError(self.error_type)

    def put_pool_rounds_paused(self, paused: bool) -> None:
        _ = paused
        raise _UnavailableDrainError(self.error_type)


class _UnavailableDrainWorker:
    """AuctionDrainWorker stand-in that marks the ledger part failed with a fixed error_type."""

    def __init__(self, error_type: str) -> None:
        self.error_type = error_type

    def drain(
        self,
        *,
        limit: int = 100,
        after_outbox_id: int = 0,
    ) -> DrainPassReport:
        _ = (limit, after_outbox_id)
        raise _UnavailableDrainError(self.error_type)


class AuctionUnavailable(Exception):
    """Raised when the token auction feature is disabled, not configured, or closed."""


class AuctionPoolConnectionError(Exception):
    """Sanitized exchange-database connection or checkout-check failure.

    Carries only fixed text and the original exception's type name, with
    neither ``__cause__`` nor ``__context__``, so failed connection attempts
    and failed checkout checks are sanitized before ``psycopg_pool`` logs them.
    """

    def __init__(self, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(f"exchange database connection failed (error_type={error_type})")


def _innermost_frame_location(exc: BaseException) -> str:
    tb = exc.__traceback__
    if tb is None:
        return "<unknown>:<unknown>:0"
    while tb.tb_next is not None:
        tb = tb.tb_next
    frame = tb.tb_frame
    filename = Path(frame.f_code.co_filename).name
    return f"{filename}:{frame.f_code.co_name}:{tb.tb_lineno}"


class AuctionStore(CreditStore, PrepaidUsageStore, BookMarkStore, Protocol):
    """Store surface required by ``build_auction_service``."""


class DrainPassReport(Protocol):
    """Result shape returned by one ``AuctionDrainWorker.drain`` call."""

    @property
    def applied(self) -> int: ...

    @property
    def refused(self) -> int: ...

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


class RoundRefusedReason(StrEnum):
    """Closed set of fixed reason codes for ``GradeRoundReport.refused_reason``.

    Derived solely from ``RoundResult`` flags and exception types, never from
    exception or book text:

    * ``too_soon``: ``RoundResult.too_soon`` is true (grade already cleared in
      the current UTC calendar minute).
    * ``halted``: ``RoundResult.halted`` is true (grade is halted; past-deadline
      orders still expired).
    * ``conflict``: ``ConflictError`` was raised (grade row busy, clock not
      ahead of ``last_cleared_at``, or duplicate round timestamp).
    * ``book_refused``: ``RoundResult.refused`` is true with neither
      ``too_soon`` nor ``halted`` (for example, book total exceeded
      ``max_round_total``).
    """

    TOO_SOON = "too_soon"
    HALTED = "halted"
    CONFLICT = "conflict"
    BOOK_REFUSED = "book_refused"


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
    refused_reason: RoundRefusedReason | None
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
    book_id: str


@dataclass(frozen=True, slots=True)
class TickReport:
    """Frozen, identity-free summary of one ``AuctionService.tick`` pass."""

    rounds: tuple[GradeRoundReport, ...]
    sweep: SweepReport
    ledger: LedgerDrainReport
    error_count: int
    rounds_duration_ms: int
    duration_ms: int
    book_id: str | None = None
    fence: FenceReport | None = None
    resting: tuple[RestingOrders, ...] | None = None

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
        ledger_ok = (
            self.ledger.error_type is None
            and not (self.ledger.calls == 0 and self.ledger.budget_exhausted)
            and not (
                self.ledger.failed > 0
                and self.ledger.applied == 0
                and self.ledger.refused == 0
            )
        )
        return not (any_round_ok or sweep_ok or ledger_ok)

    def as_dict(self) -> dict[str, Any]:
        return {
            "book_id": self.book_id,
            "fence": (
                None
                if self.fence is None
                else {
                    "outcome": self.fence.outcome.value,
                    "book_mark": self.fence.book_mark,
                    "ledger_mark": self.fence.ledger_mark,
                    "stop_reason": self.fence.stop_reason or None,
                    "error_type": self.fence.error_type,
                }
            ),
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
                    "refused_reason": (
                        r.refused_reason.value if r.refused_reason is not None else None
                    ),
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
                "failed": self.ledger.failed,
                "calls": self.ledger.calls,
                "reached_end": self.ledger.reached_end,
                "budget_exhausted": self.ledger.budget_exhausted,
                "error_type": self.ledger.error_type,
                "duration_ms": self.ledger.duration_ms,
            },
            "resting": (
                None
                if self.resting is None
                else [
                    {
                        "grade": entry.grade,
                        "open_orders": entry.open_orders,
                        "open_quantity": entry.open_quantity,
                        "pending_orders": entry.pending_orders,
                    }
                    for entry in self.resting
                ]
            ),
            "error_count": self.error_count,
            "duration_ms": self.duration_ms,
        }


def _elapsed_ms(start: float, end: float) -> int:
    return int(round(max(0.0, end - start) * 1000))


def _validate_budget_seconds(budget_seconds: object) -> float:
    """Require a finite numeric budget strictly greater than zero (refusing bools)."""
    invalid = False
    value = 0.0
    if isinstance(budget_seconds, bool) or not isinstance(budget_seconds, (int, float)):
        invalid = True
    else:
        try:
            value = float(budget_seconds)
        except OverflowError:
            invalid = True
        else:
            if not math.isfinite(value) or value <= 0.0:
                invalid = True
    if invalid:
        raise ValueError("budget_seconds must be a finite number greater than zero")
    return value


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
            needs_refresh = (
                not getattr(credentials, "token", None)
                or bool(getattr(credentials, "expired", False))
                or expiry is None
            )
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


def _budget_alerts(settings: Settings) -> Callable[[str, str], None]:
    """Email a key's alert-only budget crossings once a Pool order is booked
    to it, as a settle does for an ordinary request.

    The hook only submits the check to the bounded post-commit runner
    (``post_commit.POST_COMMIT``, as an ordinary settle's alert check runs
    after its response) and never waits for it, so a slow mail server does
    not hold up the hold's answer or the ledger drain behind it. The check
    may run before or after the hold answers. It reads the key's current
    windows when it runs: the whole hold counts until the order's key
    release is applied, and after that only what the order spent, so a hold
    that crossed a threshold but spent less may or may not be told of, and
    a check delayed into a new period reads that period. Like the ordinary
    check it is best effort: the runner drops it when full or shutting down,
    and the key's next booking in the same window checks again. A window is
    marked before its email is sent (budget_alerts), so later checks skip
    it even if that email failed; two checks running at the same moment may
    both send."""

    def pool_budget_alert_check(workspace_id: str, key_hash: str) -> None:
        try:
            from trusted_router.services.budget_alerts import maybe_send_budget_alerts

            maybe_send_budget_alerts(api_key_hash=key_hash, workspace_id=workspace_id, settings=settings)
        except NotImplementedError:
            # Postgres does not read typed counters yet, so it sends no
            # budget alerts for ordinary requests either.
            logger.debug("auction.budget_alerts_unsupported workspace_id=%s", workspace_id)
        except Exception as exc:
            # Fixed text only: mail and storage errors carry their own text.
            logger.error(
                "auction.budget_alert_check_failed workspace_id=%s error_class=%s",
                workspace_id, type(exc).__name__,
            )

    def submit(workspace_id: str, key_hash: str) -> None:
        from trusted_router import post_commit

        post_commit.POST_COMMIT.submit(pool_budget_alert_check, workspace_id, key_hash)

    return submit


def _offerable_triples() -> frozenset[tuple[str, str, str]]:
    """What Pool may sell now, as (grade, provider, model): the grades follow the
    index each day, so a live offer can fall outside its grade (AuctionBook)."""
    from trusted_router.token_auction.offerable import offerable_pairs

    return frozenset((pair.grade, pair.provider, pair.model) for pair in offerable_pairs())


def _write_ca_pem_tempfile(ca_pem: str) -> str:
    """Write validated CA PEM certificates to a private (0600) temporary file."""
    normalized = validate_auction_ca_pem(ca_pem)
    fd, path = tempfile.mkstemp(prefix="tr-auction-ca-", suffix=".pem")
    fd_owned = True
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd_owned = False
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


class _SanitizedConnectionPool(ConnectionPool[Any]):
    """ConnectionPool that sanitizes every connect failure before psycopg_pool logs it."""

    def _connect(self, timeout: float | None = None) -> Any:
        error_type: str | None = None
        try:
            return super()._connect(timeout)
        except AuctionPoolConnectionError:
            raise
        except Exception as exc:
            error_type = type(exc).__name__
        raise AuctionPoolConnectionError(error_type)


class _SanitizedIamTokenConnectionPool(_IamTokenConnectionPool):
    """IAM token pool that sanitizes token and connect failures before psycopg_pool logs them."""

    def _connect(self, timeout: float | None = None) -> Any:
        error_type: str | None = None
        try:
            return super()._connect(timeout)
        except AuctionPoolConnectionError:
            raise
        except Exception as exc:
            error_type = type(exc).__name__
        raise AuctionPoolConnectionError(error_type)


def _check_pool_connection(conn: psycopg.Connection[Any]) -> None:
    """Verify an idle pooled connection is alive.

    Replaces any check failure with ``AuctionPoolConnectionError`` before the
    connection pool logs it.
    """
    error_type: str | None = None
    try:
        ConnectionPool.check_connection(conn)
        return
    except Exception as exc:
        error_type = type(exc).__name__
    raise AuctionPoolConnectionError(error_type)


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
    # libpq prefers GSSAPI encryption to TLS, whatever sslmode says, when the
    # process holds Kerberos credentials. Turned off so that the certificate
    # check sslmode asks for always happens. This overrides the URL.
    conn_kwargs: dict[str, Any] = {"gssencmode": "disable"}
    if ca_cert_path is not None:
        conn_kwargs["sslrootcert"] = ca_cert_path
    if auth == "password":
        return _SanitizedConnectionPool(
            conninfo=dsn,
            kwargs=conn_kwargs,
            min_size=1,
            max_size=max_size,
            timeout=DEFAULT_POOL_TIMEOUT_SECONDS,
            open=False,
            configure=configure,
            check=_check_pool_connection,
            name=name,
        )
    if auth == "gcp-iam":
        provider = token_provider or _gcp_iam_token_provider()
        return _SanitizedIamTokenConnectionPool(
            conninfo=dsn,
            token_provider=provider,
            kwargs=conn_kwargs,
            min_size=1,
            max_size=max_size,
            timeout=DEFAULT_POOL_TIMEOUT_SECONDS,
            open=False,
            configure=configure,
            check=_check_pool_connection,
            name=name,
        )
    raise ValueError(f"unsupported TR_AUCTION_DATABASE_AUTH: {auth!r}")


class AuctionService:
    """Owns the exchange book, ledger worker, connection pool, and market tick."""

    def __init__(
        self,
        *,
        book: AuctionBook,
        worker: AuctionDrainWorker,
        fence: TickFence,
        fee_bps: int,
        grades: tuple[str, ...],
        schema: str = "auction",
        index_max_age_days: int = 7,
        offered_grant_max_age_seconds: int = 180,
        book_pool: ConnectionPool[Any] | None = None,
        ca_cert_path: str | None = None,
    ) -> None:
        self._book = book
        self._worker = worker
        self._fence = fence
        self.fee_bps = fee_bps
        self.grades = tuple(grades)
        self.schema = validate_auction_database_schema(schema)
        self._index_max_age_days = index_max_age_days
        self._offered_grant_max_age_seconds = offered_grant_max_age_seconds
        self._book_pool = book_pool
        self._ca_cert_path = ca_cert_path
        self._pool_lock = threading.Lock()
        self._closed = False

    def _require_not_closed(self) -> None:
        with self._pool_lock:
            if self._closed:
                raise AuctionUnavailable("token auction service is closed")

    def _ensure_pool_open(self) -> None:
        with self._pool_lock:
            if self._closed:
                raise AuctionUnavailable("token auction service is closed")
            if self._book_pool is not None and self._book_pool.closed:
                self._book_pool.open()

    @property
    def book(self) -> AuctionBook:
        self._ensure_pool_open()
        return self._book

    @property
    def worker(self) -> AuctionDrainWorker:
        self._ensure_pool_open()
        return self._worker

    @property
    def fence(self) -> TickFence:
        self._ensure_pool_open()
        return self._fence

    def open(self) -> None:
        """Open the exchange connection pool. Idempotent; raises if closed."""
        self._ensure_pool_open()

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
        if age_days < -1:
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=future_date "
                "as_of=%s age_days=%d",
                grade,
                code,
                as_of_raw,
                age_days,
            )
            return None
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
        if isinstance(raw_value, int):
            if raw_value <= 0 or raw_value > MAX_INDEX_LEVEL // 1_000_000:
                logger.warning(
                    "auction_index.unavailable grade=%s code=%s reason=out_of_range",
                    grade,
                    code,
                )
                return None
            return raw_value * 1_000_000
        if not math.isfinite(raw_value):
            logger.warning(
                "auction_index.unavailable grade=%s code=%s reason=out_of_range",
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

    @property
    def book_pool(self) -> ConnectionPool[Any]:
        """Return the book connection pool, opening it lazily if needed."""
        self._ensure_pool_open()
        if self._book_pool is None:
            raise AuctionUnavailable("token auction service has no book pool")
        return self._book_pool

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
            insufficient_privilege = False
            try:
                with conn.transaction():
                    conn.execute(create_stmt)
                return True
            except psycopg.errors.DuplicateSchema:
                return False
            except psycopg.errors.InsufficientPrivilege:
                insufficient_privilege = True
            if insufficient_privilege:
                raise PermissionError(
                    f"exchange schema {self.schema!r} does not exist and this database "
                    "login cannot create schemas; a person must lend the login the right "
                    "to create a schema once (GRANT CREATE ON DATABASE) and revoke it "
                    "afterwards"
                )
            return False

    def apply_schema(self) -> SchemaApplyReport:
        """Ensure the exchange schema exists, apply ``schema.sql``, and seed grades."""
        self._ensure_pool_open()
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
        book_id = self._book.book_id()
        return SchemaApplyReport(
            schema=self.schema,
            schema_created=schema_created,
            added_grades=tuple(added),
            book_id=book_id,
        )

    def tick(
        self,
        *,
        budget_seconds: float = 40.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> TickReport:
        """Run one isolated market pass: fence check, rounds per grade, grant sweep, ledger drain.

        Raises ``ValueError`` if ``budget_seconds`` is not a finite number
        greater than zero (booleans are refused), or ``AuctionUnavailable`` if
        the service has been closed. Otherwise never raises an ``Exception`` to
        its caller: failures (including pool startup and fence failures) are
        logged by this service with fixed event names, exception type names, and
        code locations (never raw exception text), and counted in the returned
        ``TickReport``. When the fence outcome is paused, no round, sweep, or
        ledger drain runs and the report carries no errors. When the fence
        outcome is stopped or unverified, no round, sweep, or ledger drain runs
        and every part is reported failed.
        """
        validated_budget = _validate_budget_seconds(budget_seconds)
        tick_start = clock()
        try:
            self._ensure_pool_open()
        except AuctionUnavailable:
            raise
        except Exception as exc:
            error_type = type(exc).__name__
            logger.error(
                "auction_tick.pool_open_error error_type=%s where=%s",
                error_type,
                _innermost_frame_location(exc),
            )
            return self._all_failed_report(
                error_type=error_type,
                duration_ms=_elapsed_ms(tick_start, clock()),
                book_id=None,
                fence=None,
                resting=None,
            )
        fence_report = self._check_fence()
        if fence_report.outcome is FenceOutcome.PAUSED:
            return self._paused_report(
                duration_ms=_elapsed_ms(tick_start, clock()),
                book_id=None,
                fence=fence_report,
                resting=None,
            )
        book_id = self._read_book_id()
        if fence_report.outcome is not FenceOutcome.OPEN:
            part_error_type = (
                "BookStopped"
                if fence_report.outcome is FenceOutcome.STOPPED
                else (fence_report.error_type or "BookUnverified")
            )
            resting = self._read_resting()
            return self._all_failed_report(
                error_type=part_error_type,
                duration_ms=_elapsed_ms(tick_start, clock()),
                book_id=book_id,
                fence=fence_report,
                resting=resting,
            )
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
            budget_seconds=validated_budget,
            clock=clock,
        )
        if sweep_report.error_type is not None:
            error_count += 1

        # Part (c): cursor-based ledger outbox drain until end or budget spent.
        ledger_report = self._run_ledger_drain(
            tick_start=tick_start,
            budget_seconds=validated_budget,
            clock=clock,
        )
        if ledger_report.error_type is not None or ledger_report.failed > 0:
            error_count += 1

        resting = self._read_resting()

        return TickReport(
            rounds=tuple(round_reports),
            sweep=sweep_report,
            ledger=ledger_report,
            error_count=error_count,
            rounds_duration_ms=rounds_duration_ms,
            duration_ms=_elapsed_ms(tick_start, clock()),
            book_id=book_id,
            fence=fence_report,
            resting=resting,
        )

    def _all_failed_report(
        self,
        *,
        error_type: str,
        duration_ms: int,
        book_id: str | None,
        fence: FenceReport | None,
        resting: tuple[RestingOrders, ...] | None,
    ) -> TickReport:
        """Build a report in which every round, the sweep, and the drain failed."""
        failed_rounds = tuple(
            GradeRoundReport(
                grade=grade,
                outcome=RoundOutcome.ERROR,
                index_level=None,
                price=None,
                volume=0,
                grants=0,
                expired_orders=0,
                self_match_blocked=0,
                refused_reason=None,
                error_type=error_type,
                duration_ms=0,
            )
            for grade in self.grades
        )
        failed_sweep = SweepReport(
            lapsed_grants=0,
            calls=0,
            more_remain=False,
            budget_exhausted=False,
            error_type=error_type,
            duration_ms=0,
        )
        failed_ledger = LedgerDrainReport(
            applied=0,
            refused=0,
            failed=0,
            calls=0,
            reached_end=False,
            budget_exhausted=False,
            error_type=error_type,
            duration_ms=0,
        )
        return TickReport(
            rounds=failed_rounds,
            sweep=failed_sweep,
            ledger=failed_ledger,
            error_count=len(failed_rounds) + 2,
            rounds_duration_ms=0,
            duration_ms=duration_ms,
            book_id=book_id,
            fence=fence,
            resting=resting,
        )

    def _paused_report(
        self,
        *,
        duration_ms: int,
        book_id: str | None,
        fence: FenceReport,
        resting: tuple[RestingOrders, ...] | None,
    ) -> TickReport:
        """Build a report for a paused run in which no round, sweep, or drain ran."""
        empty_sweep = SweepReport(
            lapsed_grants=0,
            calls=0,
            more_remain=False,
            budget_exhausted=False,
            error_type=None,
            duration_ms=0,
        )
        empty_ledger = LedgerDrainReport(
            applied=0,
            refused=0,
            failed=0,
            calls=0,
            reached_end=False,
            budget_exhausted=False,
            error_type=None,
            duration_ms=0,
        )
        return TickReport(
            rounds=(),
            sweep=empty_sweep,
            ledger=empty_ledger,
            error_count=0,
            rounds_duration_ms=0,
            duration_ms=duration_ms,
            book_id=book_id,
            fence=fence,
            resting=resting,
        )

    def _check_fence(self) -> FenceReport:
        """Run the fence check once and turn any unexpected error into an unverified report."""
        try:
            return self._fence.check()
        except Exception as exc:
            error_type = type(exc).__name__
            logger.error(
                "auction_tick.fence_error error_type=%s where=%s",
                error_type,
                _innermost_frame_location(exc),
            )
            return FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                error_type=error_type,
            )

    def _read_book_id(self) -> str | None:
        """Read the book identity once per tick for the report line.

        The ledger worker reads ``book_id()`` again itself at the start of
        every ``apply`` and every ``drain`` call (one read per drain page) so
        it builds event ids from the value the database gives it at that
        moment, not from a value handed to it.
        """
        try:
            return self._book.book_id()
        except Exception as exc:
            logger.warning(
                "auction_tick.book_id_unavailable error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            return None

    def _read_resting(self) -> tuple[RestingOrders, ...] | None:
        """Read the resting-order counts once per tick for the report line."""
        try:
            return self._book.resting_orders()
        except Exception as exc:
            logger.warning(
                "auction_tick.resting_unavailable error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            return None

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
            try:
                result = self._book.run_round(
                    grade,
                    index_level=idx_level,
                    once_per_minute=True,
                )
            except NotFoundError:
                try:
                    self._book.add_grade(grade)
                except ConflictError:
                    pass
                else:
                    logger.info("auction_tick.grade_added grade=%s", grade)
                result = self._book.run_round(
                    grade,
                    index_level=idx_level,
                    once_per_minute=True,
                )
        except ConflictError as exc:
            logger.warning(
                "auction_tick.round_refused grade=%s reason=%s error_type=%s",
                grade,
                RoundRefusedReason.CONFLICT.value,
                type(exc).__name__,
            )
            return GradeRoundReport(
                grade=grade,
                outcome=RoundOutcome.REFUSED,
                index_level=idx_level,
                price=None,
                volume=0,
                grants=0,
                expired_orders=0,
                self_match_blocked=0,
                refused_reason=RoundRefusedReason.CONFLICT,
                error_type=None,
                duration_ms=_elapsed_ms(start, clock()),
            )
        except Exception as exc:
            logger.error(
                "auction_tick.round_error grade=%s error_type=%s where=%s",
                grade,
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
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
                refused_reason=RoundRefusedReason.HALTED,
                error_type=None,
                duration_ms=duration_ms,
            )
        if result.too_soon or result.refused:
            reason_code = (
                RoundRefusedReason.TOO_SOON
                if result.too_soon
                else RoundRefusedReason.BOOK_REFUSED
            )
            return GradeRoundReport(
                grade=grade,
                outcome=RoundOutcome.REFUSED,
                index_level=idx_level,
                price=None,
                volume=0,
                grants=0,
                expired_orders=expired_count,
                self_match_blocked=blocked_count,
                refused_reason=reason_code,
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
            logger.error(
                "auction_tick.sweep_error error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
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
        failed = 0
        calls = 0
        reached_end = False
        budget_exhausted = False
        error_type: str | None = None
        cursor = 0
        try:
            if isinstance(self._worker, _UnavailableDrainWorker):
                raise _UnavailableDrainError(self._worker.error_type)
            while True:
                if clock() - tick_start >= budget_seconds:
                    budget_exhausted = True
                    break
                pass_report = self._worker.drain(
                    limit=DEFAULT_DRAIN_LIMIT,
                    after_outbox_id=cursor,
                )
                calls += 1
                applied += pass_report.applied
                refused += pass_report.refused
                # DrainReport.failed already includes order_errors as well as per-kind failures.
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
        except _UnavailableDrainError as exc:
            error_type = exc.error_type
        except Exception as exc:
            logger.error(
                "auction_tick.ledger_error error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            error_type = type(exc).__name__
        return LedgerDrainReport(
            applied=applied,
            refused=refused,
            failed=failed,
            calls=calls,
            reached_end=reached_end,
            budget_exhausted=budget_exhausted,
            error_type=error_type,
            duration_ms=_elapsed_ms(start, clock()),
        )

    def close(self) -> None:
        """Close the exchange connection pool and remove any CA temp file. Idempotent."""
        with self._pool_lock:
            if self._closed:
                return
            self._closed = True
            ca_path = self._ca_cert_path
            self._ca_cert_path = None
            pool = self._book_pool
        first_error: Exception | None = None
        try:
            if pool is not None and not pool.closed:
                try:
                    pool.close()
                except Exception as exc:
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
    store: AuctionStore,
    token_provider: Callable[[], str] | None = None,
) -> AuctionService:
    """Construct an ``AuctionService`` with a lazy-opening exchange connection pool."""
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
        # Looked up on each call, so tests can swap _offerable_triples.
        book = AuctionBook(
            book_pool,
            offerable_now=lambda: _offerable_triples(),
            key_budgets=settings.auction_key_budgets,
        )
        worker: AuctionDrainWorker = (
            _UnavailableDrainWorker(store.error_type)
            if isinstance(store, _UnavailableCreditStore)
            else AuctionLedgerWorker(
                book,
                StoreAuctionLedger(store, on_key_booked=_budget_alerts(settings)),
                on_charge=BuyerUsageRecorder(book, GrantUsageLog(book_pool), store),
            )
        )
        return AuctionService(
            book=book,
            worker=worker,
            fence=BookFence(book_pool, store, book_id=book.book_id),
            fee_bps=settings.auction_fee_bps,
            grades=settings.auction_grade_list,
            schema=schema,
            index_max_age_days=settings.auction_index_max_age_days,
            offered_grant_max_age_seconds=settings.auction_offered_grant_max_age_seconds,
            book_pool=book_pool,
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
    dsn = (settings.auction_database_url or "").strip()
    if not dsn:
        raise AuctionUnavailable("TR_AUCTION_DATABASE_URL is not configured")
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
