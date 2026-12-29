from __future__ import annotations

import copy
import datetime as dt
import functools
import json
import re
import sqlite3
import threading
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any, Literal

from google.api_core.exceptions import Aborted, GoogleAPICallError
from google.rpc.status_pb2 import Status

from tests.patience import HANG
from trusted_router.storage_gcp_settle_outbox import (
    _GUARD_STATUS_SQL,
    AUTO_REFILL_COLUMNS,
    GUARD_STATUSES,
    OUTBOX_COLUMNS,
)


@cache
def _unresolved_expression() -> str:
    """Interpret the migration's actual generated expression, not separate membership.

    SQLite supplies SQL NULL/IN/COALESCE semantics. Only GoogleSQL IF and the
    typed timestamp literal need translation; unsupported SQL fails the test.
    """
    source = (Path(__file__).resolve().parents[2] /
              "scripts/deploy/migrate_async_settle_drain_health.sh").read_text()
    matches = re.findall(r"ADD COLUMN unresolved_at TIMESTAMP AS \((.*?)\) STORED", source)
    assert len(matches) == 1
    expression = re.sub(r"\bIF\(", "IIF(", matches[0])
    return re.sub(r"TIMESTAMP ('[^']*')", r"\1", expression)


class _ParamTypes:
    STRING = "STRING"
    INT64 = "INT64"
    BOOL = "BOOL"
    TIMESTAMP = "TIMESTAMP"

    @staticmethod
    def Array(element_type: Any) -> tuple[str, Any]:
        return ("ARRAY", element_type)


# Real Spanner column DEFAULTs for the typed counter tables (every counter is
# NOT NULL DEFAULT(0) in the DDL). The fake fills these on INSERT so a
# subset-column insert_or_update — which is what creation-time seeding uses,
# writing only the create-owned columns — still yields a complete row whose
# typed-DML-owned counters start at 0.
_TYPED_DEFAULTS: dict[str, dict[str, Any]] = {
    "tr_credit_balance": {
        "total_credits": 0,
        "total_usage": 0,
        "reserved": 0,
        "trust_tier": 0,
        "trust_computed_at": None,
        "trust_latched_at": None,
        "trust_override_tier": None,
        "billing_pause_causes": [],
        "pause_epoch": 0,
        "trust_reconciled_through": None,
        "in_debt": False,
    },
    "tr_earnings_balance": {"total_earned": 0, "total_transferred": 0},
    "tr_user_lifetime_topup": {"total_microdollars": 0},
    "tr_key_limit": {
        "limit_micro": None,
        "usage": 0,
        "byok_usage": 0,
        "reserved": 0,
        "include_byok": True,
        # Window spend limits (config, nullable) + lazy window state (DDL:
        # usage NOT NULL DEFAULT 0, start nullable).
        "day_limit_micro": None,
        "week_limit_micro": None,
        "month_limit_micro": None,
        "day_usage": 0,
        "day_start": None,
        "week_usage": 0,
        "week_start": None,
        "month_usage": 0,
        "month_start": None,
    },
}

_TYPED_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "tr_credit_balance": ("workspace_id", "shard"),
    "tr_credit_movement": ("account_id", "movement_id"),
    "tr_earnings_balance": ("user_id", "shard"),
    "tr_user_lifetime_topup": ("user_id",),
    "tr_key_limit": ("key_hash", "shard"),
    "tr_trust_event": ("workspace_id", "event_id"),
    "tr_trust_inbox": ("provider", "adverse_ref"),
    "tr_owner_workspace": ("owner_user_id", "workspace_id"),
    "tr_trust_override": ("workspace_id",),
    "tr_trust_demotion_remainder": ("owner_user_id", "workspace_id"),
    "tr_trust_backfill": (
        "provider", "account_id", "environment", "source", "source_version"
    ),
}


def _execute_key_release_sql(
    sql: str, params: dict[str, Any], record: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Execute release arithmetic/predicates, rather than reimplement the SQL.

    This portable UPDATE subset uses SQLite with Spanner's IF spelling. UTC
    ISO timestamps preserve ordering and NULLs stay NULL. This is arithmetic
    evidence only, not a model of Spanner's optimizer or locking. The caller
    retains the fake's transactional reads, pending writes and rollback.
    """
    row = dict(_TYPED_DEFAULTS["tr_key_limit"], key_hash=params["kh"], shard=params["shard"])
    row.update(record)

    def bind(value: Any) -> Any:
        if isinstance(value, dt.datetime):
            return value.astimezone(dt.UTC).isoformat(timespec="microseconds")
        return value

    connection = sqlite3.connect(":memory:")
    try:
        connection.create_function("IF", 3, lambda condition, yes, no: yes if condition else no)
        columns = ", ".join(f'"{column}"' for column in row)
        connection.execute(f"CREATE TABLE tr_key_limit ({columns})")
        connection.execute(
            f"INSERT INTO tr_key_limit VALUES ({', '.join('?' for _ in row)})",  # noqa: S608
            tuple(bind(value) for value in row.values()),
        )
        count = connection.execute(sql, {key: bind(value) for key, value in params.items()}).rowcount
        values = connection.execute("SELECT * FROM tr_key_limit").fetchone()
        result = dict(record)
        assigned = set(re.findall(r"(?:SET |, )([a-z_]+) =", sql))
        for column, value in zip(row, values, strict=True):
            if column in assigned:
                if column.endswith("_start") and value is not None:
                    value = dt.datetime.fromisoformat(value)
                result[column] = value
        return count, result
    finally:
        connection.close()


# The Spanner emulator, CI's native backend, resets every omitted NOT NULL
# DEFAULT column to its default when an insert_or_update writes an existing row
# of a table whose primary key has a DEFAULT column (`shard ... DEFAULT (0)`:
# tr_key_limit, tr_credit_balance, tr_earnings_balance); it keeps omitted
# columns on tables without one. Documented Spanner keeps them. The fake follows
# the emulator on tr_key_limit, so a partial upsert there that would lose
# counters natively fails here too: a partial limit upsert once zeroed
# `reserved` on the emulator and left a frozen chat key with headroom. The
# emulator does the same for update mutations and on the other two tables;
# the fake does not model those yet, because the key-escrow update and the
# operator repair and provisioning upserts of tr_credit_balance rely on
# documented semantics (follow-up).
_DEFAULT_RESET_ON_PARTIAL_WRITE: dict[str, tuple[str, ...]] = {
    "tr_key_limit": (
        "usage", "byok_usage", "reserved", "include_byok",
        "day_usage", "week_usage", "month_usage",
    ),
}


def _apply_upsert_typed(
    typed: dict, versions: dict, table: str, columns: Any, value_tuple: tuple, version: int
) -> None:
    """Model a mutation on a typed counter table: on INSERT fill the NOT NULL
    DEFAULT columns the write omitted; on UPDATE touch ONLY the supplied
    columns and leave the rest intact (an insert_or_update on the tables in
    _DEFAULT_RESET_ON_PARTIAL_WRITE arrives here with the emulator's resets
    already spelled out; see _with_emulator_resets). Shared by the transaction
    and batch commit paths so partial typed-row seed/update mutations behave
    identically through either writer."""
    incoming = dict(zip(columns, value_tuple, strict=True))
    key_columns = _TYPED_PRIMARY_KEYS.get(table)
    pk = (
        tuple(incoming[column] for column in key_columns)
        if key_columns is not None
        else (value_tuple[0], value_tuple[1])
    )
    table_rows = typed.setdefault(table, {})
    existing = table_rows.get(pk)
    row = dict(existing) if existing is not None else dict(_TYPED_DEFAULTS.get(table, {}))
    row.update(incoming)
    table_rows[pk] = row
    versions[(table, pk)] = version


def _with_emulator_resets(
    table: str, columns: tuple[str, ...], value_tuple: tuple, existing: dict | None,
) -> tuple[tuple[str, ...], tuple]:
    """An insert_or_update of an existing row on a table in
    _DEFAULT_RESET_ON_PARTIAL_WRITE also writes each omitted DEFAULT column's
    default, as the Spanner emulator does."""
    omitted = [
        column for column in _DEFAULT_RESET_ON_PARTIAL_WRITE.get(table, ())
        if column not in columns
    ]
    if existing is None or not omitted:
        return columns, value_tuple
    return (
        (*columns, *omitted),
        (*value_tuple, *(_TYPED_DEFAULTS[table][column] for column in omitted)),
    )


@dataclass
class _KeySet:
    keys: list[tuple]


class _SpannerModule:
    COMMIT_TIMESTAMP = "COMMIT_TIMESTAMP_SENTINEL"

    @staticmethod
    def KeySet(*, keys: Iterable[tuple]) -> _KeySet:
        return _KeySet(list(keys))


@dataclass
class _Row:
    body: str
    version: int
    updated_at: Any = None


@dataclass(frozen=True)
class FakeCommit:
    """Committed transaction snapshot captured under FakeSpannerDatabase._commit_lock."""

    seq: int
    version: int
    owner: str | None
    txn: Any
    writes: tuple[tuple[Any, ...], ...]
    pre_state: dict[str, dict[Any, Any]]
    post_state: dict[str, dict[Any, Any]]
    updated_at_writes: tuple[tuple[str, Any, Any], ...]
    transaction_tag: str | None = None
    metadata: Any = None


_UPDATE_SET_RE = re.compile(
    r"\bUPDATE\b.*?\bSET\b(.*?)(?:\bWHERE\b|\bTHEN\s+RETURN\b|$)",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_COLS_RE = re.compile(
    r"\bINSERT\b(?:\s+OR\s+IGNORE|\s+OR\s+UPDATE)?\s+INTO\s+\S+\s*\((.*?)\)",
    re.IGNORECASE | re.DOTALL,
)
_UPDATED_AT_ASSIGN_RE = re.compile(r"\bupdated_at\s*=", re.IGNORECASE)
_UPDATED_AT_COL_RE = re.compile(r"\bupdated_at\b", re.IGNORECASE)


def _sql_writes_updated_at(sql: str) -> bool:
    stripped = _without_scan_hint(sql).strip()
    upper = stripped.upper()
    if upper.startswith("UPDATE"):
        match = _UPDATE_SET_RE.search(stripped)
        return match is not None and _UPDATED_AT_ASSIGN_RE.search(match.group(1)) is not None
    if upper.startswith("INSERT"):
        match = _INSERT_COLS_RE.search(stripped)
        return match is not None and _UPDATED_AT_COL_RE.search(match.group(1)) is not None
    return False


def _append_mutation_updated_at(
    target: list[tuple[str, Any, Any]],
    table: str,
    columns: Sequence[str],
    values: Sequence[tuple[Any, ...]],
) -> None:
    if "updated_at" not in columns:
        return
    idx = columns.index("updated_at")
    if table == "tr_entities":
        for value_tuple in values:
            target.append(("tr_entities", (value_tuple[0], value_tuple[1]), value_tuple[idx]))
        return
    key_columns = _TYPED_PRIMARY_KEYS.get(table)
    if key_columns is None:
        return
    key_indices = tuple(columns.index(col) for col in key_columns)
    for value_tuple in values:
        pk = tuple(value_tuple[k] for k in key_indices)
        target.append((table, pk, value_tuple[idx]))


def _copy_commit_value(value: Any) -> Any:
    if type(value) in (str, int, float, bool, bytes, type(None)):
        return value
    if isinstance(value, dict):
        return _copy_commit_row(value)
    if isinstance(value, list):
        return (
            list(value)
            if all(type(item) in (str, int, float, bool, type(None)) for item in value)
            else [_copy_commit_value(item) for item in value]
        )
    if isinstance(value, tuple):
        return (
            value
            if all(type(item) in (str, int, float, bool, bytes, type(None)) for item in value)
            else tuple(_copy_commit_value(item) for item in value)
        )
    if isinstance(value, (set, bytearray)):
        return copy.deepcopy(value)
    return value


def _copy_commit_row(row: dict[str, Any]) -> dict[str, Any]:
    copied = dict(row)
    for key, value in copied.items():
        if isinstance(value, (dict, list, tuple, set, bytearray)):
            copied[key] = _copy_commit_value(value)
    return copied


class FakeAborted(Exception):
    pass


try:  # subclass the real exception so production `except AlreadyExists` catches it
    from google.api_core.exceptions import AlreadyExists as _AlreadyExists
except ImportError:  # pragma: no cover - google always present in the test venv
    _AlreadyExists = Exception  # type: ignore[assignment,misc]


try:  # subclass the real exception so production handlers see the prod type
    from google.api_core.exceptions import FailedPrecondition as _FailedPrecondition
except ImportError:  # pragma: no cover - google always present in the test venv
    _FailedPrecondition = Exception  # type: ignore[assignment,misc]


try:  # subclass the real exception so batch DML converts to INVALID_ARGUMENT
    from google.api_core.exceptions import InvalidArgument as _InvalidArgument
except ImportError:  # pragma: no cover - google always present in the test venv
    _InvalidArgument = Exception  # type: ignore[assignment,misc]


class FakeInvalidArgument(_InvalidArgument):
    """Non-retryable SQL/argument rejection matching Spanner InvalidArgument."""

    def __init__(self, detail: str = "invalid argument") -> None:
        super().__init__(detail)


class FakeFailedPrecondition(_FailedPrecondition):
    """Non-retryable statement rejection (e.g. writing PENDING_COMMIT_TIMESTAMP()
    into a column without allow_commit_timestamp). run_in_transaction does NOT
    retry it; the callback either handles it or the whole transaction fails."""

    def __init__(self, detail: str = "failed precondition") -> None:
        super().__init__(detail)


class FakeAlreadyExists(_AlreadyExists):
    """Unique-index / duplicate-PK violation (e.g. duplicate idempotency_scope or
    reservation_id). Unlike Aborted, run_in_transaction does NOT retry this — the
    caller must convert it to the replay path (codex Step-3 #4). Subclasses the
    real google.api_core.exceptions.AlreadyExists so the same `except AlreadyExists`
    works in prod and tests."""

    def __init__(self, detail: str = "already exists") -> None:
        super().__init__(detail)


class _CapturePhaseTls(threading.local):
    """Per-thread capture-phase depth that yields a fresh slot when cloned via deepcopy."""

    def __deepcopy__(self, _memo: dict[int, Any]) -> _CapturePhaseTls:
        return _CapturePhaseTls()


class FakeSpannerDatabase:
    """In-process Spanner replacement that simulates snapshot-isolation
    conflict-abort. Implements only the surface used by SpannerStore:
    run_in_transaction, batch, snapshot, with execute_sql / insert_or_update /
    delete underneath. Each row carries a monotonic version; on commit, if any
    row in the transaction's read-set has been modified since it was read, the
    transaction is aborted and the function is invoked again. This matches
    Spanner's optimistic concurrency contract closely enough to test the
    credit-ledger retry path."""

    def __init__(
        self,
        *,
        ready_barrier: threading.Barrier | None = None,
        now: dt.datetime | None = None,
    ) -> None:
        self.rows: dict[tuple[str, str], _Row] = {}
        # Typed counter tables (tr_credit_balance, tr_key_limit): table ->
        # (pk col0, pk col1) -> {column: value}. PK is the first two columns.
        self.typed: dict[str, dict[tuple, dict]] = {}
        # Per typed-row version for conditional-DML conflict detection, so two
        # concurrent execute_update reservers serialize via abort-retry (the fake
        # analogue of the real row write lock).
        self.typed_versions: dict[tuple, int] = {}
        # tr_reservation: 1-col PK (reservation_id) + a UNIQUE index on
        # idempotency_scope. Modeled separately from the 2-col typed counters.
        self.reservations: dict[str, dict] = {}
        self.reservation_versions: dict[str, int] = {}
        self.reservation_auth_versions: dict[str, int] = {}
        self.reservation_idemp: dict[str, str] = {}  # idempotency_scope -> reservation_id
        # The fast path's leases (tr_lease: lease_id -> {workspace_id, state,
        # consumed}) and their donors (tr_lease_donor rows: workspace_id,
        # lease_id, credit_shard, allocation, consumed), read by the counter
        # reconciler's combined identity.
        self.fastpath_leases: dict[str, dict] = {}
        self.fastpath_lease_donors: list[dict] = []
        # tr_gateway_authorization: bounded per-request state keyed by
        # authorization_id. Kept separate from generic tr_entities so tests
        # catch accidental fallback writes after the typed cutover.
        self.gateway_authorizations: dict[str, dict] = {}
        self.gateway_authorization_versions: dict[str, int] = {}
        # Singleton-per-plane rollback watermark for the signed Stage D policy.
        self.stage_d_policy_watermarks: dict[str, dict] = {}
        self.stage_d_policy_watermark_versions: dict[str, int] = {}
        # Metadata-only typed generation records and durable ClickHouse handoff.
        self.generation_records: dict[str, dict] = {}
        self.generation_record_versions: dict[str, int] = {}
        self.operational_analytics_outbox: list[dict] = []
        self.analytics_outbox: list[dict] = []
        # tr_settle_outbox: PK (authorization_id, intent_kind) -> {column: value}.
        self.settle_outbox: dict[tuple, dict] = {}
        self.settle_outbox_versions: dict[tuple, int] = {}
        # Per-authorization RANGE version: bumped whenever ANY outbox row of an
        # authorization is inserted/updated/deleted at commit. The MF2 guard
        # count and the sibling/EXISTS predicates are range reads over an
        # authorization's rows — including the ABSENCE of rows — and real
        # Spanner serializes them against a concurrent enqueue commit. Per-row
        # versions cannot represent "no row existed", so guard reads record
        # this key and _try_commit validates it: an enqueue that lands between
        # the in-txn zero-count and the claim commit aborts the claim.
        self.settle_outbox_auth_versions: dict[str, int] = {}
        # Per-KIND version for tr_entities, the entity-table analogue of
        # settle_outbox_auth_versions above. A paged PK-prefix scan
        # ("WHERE kind=@kind AND id>@after") is a RANGE read whose result
        # depends on rows that are absent as much as on rows that are present,
        # and per-row versions cannot represent "no row was there". Without
        # this, `list_open_credit_transfers` — a read-WRITE transaction that
        # DELETEs the stale queue rows it scans — would commit happily even
        # though a concurrent commit changed the range under it, where real
        # Spanner would abort it.
        self.entity_kind_versions: dict[str, int] = {}
        self._global_version = 0
        self._commit_seq = 0
        self._commit_observers: list[
            tuple[object, Callable[[FakeCommit], None], Callable[[FakeCommit], Any] | None]
        ] = []
        self._pending_commit_events: deque[
            list[tuple[Callable[[FakeCommit], None], FakeCommit, BaseException | None]]
        ] = deque()
        self._delivering_commits = False
        self._owner_resolvers: list[tuple[object, Callable[[Any, str | None], str | None]]] = []
        self._transaction_run_capture_hooks: list[tuple[object, Callable[[object, Any, str | None], Any]]] = []
        self._transaction_run_hooks: list[tuple[object, Callable[[object, Any, str | None], Any]]] = []
        self._capture_phase_tls = _CapturePhaseTls()
        # Reentrant: reads take it too (see _holds_commit_lock), and commit-time
        # checks and batch_update re-enter read helpers on the same thread.
        self._commit_lock = threading.RLock()
        self._ready_barrier = ready_barrier
        self.aborts = 0
        self.commits = 0
        self.last_timeout_secs: float | None = None
        self.last_read_lock_mode: Any = None
        self.transaction_tags: list[str | None] = []
        # Preserve the exact consistency options passed by production code so
        # tests can distinguish a deliberate stale display read from a strong
        # money / authorization read.  The fake does not model historical row
        # versions; this records the contract without pretending that it does.
        self.snapshot_calls: list[dict[str, Any]] = []
        # Read-RPC instrumentation for fan-out tests.  Count the statement
        # handed to a snapshot, not helper calls, so a hidden fallback lookup
        # cannot masquerade as one logical Store operation.
        self.snapshot_execute_sql_calls = 0
        self.snapshot_sql: list[str] = []
        self.snapshot_sql_params: list[dict[str, Any]] = []
        # Each multi-use snapshot's read timestamp, as the real client records
        # it when the snapshot's first read begins its read-only transaction
        # (Snapshot._transaction_read_timestamp): a distinct nanosecond
        # instant per snapshot, in the order they began. A single-use
        # snapshot keeps none here (_FakeSnapshot.execute_sql).
        self.snapshot_read_timestamps: list[Any] = []
        self.transaction_execute_sql_calls = 0
        self.transaction_execute_update_calls = 0
        self.transaction_batch_update_calls = 0
        self.rollback_calls = 0
        self.begin_calls = 0
        # Times lock_credit_release_statement ran (hinted or not).
        self.credit_release_locks = 0
        # Releases of a credit or key row their transaction had not taken with
        # an exclusive scan: the shared lock and upgrade that makes
        # simultaneous settles of one row abort each other. The fake's own
        # conflict model is optimistic and does not act on it; tests of the
        # current statements require zero.
        self.releases_without_exclusive_lock = 0
        self.now = now

    def current_timestamp(self) -> dt.datetime:
        return _utc_datetime(self.now) if self.now is not None else dt.datetime.now(dt.UTC)

    @contextmanager
    def observe_commits(
        self,
        observer: Callable[[FakeCommit], None],
        *,
        capture: Callable[[FakeCommit], Any] | None = None,
    ) -> Iterator[None]:
        """Invoke `observer` inside `_commit_lock` for each subsequent non-empty commit in sequence order.

        When `capture` is supplied, it runs synchronously inside `_commit_lock`
        at the commit boundary before the event is queued, and its return value
        is stored on `FakeCommit.metadata` for that observer only.
        """
        token = object()
        with self._commit_lock:
            self._commit_observers.append((token, observer, capture))
        try:
            yield
        finally:
            with self._commit_lock:
                self._commit_observers = [item for item in self._commit_observers if item[0] is not token]

    @contextmanager
    def transaction_owners(
        self, resolver: Callable[[Any, str | None], str | None],
    ) -> Iterator[None]:
        """Resolve `owner` at each `run_in_transaction` call from `(fn, transaction_tag)`."""
        token = object()
        with self._commit_lock:
            self._owner_resolvers.append((token, resolver))
        try:
            yield
        finally:
            with self._commit_lock:
                self._owner_resolvers = [item for item in self._owner_resolvers if item[0] is not token]

    @contextmanager
    def on_transaction_run(
        self,
        hook: Callable[[object, Any, str | None], Any],
        *,
        prepend: bool = False,
        phase: Literal["capture", "run"] = "run",
    ) -> Iterator[None]:
        """Enter `hook(run_id, fn, transaction_tag)` around each `run_in_transaction` or `batch` invocation.

        `phase="capture"` reserves an initial FIFO phase for scope-capture observers ahead of all
        `phase="run"` hooks (including later `prepend=True` hooks) and owner resolvers. While
        entering the outermost run's capture hooks, `capture_phase_depth()` is 1; any nested run
        started during a capture hook entry sees `capture_phase_depth() >= 2`.
        """
        if phase not in ("capture", "run"):
            raise ValueError(f"unsupported transaction run hook phase: {phase!r}")
        if phase == "capture" and prepend:
            raise ValueError("capture phase does not support prepend")
        token = object()
        with self._commit_lock:
            if phase == "capture":
                self._transaction_run_capture_hooks.append((token, hook))
            elif prepend:
                self._transaction_run_hooks.insert(0, (token, hook))
            else:
                self._transaction_run_hooks.append((token, hook))
        try:
            yield
        finally:
            with self._commit_lock:
                if phase == "capture":
                    self._transaction_run_capture_hooks = [
                        item for item in self._transaction_run_capture_hooks if item[0] is not token
                    ]
                else:
                    self._transaction_run_hooks = [
                        item for item in self._transaction_run_hooks if item[0] is not token
                    ]

    def capture_phase_depth(self) -> int:
        """Return active capture-phase hook entry depth on the current thread (1 outermost, >=2 nested)."""
        return int(getattr(self._capture_phase_tls, "depth", 0))

    def _enter_transaction_run(
        self, stack: ExitStack, run_id: object, fn: Any, transaction_tag: str | None,
    ) -> None:
        with self._commit_lock:
            if not self._transaction_run_capture_hooks and not self._transaction_run_hooks:
                return
            capture_hooks = tuple(self._transaction_run_capture_hooks)
            run_hooks = tuple(self._transaction_run_hooks)
        if capture_hooks:
            prev_depth = int(getattr(self._capture_phase_tls, "depth", 0))
            self._capture_phase_tls.depth = prev_depth + 1
            try:
                for _token, hook in capture_hooks:
                    cm = hook(run_id, fn, transaction_tag)
                    if cm is not None:
                        stack.enter_context(cm)
            finally:
                self._capture_phase_tls.depth = prev_depth
        for _token, hook in run_hooks:
            cm = hook(run_id, fn, transaction_tag)
            if cm is not None:
                stack.enter_context(cm)

    def _resolve_transaction_owner(self, fn: Any, transaction_tag: str | None) -> str | None:
        with self._commit_lock:
            resolvers = tuple(self._owner_resolvers)
        for _token, resolver in reversed(resolvers):
            owner = resolver(fn, transaction_tag)
            if owner is not None:
                return owner
        return None

    def _commit_snapshot_keys(self, writes: Sequence[tuple[Any, ...]]) -> dict[str, set[Any]]:
        outbox_keys: set[tuple[Any, ...]] = set()
        outbox_auth_ids: set[str] = set()
        auth_ids: set[str] = set()
        res_ids: set[str] = set()
        gen_ids: set[str] = set()
        credit_workspaces: set[str] = set()
        entity_keys: set[tuple[str, str]] = set()
        typed_keys: set[tuple[str, tuple[Any, ...]]] = set()
        for op in writes:
            tag = op[0]
            if tag in ("insert_settle_outbox", "update_settle_outbox", "delete_settle_outbox"):
                pk = op[1]
                outbox_keys.add(pk)
                outbox_auth_ids.add(str(pk[0]))
            elif tag in ("insert_gateway_authorization", "update_gateway_authorization"):
                aid = str(op[1])
                auth_ids.add(aid)
                outbox_auth_ids.add(aid)
            elif tag == "update_reservation":
                rid = str(op[1])
                res_ids.add(rid)
                for candidate in (op[2].get("authorization_id"), self.reservations.get(rid, {}).get("authorization_id")):
                    if candidate is not None:
                        outbox_auth_ids.add(str(candidate))
            elif tag == "insert_reservation":
                record = op[1]
                res_ids.add(str(record["reservation_id"]))
                if record.get("authorization_id") is not None:
                    outbox_auth_ids.add(str(record["authorization_id"]))
            elif tag in ("insert_generation", "upsert_generation"):
                gen_ids.add(str(op[1]))
            elif tag in ("update_typed", "insert_typed_dml", "delete_typed"):
                table, pk = op[1], op[2]
                typed_keys.add((table, pk))
                if table == "tr_credit_balance":
                    credit_workspaces.add(str(pk[0]))
            elif tag in ("upsert_typed", "insert_typed"):
                table, columns, value_tuple = op[1], op[2], op[3]
                key_columns = _TYPED_PRIMARY_KEYS.get(table)
                if key_columns is not None:
                    incoming = dict(zip(columns, value_tuple, strict=True))
                    pk = tuple(incoming[col] for col in key_columns)
                else:
                    pk = (value_tuple[0], value_tuple[1])
                typed_keys.add((table, pk))
                if table == "tr_credit_balance":
                    credit_workspaces.add(str(pk[0]))
            elif tag in ("insert_entity_dml", "update_entity_dml", "delete_entity_dml"):
                entity_keys.add((str(op[1]), str(op[2])))
            elif tag in ("upsert", "delete"):
                entity_keys.add((str(op[2]), str(op[3])))
        for ws in credit_workspaces:
            entity_keys.add(("workspace", ws))
        return {
            "outbox_keys": outbox_keys,
            "outbox_auth_ids": outbox_auth_ids,
            "auth_ids": auth_ids,
            "res_ids": res_ids,
            "gen_ids": gen_ids,
            "credit_workspaces": credit_workspaces,
            "entity_keys": entity_keys,
            "typed_keys": typed_keys,
        }

    def _snapshot_commit_state(self, keys: dict[str, set[Any]]) -> dict[str, dict[Any, Any]]:
        rows_snap = {
            key: copy.copy(self.rows[key])
            for key in keys["entity_keys"]
            if key in self.rows
        }
        typed_snap: dict[tuple[str, tuple[Any, ...]], dict[str, Any]] = {}
        for table, pk in keys["typed_keys"]:
            row = self.typed.get(table, {}).get(pk)
            if row is not None:
                typed_snap[(table, pk)] = _copy_commit_row(row)
        credit_workspaces = keys["credit_workspaces"]
        if credit_workspaces:
            for pk, row in self.typed.get("tr_credit_balance", {}).items():
                if str(pk[0]) in credit_workspaces:
                    typed_snap[("tr_credit_balance", pk)] = _copy_commit_row(row)
        outbox_keys = keys["outbox_keys"]
        outbox_auth_ids = keys["outbox_auth_ids"]
        outbox_snap = (
            {
                pk: _copy_commit_row(row)
                for pk, row in self.settle_outbox.items()
                if pk in outbox_keys or str(pk[0]) in outbox_auth_ids
            }
            if (outbox_keys or outbox_auth_ids)
            else {}
        )
        return {
            "rows": rows_snap,
            "typed": typed_snap,
            "gateway_authorizations": {
                aid: _copy_commit_row(self.gateway_authorizations[aid])
                for aid in keys["auth_ids"]
                if aid in self.gateway_authorizations
            },
            "reservations": {
                rid: _copy_commit_row(self.reservations[rid])
                for rid in keys["res_ids"]
                if rid in self.reservations
            },
            "generation_records": {
                gid: _copy_commit_row(self.generation_records[gid])
                for gid in keys["gen_ids"]
                if gid in self.generation_records
            },
            "settle_outbox": outbox_snap,
        }

    def _begin_commit_observation(
        self, pending_writes: Sequence[tuple[Any, ...]]
    ) -> tuple[
        int,
        tuple[tuple[object, Callable[[FakeCommit], None], Callable[[FakeCommit], Any] | None], ...],
        tuple[tuple[Any, ...], ...],
        dict[str, set[Any]] | None,
        dict[str, dict[Any, Any]] | None,
    ]:
        self._commit_seq += 1
        seq = self._commit_seq
        observers = tuple(self._commit_observers)
        if not observers or not pending_writes:
            return seq, (), (), None, None
        writes = tuple(_copy_commit_value(op) for op in pending_writes)
        keys = self._commit_snapshot_keys(writes)
        return seq, observers, writes, keys, self._snapshot_commit_state(keys)

    def _finish_commit_observation(
        self,
        *,
        seq: int,
        version: int,
        owner: str | None,
        txn: Any,
        observers: tuple[tuple[object, Callable[[FakeCommit], None], Callable[[FakeCommit], Any] | None], ...],
        writes: tuple[tuple[Any, ...], ...],
        keys: dict[str, set[Any]] | None,
        pre_state: dict[str, dict[Any, Any]] | None,
        updated_at_writes: Sequence[tuple[str, Any, Any]],
        transaction_tag: str | None = None,
    ) -> None:
        if not observers or keys is None or pre_state is None:
            return
        event = FakeCommit(
            seq=seq,
            version=version,
            owner=owner,
            txn=txn,
            writes=writes,
            pre_state=pre_state,
            post_state=self._snapshot_commit_state(keys),
            updated_at_writes=tuple(updated_at_writes),
            transaction_tag=transaction_tag,
        )
        deliveries: list[tuple[Callable[[FakeCommit], None], FakeCommit, BaseException | None]] = []
        self._pending_commit_events.append(deliveries)
        was_delivering = self._delivering_commits
        self._delivering_commits = True
        first_error: BaseException | None = None
        try:
            for _token, obs, cap in observers:
                if cap is None:
                    deliveries.append((obs, event, None))
                    continue
                try:
                    meta = cap(event)
                except BaseException as exc:
                    deliveries.append((obs, event, exc))
                else:
                    deliveries.append((obs, replace(event, metadata=meta), None))
            if was_delivering:
                return
            while self._pending_commit_events:
                batch_deliveries = self._pending_commit_events.popleft()
                for observer, obs_event, cap_error in batch_deliveries:
                    if cap_error is not None:
                        if first_error is None:
                            first_error = cap_error
                        continue
                    try:
                        observer(obs_event)
                    except BaseException as exc:
                        if first_error is None:
                            first_error = exc
        finally:
            if not was_delivering:
                self._delivering_commits = False
        if first_error is not None:
            raise first_error

    def run_in_transaction(
        self,
        fn: Any,
        *,
        timeout_secs: float | None = None,
        transaction_tag: str | None = None,
        read_lock_mode: Any = None,
    ) -> Any:
        # timeout_secs mirrors google-cloud-spanner's Database.run_in_transaction
        # kwarg (passed by run_in_transaction_with_retry to bound the inner retry
        # to the caller's remaining wall-clock budget). The fake commits
        # synchronously, so it records the value for assertions but does not sleep.
        # read_lock_mode is recorded only: the fake already validates reads at
        # commit (versions) and holds no locks, which is the OPTIMISTIC model.
        self.last_timeout_secs = timeout_secs
        self.last_read_lock_mode = read_lock_mode
        self.transaction_tags.append(transaction_tag)
        run_id = object()
        with ExitStack() as run_stack:
            self._enter_transaction_run(run_stack, run_id, fn, transaction_tag)
            owner = self._resolve_transaction_owner(fn, transaction_tag)
            for attempt in range(50):
                txn = _FakeTransaction(self, owner=owner, transaction_tag=transaction_tag, run_id=run_id)
                try:
                    result = fn(txn)
                except Aborted as exc:
                    # Match the SDK's retry payload contract (_delay_until_retry)
                    # instead of silently accepting bare Aborted() and masking
                    # broken status adapters: errors[0] must exist, while
                    # trailing_metadata is optional (absent means default backoff).
                    cause = exc.errors[0]
                    if hasattr(cause, "trailing_metadata"):
                        dict(cause.trailing_metadata())
                    self.aborts += 1
                    continue
                except FakeAborted:
                    self.aborts += 1
                    continue
                except Exception:
                    if not txn.rolled_back:
                        txn.rollback()
                    raise
                if attempt == 0 and self._ready_barrier is not None:
                    try:
                        self._ready_barrier.wait(timeout=HANG)
                    except threading.BrokenBarrierError:
                        pass
                if self._try_commit(txn):
                    self.commits += 1
                    return result
                self.aborts += 1
            raise RuntimeError("fake spanner: exceeded retry budget")

    def _try_commit(self, txn: _FakeTransaction) -> bool:
        with self._commit_lock:
            for workspace, observed in txn.trust_event_ranges.items():
                current = {pk: row for pk, row in self.typed.get("tr_trust_event", {}).items()
                           if pk[0] == workspace}
                if current != observed:
                    return False
            for (kind, prefix), observed_range in txn.entity_prefix_reads.items():
                current_range = tuple(sorted(
                    (eid, row.version) for (row_kind, eid), row in self.rows.items()
                    if row_kind == kind and eid.startswith(prefix)
                ))
                if current_range != observed_range:
                    return False
            for key, observed in txn.read_versions.items():
                if isinstance(key, tuple) and len(key) == 3 and key[0] == "typed":
                    current_version = self.typed_versions.get((key[1], key[2]), 0)
                elif isinstance(key, tuple) and len(key) == 2 and key[0] == "res":
                    current_version = self.reservation_versions.get(key[1], 0)
                elif isinstance(key, tuple) and len(key) == 2 and key[0] == "res_auth":
                    current_version = self.reservation_auth_versions.get(key[1], 0)
                elif isinstance(key, tuple) and len(key) == 2 and key[0] == "idemp":
                    # presence-based: a same-scope insert committed since our read
                    # flips this, aborting the loser so its retry raises ALREADY_EXISTS
                    current_version = 1 if key[1] in self.reservation_idemp else 0
                elif isinstance(key, tuple) and len(key) == 2 and key[0] == "outbox":
                    current_version = self.settle_outbox_versions.get(key[1], 0)
                elif isinstance(key, tuple) and len(key) == 2 and key[0] == "outbox_auth":
                    # Range read over one authorization's outbox rows (MF2 guard
                    # count / sibling predicates): any commit touching the range
                    # since the read aborts this transaction.
                    current_version = self.settle_outbox_auth_versions.get(key[1], 0)
                elif isinstance(key, tuple) and len(key) == 2 and key[0] == "entity_kind":
                    # Paged range read over one kind's tr_entities rows: any
                    # commit touching that kind since the read aborts this
                    # transaction, so a scan-then-DELETE cannot act on a range
                    # that moved under it.
                    current_version = self.entity_kind_versions.get(key[1], 0)
                elif isinstance(key, tuple) and len(key) == 2 and key[0] == "gateway_auth":
                    current_version = self.gateway_authorization_versions.get(
                        key[1],
                        0,
                    )
                elif isinstance(key, tuple) and len(key) == 2 and key[0] == "stage_d_policy":
                    current_version = self.stage_d_policy_watermark_versions.get(
                        key[1],
                        0,
                    )
                elif isinstance(key, tuple) and len(key) == 2 and key[0] == "generation_record":
                    current_version = self.generation_record_versions.get(key[1], 0)
                else:
                    current = self.rows.get(key)
                    current_version = current.version if current is not None else 0
                if current_version != observed:
                    return False
            self._global_version += 1
            new_version = self._global_version
            commit_seq, observers, writes, snap_keys, pre_state = self._begin_commit_observation(
                txn.pending_writes
            )
            for op in txn.pending_writes:
                if op[0] == "upsert":
                    _, _table, kind, entity_id, body = op
                    self.rows[(kind, entity_id)] = _Row(body=body, version=new_version)
                    self.entity_kind_versions[kind] = new_version
                elif op[0] == "delete":
                    _, _table, kind, entity_id = op
                    self.rows.pop((kind, entity_id), None)
                    self.entity_kind_versions[kind] = new_version
                elif op[0] == "upsert_typed":
                    _, table, columns, value_tuple = op
                    _apply_upsert_typed(
                        self.typed, self.typed_versions, table, columns, value_tuple, new_version
                    )
                elif op[0] == "update_typed":  # conditional-DML write
                    _, table, pk, record = op
                    self.typed.setdefault(table, {})[pk] = record
                    self.typed_versions[(table, pk)] = new_version
                elif op[0] == "insert_typed_dml":
                    _, table, pk, record = op
                    self.typed.setdefault(table, {})[pk] = record
                    self.typed_versions[(table, pk)] = new_version
                elif op[0] == "delete_typed":
                    _, table, pk = op
                    self.typed.get(table, {}).pop(pk, None)
                    self.typed_versions.pop((table, pk), None)
                elif op[0] == "insert_reservation":
                    _, record = op
                    rid = record["reservation_id"]
                    self.reservations[rid] = record
                    self.reservation_versions[rid] = new_version
                    self.reservation_auth_versions[record["authorization_id"]] = new_version
                    scope = record.get("idempotency_scope")
                    if scope is not None:
                        self.reservation_idemp[scope] = rid
                elif op[0] in ("insert_settle_outbox", "update_settle_outbox"):
                    _, pk, record = op
                    self.settle_outbox[pk] = record
                    self.settle_outbox_versions[pk] = new_version
                    self.settle_outbox_auth_versions[pk[0]] = new_version
                elif op[0] == "delete_settle_outbox":
                    _, pk = op
                    self.settle_outbox.pop(pk, None)
                    self.settle_outbox_versions.pop(pk, None)
                    self.settle_outbox_auth_versions[pk[0]] = new_version
                elif op[0] == "update_reservation":
                    _, rid, record = op
                    self.reservations[rid] = record
                    self.reservation_versions[rid] = new_version
                elif op[0] in (
                    "insert_gateway_authorization",
                    "update_gateway_authorization",
                ):
                    _, authorization_id, record = op
                    self.gateway_authorizations[authorization_id] = record
                    self.gateway_authorization_versions[authorization_id] = new_version
                elif op[0] in (
                    "insert_stage_d_policy_watermark",
                    "update_stage_d_policy_watermark",
                ):
                    _, plane, record = op
                    self.stage_d_policy_watermarks[plane] = record
                    self.stage_d_policy_watermark_versions[plane] = new_version
                elif op[0] in ("insert_generation", "upsert_generation"):
                    _, generation_id, record = op
                    self.generation_records[generation_id] = record
                    self.generation_record_versions[generation_id] = new_version
                elif op[0] == "insert_operational_analytics_outbox":
                    self.operational_analytics_outbox.append(dict(op[1]))
                elif op[0] == "insert_analytics_outbox":
                    self.analytics_outbox.append(dict(op[1]))
                elif op[0] in ("insert_entity_dml", "update_entity_dml"):  # DML INSERT/UPDATE tr_entities
                    _, kind, entity_id, body, *rest = op
                    self.rows[(kind, entity_id)] = _Row(
                        body=body, version=new_version, updated_at=rest[0] if rest else None,
                    )
                    self.entity_kind_versions[kind] = new_version
                elif op[0] == "delete_entity_dml":  # DML DELETE from tr_entities
                    _, kind, entity_id = op
                    self.rows.pop((kind, entity_id), None)
                    self.entity_kind_versions[kind] = new_version
            self._finish_commit_observation(
                seq=commit_seq,
                version=new_version,
                owner=txn.owner,
                txn=txn,
                observers=observers,
                writes=writes,
                keys=snap_keys,
                pre_state=pre_state,
                updated_at_writes=txn.updated_at_writes,
                transaction_tag=txn.transaction_tag,
            )
            return True

    def snapshot(self, *, multi_use: bool = False, **kwargs: Any) -> _FakeSnapshot:
        # Models real Spanner: a single-use snapshot (the default) permits exactly
        # ONE read; a second read on it raises. Only multi_use=True allows many.
        # Prod bug fa9f5d4 was a single-use snapshot that grew a second read and
        # faulted live — the old fake "allowed repeated reads regardless" and hid it.
        call = dict(kwargs)
        if multi_use:
            call["multi_use"] = True
        self.snapshot_calls.append(call)
        return _FakeSnapshot(self, multi_use=multi_use)

    def batch(self, *, owner: str | None = None) -> _FakeBatch:
        return _FakeBatch(self, owner=owner)


def _holds_commit_lock(method: Any) -> Any:
    """Run a read or DML statement against state that no commit is mutating.

    Commits mutate the shared dicts under ``_commit_lock``. A statement that
    iterates them unlocked can raise "dictionary changed size during
    iteration" when a concurrent test commits mid-scan, and could observe half
    of a commit, which real Spanner never shows a reader.
    """

    @functools.wraps(method)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self.db._commit_lock:
            return method(self, *args, **kwargs)

    return wrapper


def _tracks_updated_at(method: Any) -> Any:
    """Record explicit `updated_at` writes emitted by DML statements that succeed."""

    @functools.wraps(method)
    def wrapper(self: Any, sql: str, *args: Any, **kwargs: Any) -> int:
        before_len = len(self.pending_writes)
        count = method(self, sql, *args, **kwargs)
        if len(self.pending_writes) > before_len and _sql_writes_updated_at(sql):
            for op in self.pending_writes[before_len:]:
                tag = op[0]
                if tag in ("update_typed", "insert_typed_dml"):
                    self.updated_at_writes.append((op[1], op[2], op[3].get("updated_at")))
                elif tag in ("insert_entity_dml", "update_entity_dml"):
                    self.updated_at_writes.append(
                        ("tr_entities", (op[1], op[2]), op[4] if len(op) > 4 else None)
                    )
        return int(count)

    return wrapper


class _FakeTransaction:
    def __init__(
        self,
        db: FakeSpannerDatabase,
        *,
        owner: str | None = None,
        transaction_tag: str | None = None,
        run_id: object | None = None,
    ) -> None:
        self.db = db
        self.owner: str | None = owner
        self.transaction_tag: str | None = transaction_tag
        self.run_id: object = run_id if run_id is not None else object()
        self.updated_at_writes: list[tuple[str, Any, Any]] = []
        self.read_versions: dict[tuple[str, str], int] = {}
        self.entity_prefix_reads: dict[tuple[str, str], tuple[tuple[str, int], ...]] = {}
        self.read_snapshots: dict[tuple[str, str], str | None] = {}
        # Row values pinned at FIRST read, keyed like read_versions. Real
        # Spanner read-write transactions are serializable: every statement in
        # one transaction sees ONE consistent view, and an external commit that
        # invalidates it surfaces as Aborted at commit time — never as a row
        # changing between two statements. Serving repeat reads from the pinned
        # snapshot (with _try_commit's version validation unchanged) reproduces
        # exactly that: the txn body stays self-consistent, and the conflict
        # becomes an abort-and-retry. Without this, a concurrent commit landing
        # between a plan read and its guarded DML made the guard fail MID-txn —
        # a phantom _RebalanceInvariantError real Spanner cannot produce
        # (surfaced as a rare credit-shard stress flake).
        self.row_snapshots: dict[tuple, dict | None] = {}
        # C1 NOT EXISTS must conflict even when its payment range was empty.
        self.trust_event_ranges: dict[str, dict] = {}
        self.pending_writes: list[tuple] = []
        # DML+mutation mixing is forbidden in one transaction (real Spanner
        # buffers mutations after DML and DML can't see them); fail fast if both.
        self._did_mutation = False
        self._did_dml = False
        self._in_batch = False
        self._batch_error: GoogleAPICallError | None = None
        self.rolled_back = False
        # Tables a statement of this transaction wrote PENDING_COMMIT_TIMESTAMP()
        # into. docs/design/billing-typed-counters.md §5 holds such a write the
        # transaction's last touch of its table (the emulator refuses only a
        # read of the column itself); the fake refuses any later statement on
        # the table, the stricter rule.
        self._commit_timestamp_tables: set[str] = set()
        # Whether the statement being executed carried the exclusive-scan
        # hint, and the counter rows this transaction took with one.
        self._scan_hinted = False
        self._exclusive_rows: set[tuple[str, tuple]] = set()

    def _note_release(self, table: str, pk: tuple) -> None:
        """Count a release whose row this transaction does not hold exclusively."""
        if self._scan_hinted:
            self._exclusive_rows.add((table, pk))
        elif (table, pk) not in self._exclusive_rows:
            self.db.releases_without_exclusive_lock += 1

    @_holds_commit_lock
    def execute_sql(
        self,
        sql: str,
        *,
        params: dict[str, Any] | None = None,
        param_types: Any = None,
        **rpc_options: Any,
    ) -> list[list[str]]:
        if rpc_options:
            assert 0 < rpc_options["timeout"] <= 0.5
            assert rpc_options["retry"] is None
            assert rpc_options["request_options"] == {"priority": "PRIORITY_LOW"}
        self.db.transaction_execute_sql_calls += 1
        self._refuse_after_batch_error()
        self._refuse_after_commit_timestamp(sql)
        self._scan_hinted = sql.startswith(_EXCLUSIVE_SCAN_HINT)
        sql = _without_scan_hint(sql)
        if sql.startswith("UPDATE tr_credit_balance SET reserved = reserved + @est"):
            if not sql.endswith(" THEN RETURN billing_pause_causes, pause_epoch"):
                raise ValueError("DML rows require the registered THEN RETURN columns")
            self._in_returning = True
            try:
                count = self.execute_update(sql, params=params, param_types=param_types)
            finally:
                self._in_returning = False
            if not count:
                return []
            rec = self._typed_current("tr_credit_balance", (params["ws"], params["shard"]))
            return [[rec.get("billing_pause_causes"), rec.get("pause_epoch")]]
        if sql.startswith((
            "UPDATE tr_credit_balance SET reserved = reserved - @hold",
            "UPDATE tr_credit_balance SET total_usage = total_usage + @amt",
        )):
            # release_credit and federated booking return the row's headroom
            # and debt mark (section 4.7) from the row they wrote.
            if not sql.endswith(_CREDIT_ROOM_RETURNING):
                raise ValueError("DML rows require the registered THEN RETURN columns")
            self._in_returning = True
            try:
                count = self.execute_update(sql, params=params, param_types=param_types)
            finally:
                self._in_returning = False
            if not count:
                return []
            shard = params["shard"] if "shard" in params else 0
            rec = self._typed_current("tr_credit_balance", (params["ws"], shard))
            return [[_credit_room(rec), _credit_marked(rec)]]
        if sql.startswith("UPDATE tr_key_limit SET reserved = reserved + @est"):
            # The strict reserve returns the row as it wrote it.
            if not sql.endswith(_STRICT_KEY_RETURNING):
                raise ValueError("DML rows require the registered THEN RETURN columns")
            self._in_returning = True
            try:
                count = self.execute_update(sql, params=params, param_types=param_types)
            finally:
                self._in_returning = False
            if not count:
                return []
            rec = self._typed_current("tr_key_limit", (params["kh"], 0))
            return [[rec.get(column.strip()) for column in _STRICT_KEY_RETURNING.split("RETURN", 1)[1].split(",")]]
        if sql.startswith("UPDATE tr_settle_outbox SET status=@status"):
            if not sql.endswith(" THEN RETURN reservation_id"):
                raise ValueError("DML rows require THEN RETURN")
            self._in_returning = True
            try:
                count = self.execute_update(sql, params=params, param_types=param_types)
            finally:
                self._in_returning = False
            if not count:
                return []
            rec = self._settle_outbox_current((params["aid"], params["kind"]))
            return [[rec.get("reservation_id")]]
        return _execute_sql(self.db, self, sql, params or {})

    def _pinned_read(
        self,
        version_key: tuple,
        current_version: int,
        rec: dict | None,
    ) -> dict | None:
        """First read pins version + value; repeat reads return the pin.

        Pin independently of read_versions: some INSERT handlers record an
        absence version directly without a value snapshot, and a later read
        through here must not KeyError (nor observe fresher state) for that key.
        """
        if version_key not in self.read_versions:
            self.read_versions[version_key] = current_version
        if version_key not in self.row_snapshots:
            self.row_snapshots[version_key] = dict(rec) if rec is not None else None
        snap = self.row_snapshots[version_key]
        return dict(snap) if snap is not None else None

    def _reservation_current(self, rid: str) -> dict | None:
        """In-txn view of a reservation (read-your-writes) + record read version."""
        for op in reversed(self.pending_writes):
            if op[0] == "update_reservation" and op[1] == rid:
                return dict(op[2])
            if op[0] == "insert_reservation" and op[1]["reservation_id"] == rid:
                return dict(op[1])
        return self._pinned_read(
            ("res", rid),
            self.db.reservation_versions.get(rid, 0),
            self.db.reservations.get(rid),
        )

    def _settle_outbox_current(self, pk: tuple) -> dict | None:
        """In-txn view of a settle-outbox row (read-your-writes) + read version."""
        for op in reversed(self.pending_writes):
            if op[0] == "delete_settle_outbox" and op[1] == pk:
                return None
            if op[0] in ("insert_settle_outbox", "update_settle_outbox") and op[1] == pk:
                return dict(op[2])
        return self._pinned_read(
            ("outbox", pk),
            self.db.settle_outbox_versions.get(pk, 0),
            self.db.settle_outbox.get(pk),
        )

    def _has_guarded_outbox_intent(self, authorization_id: str) -> bool:
        """Evaluate the correlated pending/dead EXISTS against the in-txn view."""
        # Range read (absence included) — record the per-authorization range
        # version so a concurrent enqueue/status-flip aborts this txn at commit.
        range_key = ("outbox_auth", authorization_id)
        if range_key not in self.read_versions:
            self.read_versions[range_key] = self.db.settle_outbox_auth_versions.get(
                authorization_id, 0
            )
        pks = set(self.db.settle_outbox)
        pks.update(
            op[1]
            for op in self.pending_writes
            if op[0]
            in (
                "insert_settle_outbox",
                "update_settle_outbox",
                "delete_settle_outbox",
            )
        )
        return any(
            rec is not None
            and rec.get("authorization_id") == authorization_id
            and rec.get("status") in GUARD_STATUSES
            for pk in pks
            if (rec := self._settle_outbox_current(pk)) is not None
        )

    def _gateway_authorization_current(
        self,
        authorization_id: str,
    ) -> dict | None:
        for op in reversed(self.pending_writes):
            if (
                op[0]
                in (
                    "insert_gateway_authorization",
                    "update_gateway_authorization",
                )
                and op[1] == authorization_id
            ):
                return dict(op[2])
        return self._pinned_read(
            ("gateway_auth", authorization_id),
            self.db.gateway_authorization_versions.get(authorization_id, 0),
            self.db.gateway_authorizations.get(authorization_id),
        )

    def _stage_d_policy_watermark_current(self, plane: str) -> dict | None:
        for op in reversed(self.pending_writes):
            if op[0] in (
                "insert_stage_d_policy_watermark",
                "update_stage_d_policy_watermark",
            ) and op[1] == plane:
                return dict(op[2])
        return self._pinned_read(
            ("stage_d_policy", plane),
            self.db.stage_d_policy_watermark_versions.get(plane, 0),
            self.db.stage_d_policy_watermarks.get(plane),
        )

    def _generation_record_current(self, generation_id: str) -> dict | None:
        for op in reversed(self.pending_writes):
            if op[0] in ("insert_generation", "upsert_generation") and op[1] == generation_id:
                return dict(op[2])
        return self._pinned_read(
            ("generation_record", generation_id),
            self.db.generation_record_versions.get(generation_id, 0),
            self.db.generation_records.get(generation_id),
        )

    def _typed_pks(self, table: str) -> list[tuple]:
        """Every primary key of a typed table this transaction can see: the
        committed rows and the rows it inserted by DML (deleted ones read None)."""
        pks = set(self.db.typed.get(table, {}))
        pks.update(
            op[2] for op in self.pending_writes if op[0] == "insert_typed_dml" and op[1] == table
        )
        return sorted(pks, key=lambda pk: tuple(str(part) for part in pk))

    def _typed_current(self, table: str, pk: tuple) -> dict | None:
        """In-txn view of a typed row for DML: sees prior DML writes
        (update_typed = read-your-writes) but NOT buffered mutations (real Spanner
        DML can't see mutations; mixing is rejected in execute_update). Records
        the read version on first read for conflict detection."""
        for op in reversed(self.pending_writes):
            if op[0] == "delete_typed" and op[1] == table and op[2] == pk:
                return None
            if op[0] in ("insert_typed_dml", "update_typed") and op[1] == table and op[2] == pk:
                return dict(op[3])
        return self._pinned_read(
            ("typed", table, pk),
            self.db.typed_versions.get((table, pk), 0),
            self.db.typed.get(table, {}).get(pk),
        )

    def _entity_current(self, kind: str, entity_id: str) -> dict[str, Any] | None:
        entity_key = (kind, entity_id)
        for op in reversed(self.pending_writes):
            if op[0] == "delete_entity_dml" and (op[1], op[2]) == entity_key:
                return None
            if op[0] in ("insert_entity_dml", "update_entity_dml") and (
                op[1],
                op[2],
            ) == entity_key:
                return {
                    "kind": kind,
                    "id": entity_id,
                    "body": op[3],
                }
        row = self.db.rows.get(entity_key)
        pinned = self._pinned_read(
            entity_key,
            row.version if row is not None else 0,
            None
            if row is None
            else {"kind": kind, "id": entity_id, "body": row.body},
        )
        return pinned

    def begin(self) -> bytes:
        # Transaction.begin(): an explicit BeginTransaction instead of the
        # inline begin on the first statement. Like the SDK, only once.
        if getattr(self, "_begun", False):
            raise ValueError("Transaction already begun")
        if self.read_versions or self.row_snapshots or self.entity_prefix_reads:
            # The SDK refuses once a statement has begun it inline.
            raise ValueError("Transaction already begun by a read")
        self._begun = True
        self.db.begin_calls += 1
        return b"fake-transaction"

    def rollback(self) -> None:
        self.pending_writes.clear()
        self.rolled_back = True
        self.db.rollback_calls += 1

    def _refuse_after_batch_error(self) -> None:
        """Refuse further statements in this transaction after any failed batch.

        This is intentionally stricter than native behavior for an unknown-column
        batch error: native refuses subsequent reads after duplicate-key and
        oversized-ID batch errors (matching this fake), allows reads after an
        unknown-column error (this fake refuses them), and allows reads after a
        successful zero-row update (matching this fake). On unchecked commit,
        native rejects duplicate-key and oversized-ID commits while committing
        the successful prefix after an unknown-column error; this fake leaves
        the successful prefix staged across all failed batches. Production
        settlement checks the batch status and rolls back on any error.
        """
        if self._batch_error is not None:
            raise self._batch_error

    def _refuse_after_commit_timestamp(self, sql: str) -> None:
        for table in self._commit_timestamp_tables:
            if re.search(rf"\b{table}\b", sql):
                raise FakeFailedPrecondition(
                    f"{table} was written with a pending commit timestamp in this transaction"
                )

    def batch_update(
        self, statements: Any, request_options: Any = None, last_statement: bool = False,
        *, retry: Any = None, timeout: Any = None,
    ) -> tuple[Status, list[int]]:
        """One RPC, ordered DML, with only the successful prefix in row_counts.

        Leave the successful prefix staged on error, just like the SDK: callers
        must raise/roll back to prevent a partial commit. Programming errors in
        the fake still raise rather than masquerading as server statuses.
        """
        self.db.transaction_batch_update_calls += 1
        self._refuse_after_batch_error()
        row_counts: list[int] = []
        self._in_batch = True
        try:
            for statement in statements:
                sql, params, types = (statement, None, None) if isinstance(statement, str) else statement
                try:
                    if "THEN RETURN" in sql.upper():
                        raise ValueError("Batch DML cannot return rows")
                    count = self.execute_update(sql, params=params, param_types=types)
                except GoogleAPICallError as exc:
                    self._batch_error = exc
                    return Status(code=exc.grpc_status_code.value[0], message=exc.message), row_counts
                row_counts.append(count)
        finally:
            self._in_batch = False
        return Status(), row_counts

    @_holds_commit_lock
    @_tracks_updated_at
    def execute_update(
        self, sql: str, *, params: dict[str, Any] | None = None, param_types: Any = None
    ) -> int:
        """Model the conditional-DML statements used by storage_gcp_counter_dml.

        Reads the typed row into the read-set (so concurrent reservers conflict
        and serialize via abort-retry), evaluates the WHERE predicate, and
        conditionally buffers the SET. Returns the modified-row count.
        """
        _validate_json_arguments(sql)
        if not self._in_batch and not getattr(self, "_in_returning", False):
            self.db.transaction_execute_update_calls += 1
        self._refuse_after_batch_error()
        if self._did_mutation:
            raise RuntimeError(
                "DML after a mutation in the same transaction — DML+mutation "
                "mixing is forbidden (see docs §5)"
            )
        self._did_dml = True
        self._refuse_after_commit_timestamp(sql)
        if not getattr(self, "_in_returning", False):
            # A THEN RETURN statement arrives here already stripped of its hint.
            self._scan_hinted = sql.startswith(_EXCLUSIVE_SCAN_HINT)
        sql = _without_scan_hint(sql)
        p = params or {}
        if sql.startswith("UPDATE tr_credit_balance SET total_credits = total_credits + @delta"):
            # storage_gcp_credit_debt's move: conditional on the headroom the
            # transaction read, so a row that is not what was read matches nothing.
            what = "credit-debt-move"
            _require_pred(sql, "WHERE workspace_id=@ws AND shard=@shard", what)
            _require_pred(sql, "AND (total_credits - total_usage - reserved) = @before", what)
            pk = (p["ws"], p["shard"])
            rec = self._typed_current("tr_credit_balance", pk)
            if rec is None or _credit_room(rec) != p["before"]:
                return 0
            new = dict(rec, total_credits=rec["total_credits"] + p["delta"], updated_at=p["now"])
            self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
            return 1
        if sql.startswith("UPDATE tr_credit_balance SET in_debt=@marked"):
            # The debt mark is set and cleared on every shard row at once.
            _require_pred(
                sql, "WHERE workspace_id=@ws AND shard>=0 AND shard<@shard_count", "credit-debt-mark",
            )
            updated = 0
            for pk in self._typed_pks("tr_credit_balance"):
                if pk[0] != p["ws"] or not 0 <= int(pk[1]) < int(p["shard_count"]):
                    continue
                rec = self._typed_current("tr_credit_balance", pk)
                if rec is None:
                    continue
                marked = p["marked"]
                if marked is not None and type(marked) is not bool:
                    raise TypeError(f"tr_credit_balance.in_debt expects bool or None, got {marked!r}")
                new = dict(rec, in_debt=marked, updated_at=p["now"])
                self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
                updated += 1
            return updated
        if "UPDATE tr_credit_balance SET total_credits = total_credits - @amt" in sql:
            _require_pred(
                sql,
                "AND (total_credits - total_usage - reserved) >= @amt",
                "guarded-workspace-debit",
            )
            pk = (p["ws"], 0)
            rec = self._typed_current("tr_credit_balance", pk)
            available = (
                rec["total_credits"] - rec["total_usage"] - rec["reserved"]
                if rec is not None
                else -1
            )
            if rec is None or available < p["amt"]:
                return 0
            new = dict(
                rec,
                total_credits=rec["total_credits"] - p["amt"],
                updated_at=p["now"],
            )
            self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
            return 1
        if "UPDATE tr_credit_balance SET total_usage = total_usage + @amt" in sql:
            # Federated settlement's usage booking: UNCONDITIONAL by design.
            # The spend already happened on a peer plane while this one was
            # unreachable; a headroom predicate here would lose the debit.
            # Negative available balance is the honest ledger.
            _require_pred(sql, "WHERE workspace_id = @ws AND shard = 0", "federated-usage-booking")
            pk = (p["ws"], 0)
            rec = self._typed_current("tr_credit_balance", pk)
            if rec is None:
                return 0
            new = dict(rec, total_usage=rec["total_usage"] + p["amt"])
            self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
            return 1
        if "UPDATE tr_credit_balance SET total_credits = total_credits + @amount" in sql:
            _require_pred(sql, "WHERE workspace_id=@ws AND shard=@shard", "credit-top-up")
            # Tracked by storage_gcp_credit_shard_admin / storage_gcp_counters;
            # dropping it silently stops stamping the column this fake then
            # happily reproduces from p["now"].
            _require_pred(sql, "source_updated_at=@now", "credit-top-up")
            pk = (p["ws"], p["shard"])
            rec = self._typed_current("tr_credit_balance", pk)
            if rec is None:
                return 0
            new = dict(
                rec,
                total_credits=rec["total_credits"] + p["amount"],
                source_updated_at=p["now"],
                updated_at=p["now"],
            )
            self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
            return 1
        if "UPDATE tr_credit_balance SET total_credits=total_credits-@move" in sql:
            _require_pred(
                sql,
                "(total_credits-total_usage-reserved)>=@move",
                "credit-rebalance-donor",
            )
            pk = (p["ws"], p["donor"])
            rec = self._typed_current("tr_credit_balance", pk)
            available = (
                rec["total_credits"] - rec["total_usage"] - rec["reserved"]
                if rec is not None
                else -1
            )
            if rec is None or available < p["move"]:
                return 0
            new = dict(rec, total_credits=rec["total_credits"] - p["move"])
            self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
            return 1
        if "UPDATE tr_credit_balance SET total_credits=total_credits+@move" in sql:
            _require_pred(
                sql,
                "WHERE workspace_id=@ws AND shard=@target",
                "credit-rebalance-target",
            )
            pk = (p["ws"], p["target"])
            rec = self._typed_current("tr_credit_balance", pk)
            if rec is None:
                return 0
            new = dict(rec, total_credits=rec["total_credits"] + p["move"])
            self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
            return 1
        if "INSERT INTO tr_credit_balance (workspace_id, shard, total_credits, total_usage, reserved, updated_at)" in sql:
            # Federated settlement's recreate-on-missing path: a fixed shard 0
            # with total_usage seeded to the booked amount, no source_updated_at.
            pk = (p["ws"], 0)
            if pk in self.db.typed.get("tr_credit_balance", {}):
                raise FakeAlreadyExists(f"tr_credit_balance/{pk}")
            record = dict(_TYPED_DEFAULTS["tr_credit_balance"])
            record.update(
                {
                    "workspace_id": p["ws"],
                    "shard": 0,
                    "total_credits": 0,
                    "total_usage": p["amt"],
                    "reserved": 0,
                    "updated_at": p["now"],
                }
            )
            self.pending_writes.append(("insert_typed_dml", "tr_credit_balance", pk, record))
            return 1
        if sql.startswith("INSERT INTO tr_credit_balance"):
            pk = (p["ws"], p["shard"])
            if pk in self.db.typed.get("tr_credit_balance", {}):
                raise FakeAlreadyExists(f"tr_credit_balance/{pk}")
            version_key = ("typed", "tr_credit_balance", pk)
            if version_key not in self.read_versions:
                self.read_versions[version_key] = 0
            record = dict(_TYPED_DEFAULTS["tr_credit_balance"])
            record.update(
                {
                    "workspace_id": p["ws"],
                    "shard": p["shard"],
                    "total_credits": p["total"],
                    "source_updated_at": p["now"],
                    "updated_at": p["now"],
                }
            )
            self.pending_writes.append(("insert_typed_dml", "tr_credit_balance", pk, record))
            return 1
        if "UPDATE tr_credit_balance SET reserved = reserved + @est" in sql:
            pk = (p["ws"], p["shard"])
            rec = self._typed_current("tr_credit_balance", pk)
            if rec is None:
                return 0
            # A row marked in debt refuses (section 4.7). Evaluated only where
            # the statement says so, as Spanner would: the frozen-main oracles
            # run statements written before the mark existed.
            if _CREDIT_NOT_MARKED in sql and _credit_marked(rec):
                return 0
            if "ARRAY_LENGTH(billing_pause_causes)" in sql:
                # Evaluate the emitted predicate, including its operator/literals,
                # independently of billing_paused_row. Native acceptance also
                # exercises this GoogleSQL against the emulator's ARRAY column.
                predicate = sql.split(" >= @est AND ", 1)[1].removeprefix(
                    _CREDIT_NOT_MARKED.removeprefix("AND ") + " AND "
                )
                causes = rec.get("billing_pause_causes")
                with sqlite3.connect(":memory:") as conn:
                    conn.create_function("ARRAY_LENGTH", 1,
                                         lambda value: None if value is None else len(json.loads(value)))
                    allowed = conn.execute(
                        "SELECT " + predicate.replace("billing_pause_causes", ":causes"),
                        {"causes": None if causes is None else json.dumps(causes)},
                    ).fetchone()[0]
                if not allowed:
                    return 0
            if (rec["total_credits"] - rec["total_usage"] - rec["reserved"]) >= p["est"]:
                new = dict(rec, reserved=rec["reserved"] + p["est"])
                self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
                return 1
            return 0
        if sql.startswith("UPDATE tr_credit_balance SET trust_tier=@trust_tier"):
            updated = 0
            for pk, committed in self.db.typed.get("tr_credit_balance", {}).items():
                if pk[0] != p["pk"] or not 0 <= int(pk[1]) < int(p["shard_count"]):
                    continue
                rec = self._typed_current("tr_credit_balance", pk) or committed
                new = dict(
                    rec,
                    trust_tier=p["trust_tier"],
                    trust_computed_at=p["trust_computed_at"],
                )
                self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
                updated += 1
            return updated
        if sql.startswith(
            "UPDATE tr_credit_balance SET trust_reconciled_through=@watermark "
            "WHERE workspace_id=@workspace_id"
        ):
            # The tier job's watermark replication: every shard row of one
            # workspace, active or not.
            updated = 0
            for pk, committed in self.db.typed.get("tr_credit_balance", {}).items():
                if pk[0] != p["workspace_id"]:
                    continue
                rec = self._typed_current("tr_credit_balance", pk) or committed
                new = dict(rec, trust_reconciled_through=p["watermark"])
                self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
                updated += 1
            return updated
        if sql.startswith("INSERT INTO tr_trust_event"):
            pk = (p["workspace_id"], p["event_id"])
            existing_rows = self.db.typed.get("tr_trust_event", {}).values()
            duplicate_reference = any(
                row.get("provider") == p["provider"]
                and row.get("kind") == p["kind"]
                and (
                    (
                        p["kind"] == "payment"
                        and p.get("original_payment_ref") is not None
                        and row.get("original_payment_ref")
                        == p["original_payment_ref"]
                    )
                    or (
                        p["kind"] != "payment"
                        and p.get("adverse_ref") is not None
                        and row.get("adverse_ref") == p["adverse_ref"]
                    )
                )
                for row in existing_rows
            )
            if duplicate_reference:
                return 0
            if pk in self.db.typed.get("tr_trust_event", {}):
                # A concurrent grant can commit after our absent receipt read.
                # Real Spanner aborts that stale read/write transaction. Keep
                # genuine duplicate inserts as AlreadyExists on a fresh read.
                marker = ("stripe_event", p["event_id"])
                current = self.db.rows.get(marker)
                if (marker in self.read_versions and current is not None
                        and self.read_versions[marker] != current.version):
                    raise FakeAborted()
                raise FakeAlreadyExists(f"tr_trust_event/{pk}")
            record = dict(p)
            self.pending_writes.append(("insert_typed_dml", "tr_trust_event", pk, record))
            return 1
        if sql.startswith("INSERT INTO tr_trust_inbox"):
            pk = (p["provider"], p["adverse_ref"])
            if self._typed_current("tr_trust_inbox", pk) is not None:
                return 0
            self.pending_writes.append(
                ("insert_typed_dml", "tr_trust_inbox", pk, dict(p))
            )
            return 1
        if sql.startswith("UPDATE tr_trust_inbox SET payload=@payload WHERE"):
            pk = (p["provider"], p["adverse_ref"])
            rec = self._typed_current("tr_trust_inbox", pk)
            if rec is None:
                return 0
            self.pending_writes.append(
                ("update_typed", "tr_trust_inbox", pk, dict(rec, payload=p["payload"]))
            )
            return 1
        if sql.startswith("DELETE FROM tr_trust_inbox"):
            pk = (p["provider"], p["adverse_ref"])
            if self._typed_current("tr_trust_inbox", pk) is None:
                return 0
            self.pending_writes.append(("delete_typed", "tr_trust_inbox", pk))
            return 1
        if sql.startswith("UPDATE tr_trust_event SET amount_micro=@amount_micro"):
            pk = (p["workspace_id"], p["event_id"])
            rec = self._typed_current("tr_trust_event", pk)
            if (
                rec is None
                or rec.get("provider") != p["provider"]
                or rec.get("adverse_ref") != p["adverse_ref"]
            ):
                return 0
            new = dict(
                rec,
                amount_micro=p["amount_micro"],
                occurred_at=p["occurred_at"],
                recorded_at=p["recorded_at"],
                provider_subtype=p["provider_subtype"],
                lifecycle_status=p["lifecycle_status"],
                provider_ordering_watermark=p["provider_ordering_watermark"],
            )
            self.pending_writes.append(("update_typed", "tr_trust_event", pk, new))
            return 1
        if sql.startswith("UPDATE tr_trust_event SET occurred_at=@occurred_at, provider_subtype="):
            # Stamp-only restamp of an adverse fact on a later same-status Event
            # (storage_gcp_trust.apply_adverse_trust_event_tx, adverse_restamp_wins).
            pk = (p["workspace_id"], p["event_id"])
            rec = self._typed_current("tr_trust_event", pk)
            if (
                rec is None
                or rec.get("provider") != p["provider"]
                or rec.get("adverse_ref") != p["adverse_ref"]
            ):
                return 0
            new = dict(
                rec,
                occurred_at=p["occurred_at"],
                provider_subtype=p["provider_subtype"],
                provider_ordering_watermark=p["provider_ordering_watermark"],
            )
            self.pending_writes.append(("update_typed", "tr_trust_event", pk, new))
            return 1
        if sql.startswith("UPDATE tr_trust_event SET recovered_micro=recovered_micro+"):
            pk = (p["workspace_id"], p["event_id"])
            rec = self._typed_current("tr_trust_event", pk)
            if rec is None or int(rec.get("unrecovered_micro") or 0) < p["amount"]:
                return 0
            remaining = int(rec.get("unrecovered_micro") or 0) - p["amount"]
            new = dict(
                rec,
                recovered_micro=int(rec.get("recovered_micro") or 0) + p["amount"],
                unrecovered_micro=remaining,
                debit_status="debited" if remaining == 0 else "partial",
            )
            self.pending_writes.append(("update_typed", "tr_trust_event", pk, new))
            return 1
        if sql.startswith("UPDATE tr_trust_event SET recovered_micro=@recovered_micro"):
            pk = (p["workspace_id"], p["event_id"])
            rec = self._typed_current("tr_trust_event", pk)
            if rec is None or rec.get("kind") != "payment":
                return 0
            new = dict(
                rec,
                recovered_micro=p["recovered_micro"],
                unrecovered_micro=p["unrecovered_micro"],
                recovery_target=p["recovery_target"],
                cumulative_refunded=p["cumulative_refunded"],
                debit_status=p["debit_status"],
            )
            self.pending_writes.append(("update_typed", "tr_trust_event", pk, new))
            return 1
        if sql.startswith("UPDATE tr_trust_event SET recovery_target=@recovery_target"):
            pk = (p["workspace_id"], p["event_id"])
            rec = self._typed_current("tr_trust_event", pk)
            if rec is None or rec.get("kind") != p["kind"]:
                return 0
            new = dict(
                rec,
                recovery_target=p["recovery_target"],
                cumulative_refunded=p["cumulative_refunded"],
                debit_status=p["debit_status"],
                unrecovered_micro=p["unrecovered_micro"],
            )
            self.pending_writes.append(("update_typed", "tr_trust_event", pk, new))
            return 1
        if sql.startswith("UPDATE tr_credit_balance SET trust_tier=0"):
            updated = 0
            for pk in self.db.typed.get("tr_credit_balance", {}):
                if pk[0] != p["pk"] or not 0 <= int(pk[1]) < int(p["shard_count"]):
                    continue
                rec = self._typed_current("tr_credit_balance", pk)
                if rec is None:
                    continue
                new = dict(
                    rec,
                    trust_tier=0,
                    trust_latched_at=rec.get("trust_latched_at") or p["now"],
                    billing_pause_causes=list(p["causes"]),
                    pause_epoch=int(rec.get("pause_epoch") or 0) + 1,
                    updated_at=p["now"],
                )
                self.pending_writes.append(
                    ("update_typed", "tr_credit_balance", pk, new)
                )
                updated += 1
            return updated
        if sql.startswith("UPDATE tr_credit_balance SET trust_latched_at=COALESCE"):
            updated = 0
            for pk in self.db.typed.get("tr_credit_balance", {}):
                if pk[0] != p["pk"] or not 0 <= int(pk[1]) < int(p["shard_count"]):
                    continue
                rec = self._typed_current("tr_credit_balance", pk)
                if rec is None:
                    continue
                new = dict(
                    rec,
                    trust_latched_at=rec.get("trust_latched_at") or p["now"],
                    updated_at=p["now"],
                )
                self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
                updated += 1
            return updated
        if sql.startswith("UPDATE tr_credit_balance SET billing_pause_causes=@causes"):
            updated = 0
            for pk in self.db.typed.get("tr_credit_balance", {}):
                if pk[0] != p["pk"] or not 0 <= int(pk[1]) < int(p["shard_count"]):
                    continue
                rec = self._typed_current("tr_credit_balance", pk)
                if rec is None:
                    continue
                new = dict(
                    rec,
                    billing_pause_causes=list(p["causes"]),
                    pause_epoch=int(rec.get("pause_epoch") or 0) + 1,
                    updated_at=p["now"],
                )
                self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
                updated += 1
            return updated
        if sql.startswith("UPDATE tr_credit_balance SET total_credits=total_credits-@amount"):
            pk = (p["ws"], p["shard"])
            rec = self._typed_current("tr_credit_balance", pk)
            available = (
                int(rec["total_credits"]) - int(rec["total_usage"]) - int(rec["reserved"])
                if rec is not None
                else -1
            )
            if rec is None or available < p["amount"]:
                return 0
            new = dict(rec, total_credits=rec["total_credits"] - p["amount"])
            if "now" in p:
                new["updated_at"] = p["now"]
            self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
            return 1
        if (
            sql.startswith("UPDATE tr_entities SET body=TO_JSON_STRING(JSON_SET")
            and "'$.billing_paused'" in sql
        ):
            _require_pred(sql, "updated_at=@now", "workspace-pause-update")
            rec = self._entity_current("workspace", p["workspace_id"])
            if rec is None:
                return 0
            body = json.loads(rec["body"])
            body["billing_paused"] = p["paused"]
            body["billing_pause_causes"] = json.loads(p["causes_json"])
            body["billing_pause_reason"] = p["reason"]
            # Carry the bound updated_at as the optional 5th tuple element so commits preserve it.
            self.pending_writes.append(
                (
                    "update_entity_dml",
                    "workspace",
                    p["workspace_id"],
                    json.dumps(body, separators=(",", ":"), sort_keys=True),
                    p["now"],
                )
            )
            return 1
        if sql.startswith(
            "UPDATE tr_credit_balance SET reserved = reserved, total_usage = total_usage "
        ):
            # lock_credit_release_statement: takes the row's lock for the
            # release that follows it and writes the row back unchanged. It
            # matches exactly the rows that release can match, apart from the
            # release's own tr_trust_event condition.
            what = "credit-release-lock"
            _require_pred(sql, "WHERE workspace_id=@ws AND shard=@shard AND reserved >= @hold", what)
            _require_pred(sql, _CREDIT_NOT_MARKED, what)
            if set(p) != {"hold", "ws", "shard"}:
                raise AssertionError(f"{what}: unexpected parameters {sorted(p)}")
            self.db.credit_release_locks += 1
            if self._scan_hinted:
                self._exclusive_rows.add(("tr_credit_balance", (p["ws"], p["shard"])))
            rec = self._typed_current("tr_credit_balance", (p["ws"], p["shard"]))
            if rec is None or rec["reserved"] < p["hold"] or _credit_marked(rec):
                return 0
            return 1
        if "UPDATE tr_credit_balance SET reserved = reserved - @hold" in sql:
            _require_pred(
                sql, "workspace_id=@ws AND shard=@shard AND reserved >= @hold", "credit-release"
            )
            self._note_release("tr_credit_balance", (p["ws"], p["shard"]))
            if "NOT EXISTS" in sql:
                _require_pred(
                    sql,
                    "AND (@hold <= @actual OR NOT EXISTS (SELECT 1 FROM tr_trust_event "
                    "WHERE workspace_id=@ws AND kind='payment' AND unrecovered_micro>0))",
                    "credit-release-no-debt",
                )
                # A marked row is released by release_credit, which repays debt
                # first. Evaluated only where the statement says so (frozen-main
                # oracles run statements written before the mark existed).
                if _CREDIT_NOT_MARKED in sql:
                    marked = self._typed_current("tr_credit_balance", (p["ws"], p["shard"]))
                    if marked is not None and _credit_marked(marked):
                        return 0
                if p["hold"] > p["actual"]:
                    debts = _execute_sql(
                        self.db, self,
                        "SELECT event_id FROM tr_trust_event "
                        "WHERE workspace_id=@pk AND kind='payment' AND unrecovered_micro>0",
                        {"pk": p["ws"]},
                    )
                    if debts:
                        return 0
            pk = (p["ws"], p["shard"])
            rec = self._typed_current("tr_credit_balance", pk)
            # mirrors the `AND reserved >= @hold` guard: underflow = 0-row no-op
            if rec is None or rec["reserved"] < p["hold"]:
                return 0
            new = dict(
                rec,
                reserved=rec["reserved"] - p["hold"],
                total_usage=rec["total_usage"] + p["actual"],
            )
            self.pending_writes.append(("update_typed", "tr_credit_balance", pk, new))
            return 1
        if "UPDATE tr_key_limit SET reserved = reserved + @est" in sql:
            if "limit_micro IS NULL" in sql:
                _require_pred(sql, "key_hash=@kh AND shard=0", "strict-budget")
                pk = (p["kh"], 0)
                rec = self._typed_current("tr_key_limit", pk)
                if rec is None or (p["is_byok"] and not rec["include_byok"]):
                    return 0
                held = rec["reserved"]
                used = rec["usage"] + (rec["byok_usage"] if rec["include_byok"] else 0)
                if rec["limit_micro"] is not None and used + held + p["est"] > rec["limit_micro"]:
                    return 0
                for prefix in ("day", "week", "month"):
                    if f"{prefix}_floor" not in p:
                        continue
                    _require_pred(sql, "- reserved >= @est)", "strict-window-hold")
                    _require_pred(sql, f"{prefix}_limit_micro", "strict-window-limit")
                    limit = rec.get(f"{prefix}_limit_micro")
                    started = rec.get(f"{prefix}_start")
                    used = int(rec.get(f"{prefix}_usage", 0)) if started is not None and started >= p[f"{prefix}_floor"] else 0
                    if limit is not None and used + held + p["est"] > limit:
                        return 0
                self.pending_writes.append(("update_typed", "tr_key_limit", pk, dict(rec, reserved=held + p["est"])))
                return 1
            pk = (p["kh"], p["shard"])
            rec = self._typed_current("tr_key_limit", pk)
            if rec is None or rec["limit_micro"] is None:
                return 0  # missing or uncapped (limit_micro IS NOT NULL fails)
            if p["is_byok"] and not rec["include_byok"]:
                return 0  # BYOK excluded from the cap
            included_byok = rec["byok_usage"] if rec["include_byok"] else 0
            avail = rec["limit_micro"] - rec["usage"] - included_byok - rec["reserved"]
            if avail >= p["est"]:
                new = dict(rec, reserved=rec["reserved"] + p["est"])
                self.pending_writes.append(("update_typed", "tr_key_limit", pk, new))
                return 1
            return 0
        if sql.startswith("UPDATE tr_earnings_balance SET total_earned"):
            pk = (p["user_id"], 0)
            rec = self._typed_current("tr_earnings_balance", pk)
            if rec is None:
                return 0
            new = dict(
                rec,
                total_earned=rec["total_earned"] + p["amount"],
                updated_at=p.get("now", dt.datetime.now(dt.UTC)),
            )
            self.pending_writes.append(("update_typed", "tr_earnings_balance", pk, new))
            return 1
        if sql.startswith(
            "UPDATE tr_earnings_balance SET total_transferred = total_transferred - @amount"
        ):
            _require_pred(
                sql,
                "AND total_transferred >= @amount",
                "earnings-cashout-release",
            )
            pk = (p["user_id"], 0)
            rec = self._typed_current("tr_earnings_balance", pk)
            if rec is None or rec["total_transferred"] < p["amount"]:
                return 0
            new = dict(
                rec,
                total_transferred=rec["total_transferred"] - p["amount"],
                updated_at=p["now"],
            )
            self.pending_writes.append(("update_typed", "tr_earnings_balance", pk, new))
            return 1
        if sql.startswith(
            "UPDATE tr_earnings_balance SET total_transferred = total_transferred + @amount"
        ) and "AND (total_earned - total_transferred) >= @amount" not in sql:
            pk = (p["user_id"], 0)
            rec = self._typed_current("tr_earnings_balance", pk)
            if rec is None:
                return 0
            new = dict(
                rec,
                total_transferred=rec["total_transferred"] + p["amount"],
                updated_at=p["now"],
            )
            self.pending_writes.append(("update_typed", "tr_earnings_balance", pk, new))
            return 1
        if sql.startswith("UPDATE tr_earnings_balance SET total_transferred"):
            _require_pred(
                sql,
                "AND (total_earned - total_transferred) >= @amount",
                "guarded-earnings-transfer",
            )
            pk = (p["user_id"], 0)
            rec = self._typed_current("tr_earnings_balance", pk)
            if rec is None or rec["total_earned"] - rec["total_transferred"] < p["amount"]:
                return 0
            new = dict(
                rec,
                total_transferred=rec["total_transferred"] + p["amount"],
                updated_at=p["now"],
            )
            self.pending_writes.append(("update_typed", "tr_earnings_balance", pk, new))
            return 1
        if sql.startswith("INSERT INTO tr_earnings_balance"):
            pk = (p["user_id"], 0)
            if self._typed_current("tr_earnings_balance", pk) is not None:
                raise FakeAlreadyExists(f"tr_earnings_balance/{pk}")
            record = dict(
                _TYPED_DEFAULTS["tr_earnings_balance"],
                user_id=p["user_id"],
                shard=0,
                total_earned=p.get("amount", 0),
                updated_at=p.get("now", dt.datetime.now(dt.UTC)),
            )
            self.pending_writes.append(("insert_typed_dml", "tr_earnings_balance", pk, record))
            return 1
        if sql.startswith("UPDATE tr_user_lifetime_topup"):
            pk = (p["user_id"],)
            rec = self._typed_current("tr_user_lifetime_topup", pk)
            if rec is None:
                return 0
            new = dict(
                rec,
                total_microdollars=rec["total_microdollars"] + p["amount"],
                updated_at=p["now"],
            )
            self.pending_writes.append(("update_typed", "tr_user_lifetime_topup", pk, new))
            return 1
        if sql.startswith("INSERT INTO tr_user_lifetime_topup"):
            pk = (p["user_id"],)
            if self._typed_current("tr_user_lifetime_topup", pk) is not None:
                raise FakeAlreadyExists(f"tr_user_lifetime_topup/{pk}")
            record = {
                "user_id": p["user_id"],
                "total_microdollars": p["amount"],
                "updated_at": p["now"],
            }
            self.pending_writes.append(("insert_typed_dml", "tr_user_lifetime_topup", pk, record))
            return 1
        if sql.startswith(("INSERT INTO tr_credit_movement", "INSERT OR IGNORE INTO tr_credit_movement")):
            pk = (p["account_id"], p["movement_id"])
            if self._typed_current("tr_credit_movement", pk) is not None:
                if sql.startswith("INSERT OR IGNORE"):
                    return 0
                # A concurrent writer can commit the marker and movement after
                # our absent marker read. Real Spanner aborts that stale
                # read-write transaction. Keep genuine duplicate inserts as
                # AlreadyExists on a fresh read (or within the same txn).
                in_pending = any(
                    op[0] == "insert_typed_dml"
                    and op[1] == "tr_credit_movement"
                    and op[2] == pk
                    for op in self.pending_writes
                )
                marker = ("stripe_event", p["movement_id"])
                current = self.db.rows.get(marker)
                if (
                    not in_pending
                    and pk in self.db.typed.get("tr_credit_movement", {})
                    and marker in self.read_versions
                    and current is not None
                    and self.read_versions[marker] != current.version
                ):
                    raise FakeAborted()
                raise FakeAlreadyExists(f"tr_credit_movement/{pk}")
            # Strict on purpose: created_at is NOT a commit-timestamp column,
            # so real Spanner requires a client TIMESTAMP param here. A writer
            # that omits it (or writes PENDING_COMMIT_TIMESTAMP()) must fail
            # in the fake exactly as it would in prod.
            if "PENDING_COMMIT_TIMESTAMP" in sql:
                raise FakeFailedPrecondition(
                    "tr_credit_movement.created_at: allow_commit_timestamp is not set"
                )
            record = {
                "account_id": p["account_id"],
                "movement_id": p["movement_id"],
                "kind": p["kind"],
                "amount_microdollars": p["amount"],
                "counterparty_account_id": p["counterparty"],
                "custom_model_id": p.get("custom_model_id", p.get("app_id")),
                "authorization_id": p["authorization_id"],
                "created_at": p["created_at"],
            }
            self.pending_writes.append(("insert_typed_dml", "tr_credit_movement", pk, record))
            return 1
        if sql.startswith("DELETE FROM tr_credit_movement"):
            pk = (p["account_id"], p["movement_id"])
            if self._typed_current("tr_credit_movement", pk) is None:
                return 0
            self.pending_writes.append(("delete_typed", "tr_credit_movement", pk))
            return 1
        if sql.startswith("UPDATE tr_key_limit SET usage = usage, "):
            # lock_key_row_statement: takes one key row exclusively for the
            # Pool key hold or settle that reads and writes it next. It
            # assigns each cell that write rewrites to itself, and nothing else.
            what = "pool-key-lock"
            assigned = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
            if assigned != _POOL_KEY_LOCK_ASSIGNMENTS:
                raise AssertionError(f"{what}: unexpected assignments {assigned!r}")
            _require_pred(sql, "WHERE key_hash=@kh AND shard=@shard", what)
            if set(p) != {"kh", "shard"}:
                raise AssertionError(f"{what}: unexpected parameters {sorted(p)}")
            pk = (p["kh"], p["shard"])
            if self._scan_hinted:
                self._exclusive_rows.add(("tr_key_limit", pk))
            return 0 if self._typed_current("tr_key_limit", pk) is None else 1
        if sql.startswith("UPDATE tr_key_limit SET usage=@usage, day_start=@daily, "):
            # A Pool key hold or settle writing back the rows it locked and
            # read: usage and window usage only, never reserved or a limit.
            what = "pool-key-write"
            _require_pred(sql, "WHERE key_hash=@kh AND shard=@shard", what)
            assigned = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
            if "reserved" in assigned or "limit" in assigned:
                raise AssertionError(f"{what}: writes a column it must not")
            pk = (p["kh"], p["shard"])
            self._note_release("tr_key_limit", pk)
            rec = self._typed_current("tr_key_limit", pk)
            if rec is None:
                return 0
            new = dict(
                rec,
                usage=p["usage"],
                day_start=p["daily"],
                day_usage=p["daily_usage"],
                week_start=p["weekly"],
                week_usage=p["weekly_usage"],
                month_start=p["monthly"],
                month_usage=p["monthly_usage"],
            )
            self.pending_writes.append(("update_typed", "tr_key_limit", pk, new))
            return 1
        if "UPDATE tr_key_limit " in sql and "reserved = reserved - @hold" in sql:
            _require_pred(sql, "key_hash=@kh AND shard=@shard AND reserved >= @hold", "key-release")
            pk = (p["kh"], p["shard"])
            self._note_release("tr_key_limit", pk)
            rec = self._typed_current("tr_key_limit", pk)
            if rec is None:
                return 0
            count, new = _execute_key_release_sql(sql, p, rec)
            if count != 1:
                return count
            self.pending_writes.append(("update_typed", "tr_key_limit", pk, new))
            return 1
        if sql.startswith("INSERT INTO tr_reservation"):
            rid = p["reservation_id"]
            if rid in self.db.reservations:
                raise FakeAlreadyExists(rid)  # duplicate PK
            res_key = ("res", rid)
            if res_key not in self.read_versions:
                self.read_versions[res_key] = self.db.reservation_versions.get(rid, 0)
            scope = p.get("idempotency_scope")
            if scope is not None:
                if scope in self.db.reservation_idemp:
                    raise FakeAlreadyExists(scope)  # unique-index conflict (committed)
                idemp_key = ("idemp", scope)
                if idemp_key not in self.read_versions:
                    self.read_versions[idemp_key] = 0  # observed absent
            record = dict(p)
            if "PENDING_COMMIT_TIMESTAMP()" in sql:
                # The commit's own timestamp, which nothing in the fake reads:
                # the sentinel the module's COMMIT_TIMESTAMP mutations store.
                record["created_at"] = _SpannerModule.COMMIT_TIMESTAMP
                self._commit_timestamp_tables.add("tr_reservation")
            record["settled"] = False
            record["settled_usage_type"] = None
            record["actual_micro"] = None
            record["terminal_at"] = None
            self.pending_writes.append(("insert_reservation", record))
            return 1
        if sql.startswith("UPDATE tr_reservation SET expires_at=GREATEST"):
            _require_pred(
                sql,
                "expires_at=GREATEST(expires_at,@renewed_expires_at)",
                "stage-d-heartbeat-renewal",
            )
            _require_pred(
                sql,
                "WHERE reservation_id=@rid AND settled=false",
                "stage-d-heartbeat-renewal",
            )
            rec = self._reservation_current(p["rid"])
            if rec is None or rec.get("settled"):
                return 0
            new = dict(
                rec,
                expires_at=max(
                    _utc_datetime(rec["expires_at"]),
                    _utc_datetime(p["renewed_expires_at"]),
                ),
            )
            self.pending_writes.append(("update_reservation", p["rid"], new))
            return 1
        if (
            sql.startswith("UPDATE tr_reservation SET terminal_at=@terminal_at")
            and "IN UNNEST" in sql
        ):
            _require_pred(
                sql,
                "reservation_id IN UNNEST(@ids)",
                "reservation-terminal-backfill",
            )
            _require_pred(
                sql,
                "AND settled AND terminal_at IS NULL",
                "reservation-terminal-backfill",
            )
            _require_pred(
                sql,
                "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox o",
                "reservation-terminal-backfill",
            )
            _require_pred(
                sql,
                "o.authorization_id = tr_reservation.authorization_id",
                "reservation-terminal-backfill",
            )
            _require_pred(
                sql,
                f"o.status IN ({_GUARD_STATUS_SQL})",
                "reservation-terminal-backfill",
            )
            ids = p.get("ids")
            if not isinstance(ids, list):
                raise AssertionError("reservation-terminal-backfill requires an @ids array binding")
            updated = 0
            for rid in ids:
                rec = self._reservation_current(str(rid))
                if (
                    rec is None
                    or not rec.get("settled")
                    or rec.get("terminal_at") is not None
                    or self._has_guarded_outbox_intent(str(rec.get("authorization_id")))
                ):
                    continue
                new = dict(rec, terminal_at=p["terminal_at"])
                self.pending_writes.append(("update_reservation", str(rid), new))
                updated += 1
            return updated
        if "UPDATE tr_reservation SET settled=true" in sql:
            _require_pred(sql, "reservation_id=@rid AND settled=false", "reservation-claim")
            expiry_guarded = "reap_now" in p
            if expiry_guarded:
                _require_pred(
                    sql,
                    "AND expires_at < @reap_now",
                    "reservation-claim-expiry",
                )
            guarded = "terminal_at = IF" in sql
            if guarded:
                _require_pred(
                    sql,
                    "terminal_at = IF(EXISTS (SELECT 1 FROM tr_settle_outbox o",
                    "reservation-claim-retention",
                )
                _require_pred(
                    sql,
                    "o.authorization_id = tr_reservation.authorization_id",
                    "reservation-claim-retention",
                )
                _require_pred(
                    sql,
                    f"o.status IN ({_GUARD_STATUS_SQL})",
                    "reservation-claim-retention",
                )
            else:
                _require_pred(
                    sql,
                    "settled_usage_type=@sut, terminal_at=@terminal_at",
                    "reservation-claim-retention-unguarded",
                )
            rec = self._reservation_current(p["rid"])
            if (
                rec is None
                or rec["settled"]
                or (
                    expiry_guarded
                    and (
                        rec.get("expires_at") is None
                        or _utc_datetime(rec["expires_at"])
                        >= _utc_datetime(p["reap_now"])
                    )
                )
            ):
                return 0  # missing or already-claimed (replay)
            if "async_hash" in p:
                _require_pred(sql, "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox a "
                              "WHERE a.authorization_id = tr_reservation.authorization_id", "async-claim-not-exists")
                _require_pred(sql, "AND a.status IN ('pending', 'dead') "
                              "AND a.async_version=1 AND (@async_hash IS NULL OR "
                              "(a.intent_kind=@async_kind AND "
                              "(a.payload_hash!=@async_hash OR a.actual_cost_micro!=@actual))))",
                              "async-money-fence")
                aid = rec["authorization_id"]
                self.read_versions.setdefault(("outbox_auth", aid),
                                               self.db.settle_outbox_auth_versions.get(aid, 0))
                for kind in ("settle", "refund"):
                    frozen = self._settle_outbox_current((aid, kind))
                    if frozen and frozen.get("status") in {"pending", "dead"} and frozen.get("async_version") == 1 and (
                        p["async_hash"] is None or (kind == p["async_kind"] and (
                            frozen.get("payload_hash") != p["async_hash"]
                            or frozen["actual_cost_micro"] != p["actual"]))
                    ):
                        return 0
            terminal_at = p["terminal_at"]
            if guarded and self._has_guarded_outbox_intent(str(rec["authorization_id"])):
                terminal_at = None
            new = dict(
                rec,
                settled=True,
                settled_usage_type=p["sut"],
                actual_micro=p["actual"],
                terminal_at=terminal_at,
            )
            self.pending_writes.append(("update_reservation", p["rid"], new))
            return 1
        if re.match(r"UPDATE tr_(gateway_authorization|reservation) SET terminal_at=IF\(EXISTS", sql):
            table = sql.split()[1]
            key = "reservation_id" if table == "tr_reservation" else "authorization_id"
            sibling = (
                "EXISTS (SELECT 1 FROM tr_settle_outbox s WHERE s.authorization_id=@aid "  # noqa: S608
                f"AND s.intent_kind != @kind AND s.status IN ({_GUARD_STATUS_SQL}))"
            )
            _require_pred(sql, f"SET terminal_at=IF({sibling}, NULL, @now)", "done-retention")
            _require_pred(sql, f"WHERE {key}=@record_id AND IF({sibling}, terminal_at IS NOT NULL, "  # noqa: S608
                          "settled=true AND terminal_at IS NULL AND NOT EXISTS "
                          "(SELECT 1 FROM tr_settle_outbox o "
                          f"WHERE o.authorization_id = {table}.authorization_id "
                          f"AND o.status IN ({_GUARD_STATUS_SQL})))", "done-retention")
            siblings = _execute_sql(self.db, self,
                "SELECT COUNT(*) FROM tr_settle_outbox WHERE authorization_id=@aid "  # noqa: S608
                f"AND intent_kind != @kind AND status IN ({_GUARD_STATUS_SQL})", p)[0][0]
            rec = (self._reservation_current(p["record_id"]) if table == "tr_reservation"
                   else self._gateway_authorization_current(p["record_id"]))
            if rec is None:
                return 0
            if siblings:
                if rec.get("terminal_at") is None:
                    return 0
                terminal_at = None
            else:
                if (not rec.get("settled") or rec.get("terminal_at") is not None
                    or self._has_guarded_outbox_intent(str(rec["authorization_id"]))):
                    return 0
                terminal_at = p["now"]
            operation = "update_reservation" if table == "tr_reservation" else "update_gateway_authorization"
            self.pending_writes.append((operation, p["record_id"], dict(rec, terminal_at=terminal_at)))
            return 1
        if sql.startswith("UPDATE tr_reservation SET terminal_at=@terminal_at"):
            _require_pred(
                sql,
                "reservation_id=@rid AND settled=true AND terminal_at IS NULL",
                "reservation-complete",
            )
            guarded = "tr_settle_outbox" in sql
            if guarded:
                _require_pred(
                    sql,
                    "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox o",
                    "reservation-complete-retention",
                )
                _require_pred(
                    sql,
                    "o.authorization_id = tr_reservation.authorization_id",
                    "reservation-complete-retention",
                )
                _require_pred(
                    sql,
                    f"o.status IN ({_GUARD_STATUS_SQL})",
                    "reservation-complete-retention",
                )
            rec = self._reservation_current(p["rid"])
            if rec is None or not rec.get("settled") or rec.get("terminal_at") is not None:
                return 0
            if guarded and self._has_guarded_outbox_intent(str(rec["authorization_id"])):
                return 0
            new = dict(rec, terminal_at=p["terminal_at"])
            self.pending_writes.append(("update_reservation", p["rid"], new))
            return 1
        if sql.startswith("UPDATE tr_reservation SET terminal_at=NULL") and "aid" in p:
            normalized = " ".join(sql.split())
            prefix = "UPDATE tr_reservation SET terminal_at=NULL WHERE "
            if not normalized.startswith(prefix):
                raise FakeInvalidArgument(f"unexpected reservation admission SQL: {sql!r}")
            where_clause = normalized.removeprefix(prefix)
            conjuncts = _split_top_level(where_clause, " AND ")
            zero_reap_pred = (
                "(settled=false OR EXISTS (SELECT 1 FROM tr_gateway_authorization "
                "WHERE authorization_id=@aid AND settled=true "
                "AND zero_reap_at IS NOT NULL AND finalized_generation_id IS NULL))"
            )
            allowed_conjuncts = {
                "reservation_id=@rid",
                "authorization_id=@aid",
                "settled=false",
                zero_reap_pred,
            }
            for conjunct in conjuncts:
                if conjunct not in allowed_conjuncts:
                    raise FakeInvalidArgument(
                        f"unsupported reservation admission predicate: {conjunct!r}"
                    )
            if "reservation_id=@rid" not in conjuncts:
                raise FakeInvalidArgument(f"unsupported reservation admission SQL: {sql!r}")
            if "settled=false" not in conjuncts and zero_reap_pred not in conjuncts:
                raise AssertionError(
                    "async-admission query missing load-bearing predicate: 'settled=false'"
                )
            rec = self._reservation_current(p["rid"])
            if rec is None:
                return 0
            if "authorization_id=@aid" in conjuncts and rec.get("authorization_id") != p["aid"]:
                return 0
            if "settled=false" in conjuncts and rec.get("settled"):
                return 0
            if zero_reap_pred in conjuncts and rec.get("settled"):
                auth_rec = self._gateway_authorization_current(p["aid"])
                if (
                    auth_rec is None
                    or not auth_rec.get("settled")
                    or auth_rec.get("zero_reap_at") is None
                    or auth_rec.get("finalized_generation_id") is not None
                ):
                    return 0
            self.pending_writes.append(("update_reservation", p["rid"], dict(rec, terminal_at=None)))
            return 1
        if sql.startswith("UPDATE tr_reservation SET terminal_at=NULL"):
            _require_pred(
                sql,
                "reservation_id=@rid AND terminal_at IS NOT NULL",
                "reservation-clear",
            )
            rec = self._reservation_current(p["rid"])
            if rec is None or rec.get("terminal_at") is None:
                return 0
            new = dict(rec, terminal_at=None)
            self.pending_writes.append(("update_reservation", p["rid"], new))
            return 1
        if sql.startswith("INSERT INTO tr_gateway_authorization"):
            authorization_id = p["authorization_id"]
            if authorization_id in self.db.gateway_authorizations:
                raise FakeAlreadyExists(authorization_id)
            version_key = ("gateway_auth", authorization_id)
            if version_key not in self.read_versions:
                self.read_versions[version_key] = 0
            record = dict(p)
            record["settled"] = False
            record["terminal_at"] = None
            self.pending_writes.append(("insert_gateway_authorization", authorization_id, record))
            return 1
        if sql.startswith("INSERT INTO tr_stage_d_policy_watermark"):
            plane = str(p["plane"])
            if self._stage_d_policy_watermark_current(plane) is not None:
                raise FakeAlreadyExists(plane)
            record = dict(p)
            record["highest_sequence"] = int(p["sequence"])
            self.pending_writes.append(
                ("insert_stage_d_policy_watermark", plane, record)
            )
            return 1
        if sql.startswith("UPDATE tr_stage_d_policy_watermark"):
            _require_pred(
                sql,
                "WHERE plane=@plane AND highest_sequence<@sequence",
                "stage-d-policy-watermark-guard",
            )
            plane = str(p["plane"])
            rec = self._stage_d_policy_watermark_current(plane)
            if rec is None or int(rec["highest_sequence"]) >= int(p["sequence"]):
                return 0
            self.pending_writes.append(
                (
                    "update_stage_d_policy_watermark",
                    plane,
                    dict(
                        rec,
                        highest_sequence=int(p["sequence"]),
                        updated_at=p["updated_at"],
                    ),
                )
            )
            return 1
        if sql.startswith("UPDATE tr_gateway_authorization SET heartbeat_seq=@seq"):
            _require_pred(
                sql,
                "started_at=IF((@seq=1 OR @confirm_open) AND started_at IS NULL,@started_at,started_at)",
                "stage-d-heartbeat-write-once-start",
            )
            _require_pred(
                sql,
                "selected_endpoint_id=IF(@seq=1 AND selected_endpoint_id IS NULL,@selected_endpoint_id,selected_endpoint_id)",
                "stage-d-heartbeat-write-once-endpoint",
            )
            _require_pred(
                sql,
                "WHERE authorization_id=@authorization_id AND settled=false",
                "stage-d-heartbeat-guard",
            )
            _require_pred(
                sql,
                "AND COALESCE(heartbeat_seq,0)<@seq",
                "stage-d-heartbeat-sequence-guard",
            )
            authorization_id = p["authorization_id"]
            rec = self._gateway_authorization_current(authorization_id)
            if (
                rec is None
                or rec.get("settled")
                or int(rec.get("heartbeat_seq") or 0) >= int(p["seq"])
            ):
                return 0
            new = dict(
                rec,
                heartbeat_seq=int(p["seq"]),
                heartbeat_at=p["heartbeat_at"],
                heartbeat_hash=p["heartbeat_hash"],
                delivered_usage=p["delivered_usage"],
            )
            if (int(p["seq"]) == 1 or p["confirm_open"]) and new.get("started_at") is None:
                new["started_at"] = p["started_at"]
            if int(p["seq"]) == 1:
                if new.get("selected_endpoint_id") is None:
                    new["selected_endpoint_id"] = p["selected_endpoint_id"]
            self.pending_writes.append(
                ("update_gateway_authorization", authorization_id, new)
            )
            return 1
        if sql.startswith("INSERT INTO tr_generation"):
            generation_id = str(p["generation_id"])
            if len(generation_id) > 128:
                raise FakeFailedPrecondition(
                    "Value of type STRING cannot exceed 128 characters for generation_id"
                )
            if any(
                op[0] in ("insert_generation", "upsert_generation") and op[1] == generation_id
                for op in self.pending_writes
            ):
                raise FakeAlreadyExists(generation_id)
            version_key = ("generation_record", generation_id)
            if generation_id in self.db.generation_records:
                if (
                    version_key in self.read_versions
                    and self.read_versions[version_key]
                    != self.db.generation_record_versions.get(generation_id, 0)
                ):
                    raise FakeAborted()
                raise FakeAlreadyExists(generation_id)
            # A blind insert records no read: only a transaction that read the
            # row first is validated at commit. Tests restore
            # ``generation_records`` by name between runs, so an absent row can
            # still have a version; a literal "absent is version 0" here would
            # abort every later insert of that id.
            self.pending_writes.append(("insert_generation", generation_id, dict(p)))
            return 1
        if sql.startswith("INSERT OR UPDATE INTO tr_generation"):
            generation_id = str(p["generation_id"])
            self.pending_writes.append(("upsert_generation", generation_id, dict(p)))
            return 1
        if sql.startswith("INSERT INTO tr_analytics_outbox"):
            self.pending_writes.append(("insert_analytics_outbox", dict(p)))
            return 1
        if sql.startswith("INSERT INTO tr_operational_analytics_outbox"):
            self.pending_writes.append(
                ("insert_operational_analytics_outbox", dict(p))
            )
            return 1
        if sql.startswith("UPDATE tr_gateway_authorization SET settled=true, payload="):
            _require_pred(
                sql,
                "WHERE authorization_id=@authorization_id AND settled=false",
                "authorization-finalize-guard",
            )
            authorization_id = p["authorization_id"]
            rec = self._gateway_authorization_current(authorization_id)
            if rec is None or rec.get("settled"):
                return 0
            settled_payload = p["payload"]
            if "payload=TO_JSON_STRING(" in sql:
                expression = sql.split("payload=", 1)[1].split(
                    ", finalization_outcome=", 1,
                )[0]
                settled_payload = _evaluate_authorization_json(expression, rec, p)
            new = dict(
                rec,
                settled=True,
                payload=settled_payload,
                finalization_outcome=p.get("finalization_outcome"),
                finalized_cost_microdollars=p.get("finalized_cost_microdollars"),
                gateway_request_id=p.get("gateway_request_id"),
            )
            self.pending_writes.append(("update_gateway_authorization", authorization_id, new))
            return 1
        if sql.startswith("UPDATE tr_gateway_authorization SET zero_reap_at=PENDING_COMMIT_TIMESTAMP()"):
            expected_sql = (
                "UPDATE tr_gateway_authorization "
                "SET zero_reap_at=PENDING_COMMIT_TIMESTAMP() "
                "WHERE authorization_id=@authorization_id AND settled=true "
                "AND zero_reap_at IS NULL AND finalized_generation_id IS NULL"
            )
            if " ".join(sql.split()) != expected_sql:
                raise FakeInvalidArgument(f"unexpected zero-reap mark UPDATE: {sql!r}")
            authorization_id = p["authorization_id"]
            rec = self._gateway_authorization_current(authorization_id)
            if (
                rec is None
                or not rec.get("settled")
                or rec.get("zero_reap_at") is not None
                or rec.get("finalized_generation_id") is not None
            ):
                return 0
            new = dict(
                rec,
                zero_reap_at=self.db.current_timestamp(),
            )
            self.pending_writes.append(("update_gateway_authorization", authorization_id, new))
            self._commit_timestamp_tables.add("tr_gateway_authorization")
            return 1
        if (
            sql.startswith("UPDATE tr_gateway_authorization SET ")
            and "finalized_generation_id=" in sql
        ):
            normalized = " ".join(sql.split())
            if " WHERE " not in normalized:
                raise FakeInvalidArgument(f"zero-reap UPDATE missing WHERE clause: {sql!r}")
            head, where_clause = normalized.split(" WHERE ", 1)
            set_clause = head.removeprefix("UPDATE tr_gateway_authorization SET ").strip()
            assignments = _split_top_level(set_clause, ",")
            allowed_assignments = {
                "payload": "payload=@payload",
                "finalized_generation_id": "finalized_generation_id=@finalized_generation_id",
                "gateway_request_id": (
                    "gateway_request_id=COALESCE(gateway_request_id, @gateway_request_id)"
                ),
            }
            seen_cols: set[str] = set()
            for assignment in assignments:
                if "=" not in assignment:
                    raise FakeInvalidArgument(f"malformed zero-reap UPDATE assignment: {assignment!r}")
                col = assignment.split("=", 1)[0].strip()
                if col in seen_cols:
                    raise FakeInvalidArgument(f"duplicate column assignment in UPDATE: {col}")
                seen_cols.add(col)
                expected = allowed_assignments.get(col)
                if expected is None or assignment != expected:
                    raise FakeInvalidArgument(
                        f"unsupported zero-reap UPDATE assignment: {assignment!r}"
                    )
            if seen_cols != set(allowed_assignments):
                missing = sorted(set(allowed_assignments) - seen_cols)
                raise FakeInvalidArgument(f"missing zero-reap UPDATE assignments: {missing}")
            predicates = set(_split_top_level(where_clause.strip(), " AND "))
            allowed = {
                "authorization_id=@authorization_id",
                "settled=true",
                "zero_reap_at IS NOT NULL",
                "finalized_generation_id IS NULL",
            }
            if predicates - allowed or "authorization_id=@authorization_id" not in predicates:
                raise FakeInvalidArgument(
                    f"unexpected zero-reap settle WHERE clause: {where_clause!r}"
                )
            authorization_id = p["authorization_id"]
            rec = self._gateway_authorization_current(authorization_id)
            if (
                rec is None
                or ("settled=true" in predicates and not rec.get("settled"))
                or ("zero_reap_at IS NOT NULL" in predicates and rec.get("zero_reap_at") is None)
                or (
                    "finalized_generation_id IS NULL" in predicates
                    and rec.get("finalized_generation_id") is not None
                )
            ):
                return 0
            finalized_generation_id = p["finalized_generation_id"]
            if finalized_generation_id is not None and len(str(finalized_generation_id)) > 128:
                raise FakeFailedPrecondition(
                    "Value of type STRING cannot exceed 128 characters for finalized_generation_id"
                )
            gateway_request_id = rec.get("gateway_request_id")
            if gateway_request_id is None:
                gateway_request_id = p.get("gateway_request_id")
            if gateway_request_id is not None and len(str(gateway_request_id)) > 37:
                raise FakeFailedPrecondition(
                    "Value of type STRING cannot exceed 37 characters for gateway_request_id"
                )
            new = dict(
                rec,
                payload=p["payload"],
                finalized_generation_id=finalized_generation_id,
                gateway_request_id=gateway_request_id,
            )
            self.pending_writes.append(("update_gateway_authorization", authorization_id, new))
            return 1
        if sql.startswith("UPDATE tr_gateway_authorization SET terminal_at=@terminal_at"):
            _require_pred(
                sql,
                "AND settled=true AND terminal_at IS NULL",
                "authorization-complete",
            )
            guarded = "tr_settle_outbox" in sql
            if guarded:
                _require_pred(
                    sql,
                    "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox o",
                    "authorization-complete-retention",
                )
                _require_pred(
                    sql,
                    "o.authorization_id = tr_gateway_authorization.authorization_id",
                    "authorization-complete-retention",
                )
                _require_pred(
                    sql,
                    f"o.status IN ({_GUARD_STATUS_SQL})",
                    "authorization-complete-retention",
                )
            authorization_id = p["authorization_id"]
            rec = self._gateway_authorization_current(authorization_id)
            if rec is None or not rec.get("settled") or rec.get("terminal_at") is not None:
                return 0
            if guarded and self._has_guarded_outbox_intent(authorization_id):
                return 0
            new = dict(rec, terminal_at=p["terminal_at"])
            self.pending_writes.append(("update_gateway_authorization", authorization_id, new))
            return 1
        if sql.startswith("UPDATE tr_gateway_authorization SET terminal_at=NULL"):
            _require_pred(
                sql,
                "authorization_id=@authorization_id AND terminal_at IS NOT NULL",
                "authorization-clear",
            )
            authorization_id = p["authorization_id"]
            rec = self._gateway_authorization_current(authorization_id)
            if rec is None or rec.get("terminal_at") is None:
                return 0
            new = dict(rec, terminal_at=None)
            self.pending_writes.append(("update_gateway_authorization", authorization_id, new))
            return 1
        if sql.startswith("INSERT OR IGNORE INTO tr_entities"):
            entity_key = (p["kind"], p["id"])
            present = entity_key in self.db.rows
            for op in reversed(self.pending_writes):
                if op[0] in ("insert_entity_dml", "update_entity_dml") and (
                    op[1], op[2]
                ) == entity_key:
                    present = True
                    break
            if present:
                return 0
            self.pending_writes.append(
                ("insert_entity_dml", p["kind"], p["id"], p["body"], p.get("now"))
            )
            return 1
        if sql.startswith("INSERT INTO tr_entities"):
            entity_key = (p["kind"], p["id"])
            if any(
                op[0] == "insert_entity_dml" and (op[1], op[2]) == entity_key
                for op in self.pending_writes
            ):
                raise FakeAlreadyExists(f"{p['kind']}/{p['id']}")
            if entity_key in self.db.rows:
                if entity_key in self.read_versions and self.read_versions[entity_key] != self.db.rows[entity_key].version:
                    # A row appeared after a missing-row read in this txn.
                    # Real Spanner invalidates that snapshot and retries.
                    raise FakeAborted()
                raise FakeAlreadyExists(f"{p['kind']}/{p['id']}")  # duplicate PK
            if entity_key not in self.read_versions:
                self.read_versions[entity_key] = 0  # observed absent
            self.pending_writes.append(("insert_entity_dml", p["kind"], p["id"], p["body"], p.get("now")))
            return 1
        if sql.startswith("UPDATE tr_entities SET body=@body"):
            entity_key = (p["kind"], p["id"])
            # read-your-writes within the txn, else committed
            pending = None
            for op in reversed(self.pending_writes):
                if (
                    op[0] in ("insert_entity_dml", "update_entity_dml")
                    and (op[1], op[2]) == entity_key
                ):
                    pending = op
                    break
            if pending is None:
                if entity_key not in self.read_versions:
                    self.read_versions[entity_key] = (
                        self.db.rows[entity_key].version if entity_key in self.db.rows else 0
                    )
                if entity_key not in self.db.rows:
                    return 0  # no such row
            self.pending_writes.append(("update_entity_dml", p["kind"], p["id"], p["body"], p.get("now")))
            return 1
        if sql.startswith("DELETE FROM tr_entities"):
            entity_key = (p["kind"], p["id"])
            # Read-your-writes inside the txn, else committed state — the same
            # ordering the UPDATE branch above uses.
            present: bool | None = None
            for op in reversed(self.pending_writes):
                if op[0] in ("insert_entity_dml", "update_entity_dml") and (
                    (op[1], op[2]) == entity_key
                ):
                    present = True
                    break
                if op[0] == "delete_entity_dml" and (op[1], op[2]) == entity_key:
                    present = False
                    break
            if present is None:
                # The delete's predicate reads the row, so the row joins the
                # read set: a concurrent commit that inserts or rewrites it
                # since this read must abort us rather than let a stale "it
                # wasn't there" stand.
                if entity_key not in self.read_versions:
                    self.read_versions[entity_key] = (
                        self.db.rows[entity_key].version if entity_key in self.db.rows else 0
                    )
                present = entity_key in self.db.rows
            self.pending_writes.append(("delete_entity_dml", p["kind"], p["id"]))
            return 1 if present else 0
        if sql.startswith("INSERT INTO tr_settle_outbox"):
            pk = (p["authorization_id"], p["intent_kind"])
            if pk in self.db.settle_outbox:
                raise FakeAlreadyExists(str(pk))  # duplicate PK
            vkey = ("outbox", pk)
            if vkey not in self.read_versions:
                self.read_versions[vkey] = self.db.settle_outbox_versions.get(pk, 0)
            record = dict(p)
            # Production defines this as a generated stored column. The fake
            # only needs the same non-null/range contract, not FarmHash parity.
            shard_source = f"{p['authorization_id']}#{p['intent_kind']}".encode()
            record["queue_shard"] = sum(shard_source) % 16
            self.pending_writes.append(("insert_settle_outbox", pk, record))
            return 1
        if sql.startswith("UPDATE tr_settle_outbox SET settle_origin="):  # enqueue refresh
            # SQL-SENSITIVE (codex #113 finding 1): assert every load-bearing
            # predicate — including the PK key — is present, so a dropped predicate
            # FAILS a test (real Spanner would update every matching row, not the
            # single pk the fake derives from params).
            _require_pred(
                sql, "authorization_id=@authorization_id AND intent_kind=@intent_kind", "refresh"
            )
            _require_pred(sql, "status='pending'", "refresh")
            if getattr(self.db, "expect_async_refresh_fence", False):
                _require_pred(sql, "AND async_version IS NULL", "async-refresh-fence")
            async_fence = "async_version IS NULL" in sql
            _require_pred(sql, "leased_until IS NULL OR leased_until < @now", "refresh")
            pk = (p["authorization_id"], p["intent_kind"])
            rec = self._settle_outbox_current(pk)
            if rec is None or rec["status"] != "pending" or (async_fence and rec.get("async_version") is not None):
                return 0
            leased = rec.get("leased_until")
            if leased is not None and leased >= p["now"]:
                return 0  # actively leased -> refresh is a no-op (finding 2 fix)
            new = dict(rec)
            for col in (
                "settle_origin",
                "reservation_id",
                "actual_cost_micro",
                "selected_endpoint_id",
                "model_id",
                "selected_usage_type",
                "settle_body",
            ):
                new[col] = p[col]
            if (
                new.get("auto_refill_status") is None
                and p.get("auto_refill_workspace_id") is not None
            ):
                new["auto_refill_workspace_id"] = p["auto_refill_workspace_id"]
                new["auto_refill_status"] = "pending"
                new["auto_refill_next_attempt_at"] = p["now"]
                new["auto_refill_enqueued_at"] = p["now"]
                new["auto_refill_updated_at"] = p["now"]
            new["updated_at"] = p["now"]
            self.pending_writes.append(("update_settle_outbox", pk, new))
            return 1
        if sql.startswith("UPDATE tr_settle_outbox SET actual_cost_micro="):
            _require_pred(sql, "authorization_id=@aid AND intent_kind=@kind", "corrective-rewrite")
            _require_pred(sql, "status='pending'", "corrective-rewrite")
            _require_pred(sql, "lease_owner=@lease_owner", "corrective-rewrite")
            pk = (p["aid"], p["kind"])
            rec = self._settle_outbox_current(pk)
            if rec is None or rec.get("status") != "pending":
                return 0
            if rec.get("lease_owner") != p["lease_owner"]:
                return 0
            new = dict(
                rec,
                actual_cost_micro=p["actual_cost_micro"],
                settle_body=p["settle_body"],
                updated_at=p["now"],
            )
            self.pending_writes.append(("update_settle_outbox", pk, new))
            return 1
        if sql.startswith(
            "UPDATE tr_settle_outbox SET auto_refill_workspace_id=@workspace_id"
        ):
            _require_pred(sql, "authorization_id=@aid", "auto-attach")
            _require_pred(sql, "intent_kind='settle'", "auto-attach")
            _require_pred(sql, "auto_refill_status IS NULL", "auto-attach")
            pk = (p["aid"], "settle")
            rec = self._settle_outbox_current(pk)
            if rec is None or rec.get("auto_refill_status") is not None:
                return 0
            new = dict(
                rec,
                auto_refill_workspace_id=p["workspace_id"],
                auto_refill_status="pending",
                auto_refill_attempts=0,
                auto_refill_last_error=None,
                auto_refill_next_attempt_at=p["next_at"],
                auto_refill_lease_owner=None,
                auto_refill_leased_until=None,
                auto_refill_enqueued_at=p["now"],
                auto_refill_updated_at=p["now"],
                auto_refill_terminal_at=None,
            )
            self.pending_writes.append(("update_settle_outbox", pk, new))
            return 1
        if sql.startswith(
            "UPDATE tr_settle_outbox SET auto_refill_lease_owner=@owner"
        ):
            _require_pred(sql, "authorization_id=@aid AND intent_kind='settle'", "auto-claim")
            _require_pred(sql, "auto_refill_status='pending'", "auto-claim")
            _require_pred(
                sql,
                "auto_refill_leased_until IS NULL OR auto_refill_leased_until < @now",
                "auto-claim",
            )
            _require_pred(sql, "auto_refill_next_attempt_at <= @now", "auto-claim")
            pk = (p["aid"], "settle")
            rec = self._settle_outbox_current(pk)
            if rec is None or rec.get("auto_refill_status") != "pending":
                return 0
            due = rec.get("auto_refill_next_attempt_at")
            if due is None or _utc_datetime(due) > _utc_datetime(p["now"]):
                return 0
            leased = rec.get("auto_refill_leased_until")
            if leased is not None and leased >= p["now"]:
                return 0
            new = dict(
                rec,
                auto_refill_lease_owner=p["owner"],
                auto_refill_leased_until=p["lease"],
                auto_refill_updated_at=p["now"],
            )
            self.pending_writes.append(("update_settle_outbox", pk, new))
            return 1
        if sql.startswith("UPDATE tr_settle_outbox SET auto_refill_status=@status"):
            _require_pred(sql, "authorization_id=@aid", "auto-resolve")
            _require_pred(sql, "intent_kind='settle'", "auto-resolve")
            _require_pred(sql, "auto_refill_status='pending'", "auto-resolve")
            _require_pred(sql, "auto_refill_lease_owner=@lease_owner", "auto-resolve")
            pk = (p["aid"], "settle")
            rec = self._settle_outbox_current(pk)
            if rec is None or rec.get("auto_refill_status") != "pending":
                return 0
            if rec.get("auto_refill_lease_owner") != p["lease_owner"]:
                return 0
            new = dict(
                rec,
                auto_refill_status=p["status"],
                auto_refill_attempts=p["attempts"],
                auto_refill_last_error=p["error"],
                auto_refill_next_attempt_at=p["next_at"],
                auto_refill_lease_owner=None,
                auto_refill_leased_until=None,
                auto_refill_updated_at=p["now"],
                auto_refill_terminal_at=p["terminal_at"],
            )
            self.pending_writes.append(("update_settle_outbox", pk, new))
            return 1
        if sql.startswith("UPDATE tr_settle_outbox SET lease_owner=@owner"):  # claim
            _require_pred(sql, "authorization_id=@aid AND intent_kind=@kind", "claim")
            _require_pred(sql, "status='pending'", "claim")
            _require_pred(sql, "leased_until IS NULL OR leased_until < @now", "claim")
            pk = (p["aid"], p["kind"])
            rec = self._settle_outbox_current(pk)
            if rec is None or rec["status"] != "pending":
                return 0
            leased = rec.get("leased_until")
            if leased is not None and leased >= p["now"]:
                return 0  # still held by a live lease
            new = dict(rec, lease_owner=p["owner"], leased_until=p["lease"], updated_at=p["now"])
            self.pending_writes.append(("update_settle_outbox", pk, new))
            return 1
        if sql.startswith("UPDATE tr_settle_outbox SET lease_owner=NULL, leased_until=NULL, "
                          "updated_at=@now WHERE"):  # release a deferred claim
            _require_pred(sql, "authorization_id=@aid AND intent_kind=@kind", "release")
            _require_pred(sql, "status='pending'", "release")
            _require_pred(sql, "AND lease_owner=@owner", "release")
            pk = (p["aid"], p["kind"])
            rec = self._settle_outbox_current(pk)
            # SQL equality with a NULL owner matches no row.
            if (p.get("owner") is None or rec is None or rec["status"] != "pending"
                    or rec.get("lease_owner") != p["owner"]):
                return 0
            new = dict(rec, lease_owner=None, leased_until=None, updated_at=p["now"])
            self.pending_writes.append(("update_settle_outbox", pk, new))
            return 1
        if sql.startswith("UPDATE tr_settle_outbox SET status='pending'"):  # park
            _require_pred(sql, "authorization_id=@aid AND intent_kind=@kind", "park")
            _require_pred(sql, "AND status='pending' AND attempts=@attempts", "park")
            _require_pred(
                sql,
                "(@lease_owner IS NULL AND lease_owner IS NULL) OR "
                "(@lease_owner IS NOT NULL AND lease_owner=@lease_owner)",
                "park",
            )
            pk = (p["aid"], p["kind"])
            rec = self._settle_outbox_current(pk)
            if rec is None or rec["status"] != "pending":
                return 0
            if int(rec.get("attempts", 0) or 0) != int(p["attempts"]):
                return 0
            owner = rec.get("lease_owner")
            if owner != p.get("lease_owner"):
                return 0
            new = dict(
                rec,
                status="pending",
                attempts=rec.get("attempts", 0),
                last_error=p["err"],
                next_attempt_at=p["next_at"],
                lease_owner=None,
                leased_until=None,
                updated_at=p["now"],
            )
            self.pending_writes.append(("update_settle_outbox", pk, new))
            return 1
        if sql.startswith("DELETE FROM tr_settle_outbox"):  # purge done
            _require_pred(sql, "WHERE status='done'", "purge_done")
            _require_pred(sql, "AND updated_at < @cutoff", "purge_done")
            deleted = 0
            for pk, rec in list(self.db.settle_outbox.items()):
                vkey = ("outbox", pk)
                if vkey not in self.read_versions:
                    self.read_versions[vkey] = self.db.settle_outbox_versions.get(pk, 0)
                if rec.get("status") == "done" and rec.get("updated_at") < p["cutoff"]:
                    self.pending_writes.append(("delete_settle_outbox", pk))
                    deleted += 1
            return deleted
        if sql.startswith("UPDATE tr_settle_outbox SET status=@status"):  # mark
            _require_pred(sql, "authorization_id=@aid AND intent_kind=@kind", "mark")
            _require_pred(sql, "status='pending'", "mark")
            _require_pred(
                sql,
                "(@lease_owner IS NULL AND lease_owner IS NULL) OR "
                "(@lease_owner IS NOT NULL AND lease_owner=@lease_owner)",
                "mark",
            )
            pk = (p["aid"], p["kind"])
            rec = self._settle_outbox_current(pk)
            if rec is None or rec["status"] != "pending":
                return 0
            owner = rec.get("lease_owner")
            if owner != p.get("lease_owner"):
                return 0
            if "AND reservation_id=@rid" in sql and (
                rec.get("reservation_id") is None or rec.get("reservation_id") != p["rid"]
            ):
                return 0
            if "attempts=COALESCE(attempts, 0)+1" in sql:
                _require_pred(sql, "attempts=COALESCE(attempts, 0)+1", "done-attempts")
                _require_pred(sql, "last_error=NULL, next_attempt_at=NULL, lease_owner=NULL, "
                              "leased_until=NULL, updated_at=@now, terminal_at=@now, settle_body=NULL",
                              "done-fields")
                p = dict(p, attempts=int(rec.get("attempts") or 0) + 1, err=None,
                         next_at=None, terminal_at=p["now"], done=True)
            new = dict(
                rec,
                status=p["status"],
                attempts=p["attempts"],
                last_error=p["err"],
                next_attempt_at=p["next_at"],
                lease_owner=None,
                leased_until=None,
                updated_at=p["now"],
                terminal_at=p["terminal_at"],
                settle_body=None if p["done"] else rec.get("settle_body"),
            )
            self.pending_writes.append(("update_settle_outbox", pk, new))
            return 1
        if sql.startswith("UPDATE tr_trust_backfill SET history_start=@history_start"):
            # Marker upsert, first half: the five-column identity is the WHERE.
            for column in _TYPED_PRIMARY_KEYS["tr_trust_backfill"]:
                _require_pred(sql, f"{column}=@{column}", "trust-marker-update")
            pk = tuple(p[column] for column in _TYPED_PRIMARY_KEYS["tr_trust_backfill"])
            rec = self._typed_current("tr_trust_backfill", pk)
            if rec is None:
                return 0
            new = dict(
                rec,
                history_start=p["history_start"],
                closed_through=p["closed_through"],
                consistency_delay_seconds=p["consistency_delay_seconds"],
                unmatched_count=p["unmatched_count"],
                semantic_mismatch_count=p["semantic_mismatch_count"],
                completed_at=p["completed_at"],
            )
            self.pending_writes.append(("update_typed", "tr_trust_backfill", pk, new))
            return 1
        if sql.startswith("INSERT INTO tr_trust_backfill ("):
            # Marker upsert, second half. Real Spanner raises AlreadyExists on a
            # duplicate key; the CHECK constraints are modelled so a marker that
            # claims completion with outstanding counts fails here as it would
            # in production.
            pk = tuple(p[column] for column in _TYPED_PRIMARY_KEYS["tr_trust_backfill"])
            if self._typed_current("tr_trust_backfill", pk) is not None:
                raise FakeAlreadyExists(f"tr_trust_backfill/{pk}")
            if p["completed_at"] is not None and (
                p["unmatched_count"] != 0 or p["semantic_mismatch_count"] != 0
            ):
                raise FakeFailedPrecondition("tr_trust_backfill_completion CHECK violated")
            if min(
                p["consistency_delay_seconds"], p["unmatched_count"], p["semantic_mismatch_count"]
            ) < 0:
                raise FakeFailedPrecondition("tr_trust_backfill_counts CHECK violated")
            self.pending_writes.append(("insert_typed_dml", "tr_trust_backfill", pk, dict(p)))
            return 1
        raise NotImplementedError(sql)

    def insert_or_update(
        self, *, table: str, columns: tuple[str, ...], values: Iterable[tuple]
    ) -> None:
        if self._did_dml:
            raise RuntimeError(
                "mutation after DML in the same transaction — DML+mutation "
                "mixing is forbidden (see docs §5)"
            )
        rows = list(values)
        self._did_mutation = True
        _append_mutation_updated_at(self.updated_at_writes, table, columns, rows)
        for value_tuple in rows:
            if table == "tr_entities":
                kind, entity_id, body = value_tuple[0], value_tuple[1], value_tuple[2]
                self.pending_writes.append(("upsert", table, kind, entity_id, body))
            else:
                incoming = dict(zip(columns, value_tuple, strict=True))
                key_columns = _TYPED_PRIMARY_KEYS.get(table)
                existing = (
                    self._typed_current(table, tuple(incoming[c] for c in key_columns))
                    if key_columns is not None else None
                )
                self.pending_writes.append(
                    ("upsert_typed", table, *_with_emulator_resets(table, columns, value_tuple, existing))
                )

    def insert(
        self, *, table: str, columns: tuple[str, ...], values: Iterable[tuple]
    ) -> None:
        """An INSERT mutation on a typed table: new rows only. Real Spanner
        fails the commit with ALREADY_EXISTS when a row is there; the fake
        reads each row (recording its version, so a concurrent insert aborts
        this transaction and the retry sees the row) and raises here."""
        if self._did_dml:
            raise RuntimeError("mutation after DML in the same transaction")
        rows = list(values)
        key_columns = _TYPED_PRIMARY_KEYS[table]
        seen: set[tuple] = set()
        for value in rows:
            record = dict(zip(columns, value, strict=True))
            pk = tuple(record[column] for column in key_columns)
            if pk in seen or self._typed_current(table, pk) is not None:
                raise FakeAlreadyExists(f"{table}/{pk}")
            seen.add(pk)
        self._did_mutation = True
        _append_mutation_updated_at(self.updated_at_writes, table, columns, rows)
        self.pending_writes.extend(
            ("upsert_typed", table, columns, value) for value in rows
        )

    def update(
        self, *, table: str, columns: tuple[str, ...], values: Iterable[tuple]
    ) -> None:
        from google.api_core.exceptions import NotFound

        if self._did_dml:
            raise RuntimeError("mutation after DML in the same transaction")
        rows = list(values)
        for value in rows:
            record = dict(zip(columns, value, strict=True))
            pk = tuple(record[column] for column in _TYPED_PRIMARY_KEYS[table])
            if self._typed_current(table, pk) is None:
                raise NotFound("update mutation requires an existing row")
        self._did_mutation = True
        _append_mutation_updated_at(self.updated_at_writes, table, columns, rows)
        self.pending_writes.extend(
            ("upsert_typed", table, columns, value) for value in rows
        )

    def delete(self, table: str, keyset: _KeySet) -> None:
        if self._did_dml:
            raise RuntimeError(
                "mutation after DML in the same transaction — DML+mutation "
                "mixing is forbidden (see docs §5)"
            )
        self._did_mutation = True
        for entry in keyset.keys:
            if table == "tr_entities":
                kind, entity_id = entry[0], entry[1]
                self.pending_writes.append(("delete", table, kind, entity_id))
            else:
                self.pending_writes.append(("delete_typed", table, tuple(entry)))


def _next_read_timestamp(db: FakeSpannerDatabase) -> Any:
    """A snapshot's read timestamp as the client keeps it (proto-plus's
    DatetimeWithNanoseconds), with digits below the microsecond so a caller
    that rounds through a plain datetime is caught."""
    from google.protobuf.timestamp_pb2 import Timestamp
    from proto.datetime_helpers import DatetimeWithNanoseconds

    n = len(db.snapshot_read_timestamps)
    stamp = DatetimeWithNanoseconds.from_timestamp_pb(
        Timestamp(seconds=1_792_000_000 + n, nanos=123_456_789 + n)
    )
    db.snapshot_read_timestamps.append(stamp)
    return stamp


class _FakeSnapshot:
    def __init__(self, db: FakeSpannerDatabase, *, multi_use: bool = False) -> None:
        self.db = db
        self._multi_use = multi_use
        self._reads = 0

    def __enter__(self) -> _FakeSnapshot:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    @_holds_commit_lock
    def execute_sql(
        self,
        sql: str,
        *,
        params: dict[str, Any] | None = None,
        param_types: Any = None,
        **rpc_options: Any,
    ) -> list[list[str]]:
        if rpc_options:
            # Money reads are capped at 500 ms. The health publisher's backlog read crosses the unresolved
            # index's retained deletes and has its own reviewed 1.5 s budget.
            backlog = rpc_options["request_options"].get("request_tag") == "tr_async_drain_backlog"
            assert 0 < rpc_options["timeout"] <= (1.5 if backlog else 0.5)
            assert rpc_options["retry"] is None
            options = dict(rpc_options["request_options"])
            tag = options.pop("request_tag", None)
            assert options == {"priority": "PRIORITY_LOW"}
            # The frozen billing oracle still issues untagged reads. New
            # diagnostics may tag only these three fixed query shapes.
            if tag is not None:
                if sql.startswith("SELECT pending.n, pending.amount, trust.trust_tier"):
                    assert tag == "tr_async_admission"
                elif tag == "tr_async_drain_backlog":
                    assert sql == ("SELECT unresolved_at, actual_cost_micro, status FROM tr_settle_outbox"
                                   "@{FORCE_INDEX=tr_settle_outbox_unresolved} "
                                   "WHERE unresolved_at IS NOT NULL ORDER BY unresolved_at LIMIT @limit")
                else:
                    assert sql == "SELECT body FROM tr_entities WHERE kind=@kind AND id=@id"
                    assert params == {"kind": "settle_drain_control", "id": "fleet-v1"}
                    assert tag == "tr_async_drain_health"
        self._reads += 1
        if not self._multi_use and self._reads > 1:
            raise ValueError(
                "single-use snapshot allows only one read; use "
                "database.snapshot(multi_use=True) for multiple reads "
                "(models real Spanner — see prod fix fa9f5d4)"
            )
        if self._reads == 1:
            # Only a multi-use snapshot keeps a read timestamp here: whatever
            # the client does for a single-use one, code that names a read
            # timestamp must not rely on it (key_window_limit_decision,
            # credit_refusal_read.py), so the fake gives it none.
            self._transaction_read_timestamp = _next_read_timestamp(self.db) if self._multi_use else None
        self.db.snapshot_execute_sql_calls += 1
        self.db.snapshot_sql.append(sql)
        self.db.snapshot_sql_params.append(dict(params or {}))
        return _execute_sql(self.db, None, sql, params or {})


class _FakeBatch:
    def __init__(self, db: FakeSpannerDatabase, *, owner: str | None = None) -> None:
        self.db = db
        self.owner: str | None = owner
        self.run_id: object = object()
        self._run_stack: ExitStack | None = None
        self.pending_writes: list[tuple] = []
        self.updated_at_writes: list[tuple[str, Any, Any]] = []

    def __enter__(self) -> _FakeBatch:
        stack = ExitStack()
        try:
            self.db._enter_transaction_run(stack, self.run_id, None, None)
        except BaseException:
            stack.close()
            raise
        self._run_stack = stack
        return self

    def __exit__(self, exc_type: Any, *_: Any) -> None:
        stack = self._run_stack
        self._run_stack = None
        try:
            if exc_type is not None:
                return None
            with self.db._commit_lock:
                inserted: set[tuple] = set()
                for op in self.pending_writes:
                    if op[0] != "insert_typed":
                        continue
                    _, table, columns, value_tuple = op
                    record = dict(zip(columns, value_tuple, strict=True))
                    pk = tuple(record[column] for column in _TYPED_PRIMARY_KEYS[table])
                    if (table, pk) in inserted or pk in self.db.typed.get(table, {}):
                        raise FakeAlreadyExists(f"{table}/{pk}")
                    inserted.add((table, pk))
                self.db._global_version += 1
                new_version = self.db._global_version
                commit_seq, observers, writes, snap_keys, pre_state = self.db._begin_commit_observation(
                    self.pending_writes
                )
                for op in self.pending_writes:
                    if op[0] == "upsert":
                        _, _table, kind, entity_id, body = op
                        self.db.rows[(kind, entity_id)] = _Row(body=body, version=new_version)
                        # A batch commit is as visible to a concurrent range scan as
                        # a transactional one, so it must move the per-kind version
                        # too; otherwise a scanning transaction misses it entirely.
                        self.db.entity_kind_versions[kind] = new_version
                    elif op[0] == "delete":
                        _, _table, kind, entity_id = op
                        self.db.rows.pop((kind, entity_id), None)
                        self.db.entity_kind_versions[kind] = new_version
                    elif op[0] in ("upsert_typed", "insert_typed"):
                        _, table, columns, value_tuple = op
                        _apply_upsert_typed(
                            self.db.typed,
                            self.db.typed_versions,
                            table,
                            columns,
                            value_tuple,
                            new_version,
                        )
                    elif op[0] == "delete_typed":
                        _, table, pk = op
                        self.db.typed.get(table, {}).pop(pk, None)
                        self.db.typed_versions.pop((table, pk), None)
                self.db._finish_commit_observation(
                    seq=commit_seq,
                    version=new_version,
                    owner=self.owner,
                    txn=self,
                    observers=observers,
                    writes=writes,
                    keys=snap_keys,
                    pre_state=pre_state,
                    updated_at_writes=self.updated_at_writes,
                )
            return None
        finally:
            if stack is not None:
                stack.close()

    def insert_or_update(
        self, *, table: str, columns: tuple[str, ...], values: Iterable[tuple]
    ) -> None:
        rows = list(values)
        _append_mutation_updated_at(self.updated_at_writes, table, columns, rows)
        for value_tuple in rows:
            if table == "tr_entities":
                kind, entity_id, body = value_tuple[0], value_tuple[1], value_tuple[2]
                self.pending_writes.append(("upsert", table, kind, entity_id, body))
            else:
                incoming = dict(zip(columns, value_tuple, strict=True))
                key_columns = _TYPED_PRIMARY_KEYS.get(table)
                existing = (
                    self.db.typed.get(table, {}).get(tuple(incoming[c] for c in key_columns))
                    if key_columns is not None else None
                )
                self.pending_writes.append(
                    ("upsert_typed", table, *_with_emulator_resets(table, columns, value_tuple, existing))
                )

    def insert(
        self, *, table: str, columns: tuple[str, ...], values: Iterable[tuple]
    ) -> None:
        """An INSERT mutation on a typed table, checked at commit: a row
        already there fails the whole batch with ALREADY_EXISTS."""
        _TYPED_PRIMARY_KEYS[table]  # a typed table, or KeyError
        rows = list(values)
        _append_mutation_updated_at(self.updated_at_writes, table, columns, rows)
        self.pending_writes.extend(
            ("insert_typed", table, tuple(columns), tuple(value)) for value in rows
        )

    def delete(self, table: str, keyset: _KeySet) -> None:
        for entry in keyset.keys:
            if table == "tr_entities":
                kind, entity_id = entry[0], entry[1]
                self.pending_writes.append(("delete", table, kind, entity_id))
            else:
                self.pending_writes.append(("delete_typed", table, tuple(entry)))


_CREDIT_NOT_MARKED = "AND NOT COALESCE(in_debt, FALSE)"
_STRICT_KEY_RETURNING = (
    " THEN RETURN include_byok, reserved, day_limit_micro, day_usage, day_start, "
    "week_limit_micro, week_usage, week_start, month_limit_micro, month_usage, month_start"
)
_CREDIT_ROOM_RETURNING = " THEN RETURN total_credits - total_usage - reserved, COALESCE(in_debt, FALSE)"


def _credit_room(rec: dict) -> int:
    """A credit row's headroom: total_credits - total_usage - reserved."""
    return int(rec.get("total_credits") or 0) - int(rec.get("total_usage") or 0) - int(
        rec.get("reserved") or 0
    )


def _credit_marked(rec: dict) -> bool:
    """COALESCE(in_debt, FALSE)."""
    return bool(rec.get("in_debt") or False)


def _select_columns(sql: str) -> list[str]:
    """The SELECT list, split on the commas outside parentheses."""
    select = sql.split("SELECT", 1)[1].split(" FROM ", 1)[0]
    columns, depth, current = [], 0, []
    for char in select:
        if char == "," and depth == 0:
            columns.append("".join(current).strip())
            current = []
            continue
        depth += {"(": 1, ")": -1}.get(char, 0)
        current.append(char)
    columns.append("".join(current).strip())
    return columns


def _typed_column(rec: dict, column: str) -> Any:
    """A typed row's value for a SELECT column, including the debt rules' two expressions."""
    if column == "total_credits - total_usage - reserved":
        return _credit_room(rec)
    if column == "COALESCE(in_debt, FALSE)":
        return _credit_marked(rec)
    return rec.get(column)


# The fast path's lease statements the fake executes, whole: it models their
# projection, join, filter and grouping in Python and nothing else, so a
# statement that differs from these by a predicate the fake would not apply
# is refused rather than answered as if it had been.
_FASTPATH_LEASE_STATEMENTS = {
    "/* fastpath_lease_allocations */": (
        "SELECT d.workspace_id, d.credit_shard, COALESCE(SUM(d.allocation - d.consumed), 0) "
        "FROM tr_lease_donor AS d JOIN tr_lease AS l "
        "ON l.workspace_id = d.workspace_id AND l.lease_id = d.lease_id "
        "WHERE l.state IN ('open', 'draining') GROUP BY d.workspace_id, d.credit_shard"
    ),
    "/* fastpath_lease_bookings */": (
        "SELECT workspace_id, COALESCE(SUM(consumed + fault_usage), 0) FROM tr_lease GROUP BY workspace_id"
    ),
    "/* fastpath_live_leases_of */": (
        "SELECT COUNT(*) FROM tr_lease WHERE workspace_id=@ws AND state IN ('open', 'draining')"
    ),
    "/* fastpath_leases_of */": "SELECT COUNT(*) FROM tr_lease WHERE workspace_id=@ws",
    "/* fastpath_lease_held_of */": (
        "SELECT COALESCE(SUM(d.allocation - d.consumed), 0) "
        "FROM tr_lease@{FORCE_INDEX=tr_lease_by_state} AS l "
        "JOIN tr_lease_donor AS d ON d.workspace_id = l.workspace_id AND d.lease_id = l.lease_id "
        "WHERE l.state IN ('open', 'draining') AND l.workspace_id=@ws"
    ),
    "/* fastpath_lease_admit_check */": (
        "SELECT retire_at, admit_floor FROM tr_lease "
        "WHERE workspace_id=@workspace_id AND lease_id=@lease_id"
    ),
}


def _require_lease_statement(sql: str, marker: str) -> None:
    expected = marker + " " + _FASTPATH_LEASE_STATEMENTS[marker]
    assert " ".join(sql.split()) == expected, (
        f"fake spanner executes only the registered {marker} statement, whole; got {sql!r}"
    )


_EXCLUSIVE_SCAN_HINT = "@{LOCK_SCANNED_RANGES=EXCLUSIVE} "


def _without_scan_hint(sql: str) -> str:
    """The statement without its leading exclusive-scan hint.

    Spanner applies the hint to every range the statement scans, subqueries
    included. Refuse it on a statement with a subquery so a hint that would
    lock a second table's range FAILS a test instead of passing unnoticed."""
    if not sql.startswith(_EXCLUSIVE_SCAN_HINT):
        return sql
    body = sql[len(_EXCLUSIVE_SCAN_HINT):]
    if "SELECT" in body.upper():
        raise AssertionError("exclusive-scan hint on a statement with a subquery")
    return body


def _split_top_level(text: str, separator: str) -> list[str]:
    """Split text on separator only at parenthesis depth 0."""
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    sep_len = len(separator)
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise FakeInvalidArgument(f"unbalanced parentheses in SQL: {text!r}")
        elif depth == 0 and text[i : i + sep_len] == separator:
            parts.append(text[start:i].strip())
            i += sep_len
            start = i
            continue
        i += 1
    if depth != 0:
        raise FakeInvalidArgument(f"unbalanced parentheses in SQL: {text!r}")
    parts.append(text[start:].strip())
    return parts


# The Pool key lock's SET list (storage_gcp_counter_dml.lock_key_row_statement):
# usage and the three windows' start and usage, each written back unchanged.
_POOL_KEY_LOCK_ASSIGNMENTS = (
    "usage = usage, day_start = day_start, day_usage = day_usage, "
    "week_start = week_start, week_usage = week_usage, "
    "month_start = month_start, month_usage = month_usage"
)


def _require_pred(sql: str, needle: str, what: str) -> None:
    """Fail loudly if a load-bearing predicate is missing from the real SQL, so a
    predicate typo/drop FAILS a test instead of the fake silently enforcing the
    intended behavior in Python (codex #113 finding 1 / design MF6)."""
    if needle not in sql:
        raise AssertionError(f"{what} query missing load-bearing predicate: {needle!r}")


def _utc_datetime(value: Any) -> dt.datetime:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
    parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


def _unquote_sql(source: str) -> str:
    # Preserve offsets while hiding string contents from the syntax checks.
    return re.sub(r"'(?:[^']|'')*'", lambda match: " " * len(match[0]), source)


def _validate_json_arguments(sql: str) -> None:
    """Validate even unevaluated branches, as Spanner does before reading rows."""
    masked = _unquote_sql(sql)
    functions = re.findall(r"\b([A-Za-z_]\w*)\s*\(", masked)
    if sum(name.upper() not in {"IN", "VALUES", "EXISTS"} for name in functions) > 1000:
        raise ValueError("INVALID_ARGUMENT: statement exceeds 1000 functions")
    for match in re.finditer(r"\b(JSON_SET|JSON_REMOVE|JSON_QUERY|JSON_STRIP_NULLS)\s*\(",
                             masked, re.IGNORECASE):
        depth = 1
        end = match.end()
        while depth and end < len(masked):
            depth += (masked[end] == "(") - (masked[end] == ")")
            end += 1
        assert depth == 0, sql
        arguments = _split_spanner_sql_list(sql[match.end():end - 1])
        name = match[1].upper()
        positional = []
        for argument in arguments:
            option = re.fullmatch(r"create_if_missing\s*=>\s*(.*)", argument, re.IGNORECASE)
            if option and not re.fullmatch(r"true|false|null|@\w+", option[1], re.IGNORECASE):
                raise ValueError(
                    "INVALID_ARGUMENT: Argument 'create_if_missing' to JSON_SET "
                    "must be a literal or query parameter"
                )
            if not re.match(r"\w+\s*=>", argument):
                positional.append(argument)
        paths = range(1, len(positional), 2) if name == "JSON_SET" else range(1, len(positional))
        for index in paths:
            path = _unquote_sql(positional[index])
            path = re.sub(r"@\w+|\b\w+\s*(?=\()", "", path)
            identifiers = re.findall(r"\b[A-Za-z_]\w*\b", path)
            if any(word.upper() not in {"NULL", "TRUE", "FALSE", "IS", "NOT", "AND", "OR"}
                   for word in identifiers):
                raise ValueError(
                    f"INVALID_ARGUMENT: Argument {index + 1} to {name} "
                    "must be a constant expression"
                )


@dataclass(frozen=True)
class _JsonValue:
    # Python None alone represents SQL NULL; this wrapper preserves JSON null.
    value: Any


def _evaluate_authorization_json(
    expression: str, rec: dict[str, Any], params: dict[str, Any],
) -> Any:
    """Interpret the emitted expression, independently of the heartbeat list."""
    _validate_json_arguments(expression)
    return _evaluate_authorization_expression(expression, rec, params)


def _evaluate_authorization_expression(
    expression: str, rec: dict[str, Any], params: dict[str, Any],
) -> Any:
    expression = expression.strip()

    def evaluate(source: str) -> Any:
        return _evaluate_authorization_expression(source, rec, params)

    if re.fullmatch(r"'(?:[^']|'')*'", expression):
        return expression[1:-1].replace("''", "'")
    if expression.upper() in {"NULL", "TRUE", "FALSE"}:
        return {"NULL": None, "TRUE": True, "FALSE": False}[expression.upper()]
    if re.fullmatch(r"@\w+", expression):
        return params[expression[1:]]
    if re.fullmatch(r"-?\d+", expression):
        return int(expression)
    if re.fullmatch(r"\w+", expression):
        return rec.get(expression)
    # Only top-level operators split expressions; quoted JSON and nested calls
    # can contain the same characters.
    masked = _unquote_sql(expression)
    depth = 0
    for index, char in enumerate(masked):
        depth += (char == "(") - (char == ")")
        if depth == 0 and char in "=-":
            left, right = evaluate(expression[:index]), evaluate(expression[index + 1:])
            if left is None or right is None:
                return None
            return left == right if char == "=" else left - right
    null_test = re.fullmatch(r"(.*) IS (NOT )?NULL", expression, re.IGNORECASE)
    if null_test:
        is_null = evaluate(null_test[1]) is None
        return not is_null if null_test[2] else is_null
    call = re.fullmatch(r"(\w+)\((.*)\)", expression, re.DOTALL)
    assert call is not None, expression
    name = call[1].upper()
    arguments = _split_spanner_sql_list(call[2])
    if name == "IF":
        condition, yes, no = arguments
        return evaluate(yes if evaluate(condition) else no)
    if name == "COALESCE":
        for argument in arguments:
            value = evaluate(argument)
            if value is not None:
                return value
        return None
    values = [evaluate(argument) for argument in arguments]
    value = values[0]
    if name == "PARSE_JSON":
        return None if value is None else _JsonValue(json.loads(value))
    if name == "TO_JSON":
        return _JsonValue(value)
    if name == "TO_JSON_STRING":
        return json.dumps(value.value if isinstance(value, _JsonValue) else value,
                          sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if name == "JSON_TYPE":
        if value is None:
            return None
        assert isinstance(value, _JsonValue), value
        return {type(None): "null", bool: "boolean", int: "number", float: "number",
                str: "string", dict: "object", list: "array"}[type(value.value)]
    if name == "JSON_QUERY":
        if value is None or values[1] is None:
            return None
        assert isinstance(value, _JsonValue), value
        path = re.fullmatch(r"\$\.(\w+)", values[1])
        assert path is not None, values[1]
        if not isinstance(value.value, dict) or path[1] not in value.value:
            return None
        return _JsonValue(value.value[path[1]])
    if any(item is None for item in values):
        return None
    if name == "CONCAT":
        return "".join(values)
    if name == "SUBSTR":
        start = values[1]
        offset = max(len(value) + start, 0) if start < 0 else max(start - 1, 0)
        return value[offset:offset + values[2]] if len(values) == 3 else value[offset:]
    if name == "LENGTH":
        return len(value)
    if name == "UNIX_MICROS":
        delta = _utc_datetime(value) - dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
        return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    if name == "MOD":
        return value % values[1]
    if name == "FORMAT_TIMESTAMP":
        assert values[2] == "UTC", values
        timestamp = _utc_datetime(values[1]).astimezone(dt.UTC)
        return timestamp.strftime(value.replace("%E6S", "%S.%f"))
    raise AssertionError(f"unknown authorization SQL expression: {expression}")


def _split_spanner_sql_list(source: str) -> list[str]:
    """Split a comma list without splitting nested function arguments."""
    parts: list[str] = []
    start = 0
    depth = 0
    in_quote = False
    index = 0
    while index < len(source):
        char = source[index]
        if char == "'":
            if in_quote and index + 1 < len(source) and source[index + 1] == "'":
                index += 2
                continue
            in_quote = not in_quote
        elif not in_quote:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth < 0:
                    raise AssertionError(f"unbalanced SQL expression list: {source!r}")
            elif char == "," and depth == 0:
                parts.append(source[start:index].strip())
                start = index + 1
        index += 1
    if in_quote or depth != 0:
        raise AssertionError(f"unbalanced SQL expression list: {source!r}")
    parts.append(source[start:].strip())
    if any(not part for part in parts):
        raise AssertionError(f"empty SQL expression: {source!r}")
    return parts


_FROZEN_REAPER_SCANS = frozenset(
    "SELECT reservation_id, authorization_id, credit_reserved_micro, key_reserved_micro "  # noqa: S608
    f"FROM tr_reservation WHERE settled=false AND expires_at < @now {guard}LIMIT @limit"
    for guard in (
        "",
        "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox o "  # noqa: S608
        "WHERE o.authorization_id = tr_reservation.authorization_id "
        f"AND o.status IN ({_GUARD_STATUS_SQL})) ",
    )
)


def _expired_open_reservations(db: Any, now: Any) -> list[tuple[str, dict[str, Any]]]:
    """Open reservations past their expiry, in tr_reservation_by_expiry's order."""
    return sorted(
        (
            (rid, rec)
            for rid, rec in db.reservations.items()
            if not rec.get("settled")
            and rec.get("expires_at") is not None
            and _utc_datetime(rec["expires_at"]) < _utc_datetime(now)
        ),
        key=lambda item: (_utc_datetime(item[1]["expires_at"]), str(item[0])),
    )


def _execute_settle_outbox_sql(
    db: FakeSpannerDatabase,
    txn: _FakeTransaction | None,
    sql: str,
    params: dict[str, Any],
) -> list[list[Any]]:
    """Model tr_settle_outbox reads. SQL-SENSITIVE: each branch asserts the
    predicates it relies on are present in the real query, so a dropped guard/
    status/key predicate fails a test rather than silently matching."""
    p = params
    if sql.startswith(
        "SELECT auto_refill_attempts, auto_refill_lease_owner FROM tr_settle_outbox"
    ):
        _require_pred(sql, "authorization_id=@aid", "auto-resolve-read")
        _require_pred(sql, "intent_kind='settle'", "auto-resolve-read")
        _require_pred(sql, "auto_refill_status='pending'", "auto-resolve-read")
        rec = (
            txn._settle_outbox_current((p["aid"], "settle"))
            if txn is not None
            else db.settle_outbox.get((p["aid"], "settle"))
        )
        if rec is None or rec.get("auto_refill_status") != "pending":
            return []
        return [[rec.get("auto_refill_attempts", 0), rec.get("auto_refill_lease_owner")]]
    if sql.startswith(
        "SELECT MIN(auto_refill_enqueued_at), MIN(auto_refill_next_attempt_at), COUNT(*)"
    ):
        _require_pred(
            sql,
            "FORCE_INDEX=tr_settle_outbox_auto_refill_due",
            "auto-freshness-index",
        )
        _require_pred(sql, "queue_shard IS NOT NULL", "auto-freshness-shard")
        _require_pred(
            sql,
            "auto_refill_next_attempt_at IS NOT NULL",
            "auto-freshness-sparse",
        )
        _require_pred(sql, "auto_refill_status='pending'", "auto-freshness-status")
        pending = [
            rec
            for rec in db.settle_outbox.values()
            if rec.get("auto_refill_status") == "pending"
            and rec.get("queue_shard") is not None
            and rec.get("auto_refill_next_attempt_at") is not None
        ]
        # SQL MIN: chronological, NULLs ignored, NULL when no value.
        oldest = min(
            (rec["auto_refill_enqueued_at"] for rec in pending
             if rec.get("auto_refill_enqueued_at") is not None),
            key=_utc_datetime,
            default=None,
        )
        earliest_due = min(
            (rec["auto_refill_next_attempt_at"] for rec in pending),
            key=_utc_datetime,
            default=None,
        )
        return [[oldest, earliest_due, len(pending)]]
    if "FORCE_INDEX=tr_settle_outbox_auto_refill_due" in sql:
        _require_pred(sql, "queue_shard IS NOT NULL", "auto-due-shard")
        _require_pred(
            sql,
            "auto_refill_next_attempt_at IS NOT NULL",
            "auto-due-sparse",
        )
        _require_pred(sql, "auto_refill_status='pending'", "auto-due-status")
        _require_pred(
            sql,
            "auto_refill_next_attempt_at <= @now",
            "auto-due-clock",
        )
        rows = [
            rec
            for rec in db.settle_outbox.values()
            if rec.get("auto_refill_status") == "pending"
            and rec.get("queue_shard") is not None
            and rec.get("auto_refill_next_attempt_at") is not None
            and _utc_datetime(rec["auto_refill_next_attempt_at"]) <= _utc_datetime(p["now"])
        ]
        rows.sort(key=lambda rec: _utc_datetime(rec["auto_refill_next_attempt_at"]))
        return [
            [rec.get(column) for column in AUTO_REFILL_COLUMNS]
            for rec in rows[: int(p.get("limit", 100))]
        ]
    if "auto_refill_status IS NOT NULL" in sql:
        _require_pred(sql, "authorization_id=@aid", "auto-get")
        _require_pred(sql, "intent_kind='settle'", "auto-get")
        rec = db.settle_outbox.get((p["aid"], "settle"))
        if rec is None or rec.get("auto_refill_status") is None:
            return []
        return [[rec.get(column) for column in AUTO_REFILL_COLUMNS]]
    if sql.startswith("SELECT status, lease_owner FROM tr_settle_outbox"):
        _require_pred(sql, "WHERE authorization_id=@aid AND intent_kind=@kind", "done-miss")
        pk = (p["aid"], p["kind"])
        rec = txn._settle_outbox_current(pk) if txn else db.settle_outbox.get(pk)
        return [] if rec is None else [[rec["status"], rec.get("lease_owner")]]
    if sql.startswith("SELECT attempts, lease_owner FROM tr_settle_outbox") or sql.startswith(
        "SELECT attempts, lease_owner, reservation_id FROM tr_settle_outbox"
    ):
        _require_pred(sql, "authorization_id=@aid AND intent_kind=@kind", "mark-read")
        _require_pred(sql, "status='pending'", "mark-read")
        pk = (p["aid"], p["kind"])
        # Txn-aware read (finding 3): read-your-writes + register the read version
        # exactly like the reservation path, instead of peeking committed state.
        rec = txn._settle_outbox_current(pk) if txn is not None else db.settle_outbox.get(pk)
        if rec is None or rec.get("status") != "pending":
            return []
        values = [rec.get("attempts", 0), rec.get("lease_owner")]
        if sql.startswith("SELECT attempts, lease_owner, reservation_id FROM tr_settle_outbox"):
            values.append(rec.get("reservation_id"))
        return [values]
    if sql.startswith("SELECT next_attempt_at, unresolved_at FROM tr_settle_outbox"
                      "@{FORCE_INDEX=tr_settle_outbox_unresolved} "):  # rows parked for the fast path
        for needle in ("unresolved_at IS NOT NULL", "unresolved_at >= @since", "unresolved_at < @until",
                       "status='pending'", "last_error=@note",
                       "ORDER BY unresolved_at LIMIT @limit"):  # ascending: the bound keeps the oldest
            _require_pred(sql, needle, "fleet-health-leased-wait")
        since, until = _utc_datetime(p["since"]), _utc_datetime(p["until"])
        with sqlite3.connect(":memory:") as connection:
            rows = []
            for record in db.settle_outbox.values():
                [unresolved] = connection.execute(
                    "SELECT " + _unresolved_expression() + " FROM (SELECT ? AS status, ? AS created_at)",  # noqa: S608 - repository DDL; bound row values
                    (record.get("status"), record.get("created_at")),
                ).fetchone()
                if (unresolved is not None and since <= _utc_datetime(unresolved) < until
                        and record.get("status") == "pending" and record.get("last_error") == p["note"]):
                    rows.append([record.get("next_attempt_at"), unresolved])
        rows.sort(key=lambda row: _utc_datetime(row[1]))
        return rows[:p["limit"]]
    if sql.startswith("SELECT unresolved_at, next_attempt_at FROM tr_settle_outbox"
                      "@{FORCE_INDEX=tr_settle_outbox_unresolved} "):  # rows in their inline grace
        for needle in ("unresolved_at IS NOT NULL", "unresolved_at >= @since", "unresolved_at < @until",
                       "status='pending'", "async_version IS NULL", "attempts=0", "last_error IS NULL",
                       "ORDER BY unresolved_at LIMIT @limit"):  # ascending: the bound keeps the oldest
            _require_pred(sql, needle, "fleet-health-grace")
        since, until = _utc_datetime(p["since"]), _utc_datetime(p["until"])
        with sqlite3.connect(":memory:") as connection:
            rows = []
            for record in db.settle_outbox.values():
                [unresolved] = connection.execute(
                    "SELECT " + _unresolved_expression() + " FROM (SELECT ? AS status, ? AS created_at)",  # noqa: S608 - repository DDL; bound row values
                    (record.get("status"), record.get("created_at")),
                ).fetchone()
                if (unresolved is not None and since <= _utc_datetime(unresolved) < until
                        and record.get("status") == "pending" and record.get("async_version") is None
                        and int(record.get("attempts") or 0) == 0 and record.get("last_error") is None):
                    rows.append([unresolved, record.get("next_attempt_at")])
        rows.sort(key=lambda row: _utc_datetime(row[0]))
        return rows[:p["limit"]]
    if "FORCE_INDEX=tr_settle_outbox_unresolved" in sql:
        _require_pred(sql, "SELECT unresolved_at, actual_cost_micro, status FROM tr_settle_outbox",
                      "fleet-health-generated-value")
        _require_pred(sql, "unresolved_at IS NOT NULL", "fleet-health-unresolved")
        _require_pred(sql, "ORDER BY unresolved_at", "fleet-health-order")
        _require_pred(sql, "LIMIT @limit", "fleet-health-bound")
        # Membership, ordering AND the selected value come from the DDL.
        with sqlite3.connect(":memory:") as connection:
            rows = []
            for record in db.settle_outbox.values():
                [unresolved] = connection.execute(
                    "SELECT " + _unresolved_expression() + " FROM (SELECT ? AS status, ? AS created_at)",  # noqa: S608 - repository DDL; bound row values
                    (record.get("status"), record.get("created_at")),
                ).fetchone()
                if unresolved is not None:
                    rows.append([unresolved, record.get("actual_cost_micro"), record.get("status")])
        rows.sort(key=lambda row: row[0])
        return rows[:p['limit']]
    if "next_attempt_at <= @now" in sql and "ORDER BY next_attempt_at" in sql:
        _require_pred(
            sql,
            "FORCE_INDEX=tr_settle_outbox_due_v2",
            "due-scan-index",
        )
        _require_pred(sql, "queue_shard IS NOT NULL", "due-scan-shard")
        _require_pred(sql, "next_attempt_at IS NOT NULL", "due-scan-sparse")
        _require_pred(sql, "status='pending'", "due-scan-status")
        now = p["now"]
        limit = int(p.get("limit", 100))
        rows = [
            rec
            for rec in db.settle_outbox.values()
            if rec.get("status") == "pending"
            and rec.get("queue_shard") is not None
            and rec.get("next_attempt_at") is not None
            and rec["next_attempt_at"] <= now
        ]
        if 'shard' in p:
            _require_pred(sql, "queue_shard=@shard", "fast-due-shard")
            _require_pred(sql, "leased_until IS NULL OR leased_until < @now", "fast-due-lease")
            rows = [r for r in rows if r['queue_shard'] == p['shard']
                    and (r.get('leased_until') is None or r['leased_until'] < now)]
        if "AND async_version IS NULL" in sql:
            rows = [r for r in rows if r.get("async_version") is None]
        if "AND async_version IS NOT NULL" in sql:
            rows = [r for r in rows if r.get("async_version") is not None]
        rows.sort(key=lambda r: r.get("next_attempt_at") or "")
        return [[rec.get(c) for c in OUTBOX_COLUMNS] for rec in rows[:limit]]
    if "SELECT COUNT(*) FROM tr_settle_outbox" in sql and "intent_kind != @kind" in sql:
        _require_pred(sql, "authorization_id=@aid", "sibling-guard")
        _require_pred(sql, "intent_kind != @kind", "sibling-guard")
        _require_pred(
            sql,
            f"status IN ({_GUARD_STATUS_SQL})",
            "sibling-guard",
        )
        aid = p["aid"]
        kind = p["kind"]
        if txn is not None:
            # Range read over the authorization's rows (absence included) —
            # same serialization contract as the MF2 guard count above.
            range_key = ("outbox_auth", aid)
            if range_key not in txn.read_versions:
                txn.read_versions[range_key] = db.settle_outbox_auth_versions.get(aid, 0)
        count = 0
        pks = set(db.settle_outbox)
        if txn is not None:
            pks.update(
                op[1]
                for op in txn.pending_writes
                if op[0]
                in (
                    "insert_settle_outbox",
                    "update_settle_outbox",
                    "delete_settle_outbox",
                )
            )
        for pk in pks:
            rec = txn._settle_outbox_current(pk) if txn is not None else db.settle_outbox.get(pk)
            if (
                rec is not None
                and rec.get("authorization_id") == aid
                and rec.get("intent_kind") != kind
                and rec.get("status") in GUARD_STATUSES
            ):
                count += 1
        return [[count]]
    if "SELECT COUNT(*) FROM tr_settle_outbox" in sql:  # MF2 guard count / has_intent
        _require_pred(sql, "authorization_id=@aid", "has_intent")
        _require_pred(sql, f"status IN ({_GUARD_STATUS_SQL})", "has_intent")
        aid = p["aid"]
        if txn is not None:
            # MF2: inside settle_atomic's claim transaction this range read —
            # including its ABSENCE result — must serialize against a
            # concurrent enqueue commit. Record the per-authorization range
            # version so _try_commit aborts the claim if any outbox row of this
            # authorization commits after the count. (An earlier comment argued
            # committed-state reads were fine here; a diagnostic disproved it —
            # an enqueue landing between the zero-count and the claim commit
            # slipped through unvalidated.)
            range_key = ("outbox_auth", aid)
            if range_key not in txn.read_versions:
                txn.read_versions[range_key] = db.settle_outbox_auth_versions.get(aid, 0)
            pks = set(db.settle_outbox)
            pks.update(
                op[1]
                for op in txn.pending_writes
                if op[0]
                in (
                    "insert_settle_outbox",
                    "update_settle_outbox",
                    "delete_settle_outbox",
                )
            )
            n = sum(
                1
                for pk in pks
                if pk[0] == aid
                and (rec := txn._settle_outbox_current(pk)) is not None
                and rec.get("status") in GUARD_STATUSES
            )
            return [[n]]
        n = sum(
            1
            for rec in db.settle_outbox.values()
            if rec.get("authorization_id") == aid and rec.get("status") in GUARD_STATUSES
        )
        return [[n]]
    if "LEFT JOIN tr_gateway_authorization a" in sql:
        normalized = " ".join(sql.split())
        expected_select_from = (
            "SELECT "
            + ", ".join("o." + c for c in OUTBOX_COLUMNS)
            + ", a.settled, a.zero_reap_at, a.finalized_generation_id "
            "FROM tr_settle_outbox o "
            "LEFT JOIN tr_gateway_authorization a ON "
        )
        if not normalized.startswith(expected_select_from) or " WHERE " not in normalized:
            raise FakeInvalidArgument(f"unsupported outbox zero-reap join SQL: {sql!r}")
        after_on = normalized.removeprefix(expected_select_from)
        on_clause, where_clause = after_on.split(" WHERE ", 1)
        on_conjuncts = [re.sub(r"\s*=\s*", "=", c.strip()) for c in _split_top_level(on_clause, " AND ")]
        where_conjuncts = [re.sub(r"\s*=\s*", "=", c.strip()) for c in _split_top_level(where_clause, " AND ")]
        allowed_on = {"a.authorization_id=o.authorization_id", "a.settled=true"}
        allowed_where = {"o.authorization_id=@aid", "o.intent_kind=@kind", "a.settled=true"}
        for conjunct in on_conjuncts:
            if conjunct not in allowed_on:
                raise FakeInvalidArgument(
                    f"unsupported outbox zero-reap join ON predicate: {conjunct!r}"
                )
        for conjunct in where_conjuncts:
            if conjunct not in allowed_where:
                raise FakeInvalidArgument(
                    f"unsupported outbox zero-reap join WHERE predicate: {conjunct!r}"
                )
        if (
            "a.authorization_id=o.authorization_id" not in on_conjuncts
            or "o.authorization_id=@aid" not in where_conjuncts
            or "o.intent_kind=@kind" not in where_conjuncts
        ):
            raise FakeInvalidArgument(f"unsupported outbox zero-reap join SQL: {sql!r}")
        pk = (p["aid"], p["kind"])
        if txn is not None:
            txn.read_versions.setdefault(("outbox", pk), db.settle_outbox_versions.get(pk, 0))
            rec = txn._settle_outbox_current(pk)
        else:
            rec = db.settle_outbox.get(pk)
        if rec is None:
            return []
        auth_rec = (
            txn._gateway_authorization_current(p["aid"])
            if txn is not None
            else db.gateway_authorizations.get(p["aid"])
        )
        if "a.settled=true" in on_conjuncts and (auth_rec is None or not auth_rec.get("settled")):
            auth_rec = None
        if "a.settled=true" in where_conjuncts and (auth_rec is None or not auth_rec.get("settled")):
            return []
        return [[
            *[rec.get(c) for c in OUTBOX_COLUMNS],
            auth_rec.get("settled") if auth_rec is not None else None,
            auth_rec.get("zero_reap_at") if auth_rec is not None else None,
            auth_rec.get("finalized_generation_id") if auth_rec is not None else None,
        ]]
    if "WHERE authorization_id=@aid AND intent_kind=@kind" in sql:  # get by PK
        pk = (p["aid"], p["kind"])
        if txn is not None:
            txn.read_versions.setdefault(("outbox", pk), db.settle_outbox_versions.get(pk, 0))
            rec = txn._settle_outbox_current(pk)
        else:
            rec = db.settle_outbox.get(pk)
        return [[rec.get(c) for c in OUTBOX_COLUMNS]] if rec is not None else []
    raise NotImplementedError(sql)


def _execute_sql(
    db: FakeSpannerDatabase,
    txn: _FakeTransaction | None,
    sql: str,
    params: dict[str, Any],
) -> list[list[str]]:
    _validate_json_arguments(sql)
    kind = params.get("kind", "")
    if kind == "settle_drain_control":
        _require_pred(sql, "WHERE kind=@kind AND id=@id", "control-primary-key")
    if sql.startswith("SELECT pending.n, pending.amount, trust.trust_tier"):
        _require_pred(sql, "WHERE workspace_id=@ws AND status IN ('pending', 'dead') LIMIT 1001",
                      "admission-sentinel")
        _require_pred(sql, "WHERE workspace_id=@ws AND shard=0 AND trust_latched_at IS NULL",
                      "admission-trust")
        _require_pred(sql, "AND COALESCE(ARRAY_LENGTH(billing_pause_causes), 0)=0", "admission-pause")
        trust = db.typed.get("tr_credit_balance", {}).get((params["ws"], 0))
        if trust is None or trust.get("trust_latched_at") is not None or trust.get("billing_pause_causes"):
            return []
        rows = [r for r in db.settle_outbox.values() if r.get("workspace_id") == params["ws"]
                and r.get("status") in ("pending", "dead")][:1001]
        return [[len(rows), sum(r["actual_cost_micro"] for r in rows), trust.get("trust_tier")]]

    def _typed_rows(table: str) -> list[dict[str, Any]]:
        keys = set(db.typed.get(table, {}))
        if txn is not None:
            for op in txn.pending_writes:
                if op[0] == "upsert_typed" and op[1] == table:
                    incoming = dict(zip(op[2], op[3], strict=True))
                    key_columns = _TYPED_PRIMARY_KEYS[table]
                    keys.add(tuple(incoming[column] for column in key_columns))
                elif op[0] in {"insert_typed_dml", "update_typed", "delete_typed"} and op[1] == table:
                    keys.add(op[2])
        rows = [
            txn._typed_current(table, pk)
            if txn is not None
            else db.typed.get(table, {}).get(pk)
            for pk in keys
        ]
        return [row for row in rows if row is not None]

    def _claim_bodies() -> list[dict]:
        out = []
        for (row_kind, _eid), row in db.rows.items():
            if row_kind != "federated_settlement_claim":
                continue
            try:
                out.append(json.loads(row.body))
            except (TypeError, ValueError):
                continue
        return out

    def _settled_credit_actuals(
        workspace_id: str | None, *, shard_zero_only: bool = True
    ) -> dict[str, int]:
        # Mirrors the real predicates rather than reimplementing intent: only a
        # SETTLED reservation on shard 0 whose settled_usage_type is Credits ever
        # reached tr_credit_balance.total_usage (storage_gcp_authorize passes 0
        # for every other usage type).
        totals: dict[str, int] = {}
        for rec in db.reservations.values():
            if not rec.get("settled"):
                continue
            if rec.get("settled_usage_type") != "Credits":
                continue
            if shard_zero_only and int(rec.get("ws_shard") or 0) != 0:
                continue
            ws = rec.get("workspace_id")
            if ws is None or (workspace_id is not None and ws != workspace_id):
                continue
            totals[str(ws)] = totals.get(str(ws), 0) + int(rec.get("actual_micro") or 0)
        return totals

    if "/* recorded_usage_baselines */" in sql:
        _require_pred(sql, "kind='typed_usage_baseline'", "recorded usage baseline kind")
        _require_pred(sql, "$.baseline_microdollars", "recorded usage baseline amount")
        out: list[list[Any]] = []
        for (row_kind, _eid), row in sorted(db.rows.items()):
            if row_kind != "typed_usage_baseline":
                continue
            try:
                body = json.loads(row.body)
            except (TypeError, ValueError):
                continue
            ws = body.get("workspace_id")
            amount = body.get("baseline_microdollars")
            if ws is None or amount is None:
                continue
            out.append([str(ws), str(amount)])
        return out
    if "/* json_usage_baseline_one */" in sql:
        _require_pred(sql, "kind='credit'", "usage baseline kind")
        _require_pred(sql, "$.total_usage_microdollars", "usage baseline field")
        row = db.rows.get(("credit", str(params["ws"])))
        if row is None:
            return []
        body = json.loads(row.body)
        raw = body.get("total_usage_microdollars")
        return [[None if raw is None else str(raw)]]
    if "/* json_usage_baseline */" in sql:
        _require_pred(sql, "kind='credit'", "usage baseline kind")
        _require_pred(sql, "$.total_usage_microdollars", "usage baseline field")
        out: list[list[Any]] = []
        for (row_kind, entity_id), row in sorted(db.rows.items()):
            if row_kind != "credit":
                continue
            try:
                body = json.loads(row.body)
            except (TypeError, ValueError):
                continue
            raw = body.get("total_usage_microdollars")
            out.append([entity_id, None if raw is None else str(raw)])
        return out
    if "/* federated_settlement_applied_by_ws */" in sql:
        _require_pred(sql, "kind='federated_settlement_claim'", "federated claim kind")
        _require_pred(sql, "$.cost_microdollars", "federated claim amount")
        totals: dict[str, int] = {}
        for body in _claim_bodies():
            ws = body.get("workspace_id")
            if ws is None:
                continue
            totals[str(ws)] = totals.get(str(ws), 0) + int(body.get("cost_microdollars") or 0)
        return [[ws, amount] for ws, amount in sorted(totals.items())]
    if "/* federated_settlement_applied */" in sql:
        _require_pred(sql, "kind='federated_settlement_claim'", "federated claim kind")
        _require_pred(sql, "$.cost_microdollars", "federated claim amount")
        workspace_id = str(params["ws"])
        return [[sum(
            int(body.get("cost_microdollars") or 0)
            for body in _claim_bodies()
            if body.get("workspace_id") == workspace_id
        )]]
    if "/* fastpath_lease_allocations */" in sql:
        _require_lease_statement(sql, "/* fastpath_lease_allocations */")
        live = {
            lid for lid, lease in db.fastpath_leases.items()
            if lease.get("state") in ("open", "draining")
        }
        allocations: dict[tuple[str, int], int] = {}
        for donor in db.fastpath_lease_donors:
            if donor["lease_id"] not in live:
                continue
            scope = (str(donor["workspace_id"]), int(donor.get("credit_shard", 0)))
            allocations[scope] = (
                allocations.get(scope, 0)
                + int(donor.get("allocation", 0)) - int(donor.get("consumed", 0))
            )
        return [[ws, shard, total] for (ws, shard), total in sorted(allocations.items())]
    if "/* fastpath_lease_bookings */" in sql:
        _require_lease_statement(sql, "/* fastpath_lease_bookings */")
        bookings: dict[str, int] = {}
        for lease in db.fastpath_leases.values():
            ws = str(lease["workspace_id"])
            bookings[ws] = (
                bookings.get(ws, 0) + int(lease.get("consumed", 0)) + int(lease.get("fault_usage", 0))
            )
        return [[ws, total] for ws, total in sorted(bookings.items())]
    if "/* fastpath_lease_held_of */" in sql:
        _require_lease_statement(sql, "/* fastpath_lease_held_of */")
        live_of = {
            (str(lease["workspace_id"]), lid) for lid, lease in db.fastpath_leases.items()
            if lease["workspace_id"] == params["ws"] and lease.get("state") in ("open", "draining")
        }
        return [[sum(
            int(donor.get("allocation", 0)) - int(donor.get("consumed", 0))
            for donor in db.fastpath_lease_donors
            if (str(donor["workspace_id"]), donor["lease_id"]) in live_of
        )]]
    if "/* fastpath_live_leases_of */" in sql or "/* fastpath_leases_of */" in sql:
        live_only = "/* fastpath_live_leases_of */" in sql
        _require_lease_statement(sql, "/* fastpath_live_leases_of */" if live_only else "/* fastpath_leases_of */")
        return [[sum(
            1 for lease in db.fastpath_leases.values()
            if lease["workspace_id"] == params["ws"]
            and (not live_only or lease.get("state") in ("open", "draining"))
        )]]
    if "/* fastpath_lease_admit_check */" in sql:
        _require_lease_statement(sql, "/* fastpath_lease_admit_check */")
        lease = db.fastpath_leases.get(str(params["lease_id"]))
        if lease is None or str(lease.get("workspace_id", "")) != str(params["workspace_id"]):
            return []
        return [[lease.get("retire_at"), lease.get("admit_floor")]]
    if "SELECT workspace_id, shard, total_usage FROM tr_credit_balance" in sql:
        return [
            [pk[0], pk[1], int(rec.get("total_usage") or 0)]
            for pk, rec in sorted(db.typed.get("tr_credit_balance", {}).items())
        ]
    if "SUM(actual_micro)" in sql and "GROUP BY workspace_id" in sql:
        _require_pred(sql, "settled=true", "settled-actuals settled filter")
        _require_pred(sql, "settled_usage_type='Credits'", "settled-actuals usage-type filter")
        # Deliberately NOT requiring ws_shard=0: the counter sums every shard,
        # so this must too. Requiring the filter here is what let the asymmetry
        # look correct in tests.
        if "ws_shard=0" in sql:
            raise AssertionError(
                "fleet-wide settled-actuals must not filter ws_shard: total_usage "
                "is summed across shards and the ledger has to match"
            )
        return [
            [ws, amount]
            for ws, amount in sorted(
                _settled_credit_actuals(None, shard_zero_only=False).items()
            )
        ]
    if "SUM(actual_micro)" in sql:
        _require_pred(sql, "settled=true", "settled-actuals settled filter")
        _require_pred(sql, "settled_usage_type='Credits'", "settled-actuals usage-type filter")
        _require_pred(sql, "ws_shard=0", "settled-actuals shard filter")
        workspace_id = str(params["ws"])
        return [[_settled_credit_actuals(workspace_id).get(workspace_id, 0)]]
    if (
        "SELECT COUNT(*) FROM tr_reservation WHERE workspace_id=@ws AND settled=false" in sql
        # repair_typed_reserved's nonzero-shard probe is a SUPERSTRING of this
        # one; matching loosely would answer it with the all-shard count and
        # silently turn its shard check into a no-op.
        and "ws_shard!=0" not in sql
    ):
        workspace_id = str(params["ws"])
        return [[sum(
            1
            for rec in db.reservations.values()
            if rec.get("workspace_id") == workspace_id and not rec.get("settled")
        )]]
    if "/* console_api_keys */" in sql:
        _require_pred(
            sql,
            "key_index.kind='api_key_by_workspace'",
            "console-api-keys index kind",
        )
        _require_pred(
            sql,
            "key_record.id=JSON_VALUE(key_index.body, '$.key_id')",
            "console-api-keys index target",
        )
        _require_pred(
            sql,
            "JSON_VALUE(key_record.body, '$.hash')=key_record.id",
            "console-api-keys canonical key id",
        )
        _require_pred(
            sql,
            "STARTS_WITH(key_index.id, @prefix)",
            "console-api-keys workspace prefix",
        )
        _require_pred(
            sql,
            "key_index.id=CONCAT(@workspace_id, '#', key_record.id)",
            "console-api-keys canonical workspace index",
        )
        _require_pred(
            sql,
            "JSON_VALUE(key_record.body, '$.workspace_id')=@workspace_id",
            "console-api-keys ownership boundary",
        )
        _require_pred(
            sql,
            "key_limit.shard<COALESCE(",
            "console-api-keys configured shard bound",
        )
        _require_pred(
            sql,
            "ORDER BY JSON_VALUE(key_record.body, '$.created_at') DESC",
            "console-api-keys newest-first ordering",
        )

        workspace_id = str(params["workspace_id"])
        prefix = str(params["prefix"])
        keys: list[tuple[str, str, dict[str, Any]]] = []
        for (row_kind, index_id), index_row in db.rows.items():
            if row_kind != "api_key_by_workspace" or not index_id.startswith(prefix):
                continue
            key_id = str(json.loads(index_row.body).get("key_id", ""))
            key_row = db.rows.get(("api_key", key_id))
            if key_row is None:
                continue
            key_body = json.loads(key_row.body)
            if (
                index_id != f"{workspace_id}#{key_id}"
                or key_body.get("hash") != key_id
                or key_body.get("workspace_id") != workspace_id
            ):
                continue
            keys.append((str(key_body.get("created_at", "")), key_id, key_body))
        keys.sort(key=lambda item: item[1])
        keys.sort(key=lambda item: item[0], reverse=True)

        _require_pred(sql, "@include_disabled OR", "key-list disabled filter")
        _require_pred(sql, "LIMIT @limit OFFSET @offset", "key-list page bounds")
        if not params["include_disabled"]:
            keys = [key for key in keys if not key[2].get("disabled", False)]
        offset = int(params["offset"])
        keys = keys[offset:offset + int(params["limit"])]

        output: list[list[Any]] = []
        usage_columns = (
            "shard",
            "usage",
            "byok_usage",
            "reserved",
            "day_usage",
            "day_start",
            "week_usage",
            "week_start",
            "month_usage",
            "month_start",
        )
        for _created_at, key_id, key_body in keys:
            shard_count = int(key_body.get("usage_shard_count", 1))
            usage_rows = [
                record
                for record in db.typed.get("tr_key_limit", {}).values()
                if record.get("key_hash") == key_id
                and 0 <= int(record.get("shard", 0)) < shard_count
            ]
            usage_rows.sort(key=lambda record: int(record.get("shard", 0)))
            if not usage_rows:
                output.append([json.dumps(key_body), *([None] * len(usage_columns))])
                continue
            output.extend(
                [json.dumps(key_body), *(record.get(column) for column in usage_columns)]
                for record in usage_rows
            )
        return output
    if "/* custom_model_list_for_user */" in sql:
        return _execute_owner_model_list(
            db,
            sql,
            params,
            index_kind="custom_model_by_user",
            model_kind="custom_model",
        )
    if "/* user_model_list_for_user */" in sql:
        return _execute_owner_model_list(
            db,
            sql,
            params,
            index_kind="user_provided_model_by_user",
            model_kind="user_provided_model",
        )
    if "/* user_models_by_id */" in sql:
        _require_pred(
            sql,
            "WHERE kind='user_provided_model' AND id IN UNNEST(@model_ids)",
            "user-model batch IDs",
        )
        return [
            [model_id, row.body]
            for model_id in params["model_ids"]
            if (row := db.rows.get(("user_provided_model", str(model_id)))) is not None
        ]
    if "/* auth_session_context */" in sql:
        _require_pred(
            sql,
            "lookup_record.kind='auth_session_lookup'",
            "session-auth-context lookup kind",
        )
        _require_pred(
            sql,
            "session_record.id=JSON_VALUE(lookup_record.body, '$.session_id')",
            "session-auth-context lookup join",
        )
        _require_pred(
            sql,
            "user_record.kind='user' AND user_record.id=resolved.user_id",
            "session-auth-context user join",
        )
        _require_pred(
            sql,
            "member_record.kind='member'",
            "session-auth-context membership kind",
        )
        _require_pred(
            sql,
            "JSON_VALUE(member_record.body, '$.user_id')=resolved.user_id",
            "session-auth-context membership boundary",
        )
        _require_pred(
            sql,
            "member_record.id=CONCAT(JSON_VALUE(member_record.body, '$.workspace_id'), '#', resolved.user_id)",
            "session-auth-context canonical membership key",
        )
        _require_pred(
            sql,
            "workspace_record.id=JSON_VALUE(member_record.body, '$.workspace_id')",
            "session-auth-context workspace join",
        )
        _require_pred(
            sql,
            "ORDER BY member_record.id",
            "session-auth-context deterministic workspace order",
        )
        lookup = db.rows.get(("auth_session_lookup", str(params["lookup_hash"])))
        if lookup is None:
            return []
        session_id = str(json.loads(lookup.body)["session_id"])
        session = db.rows.get(("auth_session", session_id))
        if session is None:
            return []
        user_id = str(json.loads(session.body)["user_id"])
        user = db.rows.get(("user", user_id))
        members = sorted(
            (
                (entity_id, row)
                for (row_kind, entity_id), row in db.rows.items()
                if row_kind == "member"
                and str(json.loads(row.body).get("user_id")) == user_id
                and entity_id
                == f"{json.loads(row.body).get('workspace_id')}#{user_id}"
            ),
            key=lambda item: item[0],
        )
        if not members:
            return [[session.body, user.body if user is not None else None, None, None]]
        rows: list[list[Any]] = []
        for _member_id, member in members:
            workspace_id = str(json.loads(member.body)["workspace_id"])
            workspace = db.rows.get(("workspace", workspace_id))
            rows.append(
                [
                    session.body,
                    user.body if user is not None else None,
                    workspace.body if workspace is not None else None,
                    member.body,
                ]
            )
        return rows
    if "/* api_key_auth_context */" in sql or "/* api_key_auth_context_with_byok */" in sql:
        _require_pred(
            sql,
            "lookup_record.kind='api_key_lookup'",
            "API-key-auth-context lookup kind",
        )
        _require_pred(
            sql,
            "key_record.kind='api_key'",
            "API-key-auth-context key kind",
        )
        _require_pred(
            sql,
            "key_record.id=JSON_VALUE(lookup_record.body, '$.key_id')",
            "API-key-auth-context lookup join",
        )
        _require_pred(
            sql,
            "workspace_record.id=JSON_VALUE(key_record.body, '$.workspace_id')",
            "API-key-auth-context workspace join",
        )
        lookup = db.rows.get(("api_key_lookup", str(params["lookup_hash"])))
        if lookup is None:
            return []
        key_id = str(json.loads(lookup.body)["key_id"])
        api_key = db.rows.get(("api_key", key_id))
        if api_key is None:
            return []
        workspace_id = str(json.loads(api_key.body)["workspace_id"])
        workspace = db.rows.get(("workspace", workspace_id))
        result = [api_key.body, workspace.body if workspace is not None else None]
        if "/* api_key_auth_context_with_byok */" in sql:
            _require_pred(sql, "byok_record.kind='byok'", "BYOK kind")
            for operator, suffix in ((">=", "#"), ("<", "$")):
                _require_pred(
                    sql,
                    f"byok_record.id {operator} CONCAT(JSON_VALUE(key_record.body, '$.workspace_id'), '{suffix}')",
                    "BYOK canonical workspace primary-key range",
                )
            result.append([
                [entity_id, row.body] for (kind, entity_id), row in db.rows.items()
                if kind == "byok" and f"{workspace_id}#" <= entity_id < f"{workspace_id}$"
            ])
            _require_pred(sql, "boot_record.kind='spend_lease_boot'", "boot kind")
            _require_pred(sql, "boot_record.id=@boot_kid", "bounded boot primary key")
            boot = db.rows.get(("spend_lease_boot", params["boot_kid"]))
            result.append(boot.body if boot is not None else None)
        else:
            _require_pred(sql, "creator_record.kind='user'", "API-key-auth-context creator kind")
            _require_pred(
                sql,
                "creator_record.id=JSON_VALUE(key_record.body, '$.creator_user_id')",
                "API-key-auth-context creator join",
            )
            creator = db.rows.get(("user", json.loads(api_key.body).get("creator_user_id")))
            result.append(creator.body if creator is not None else None)
        return [result]

    if (
        "FROM tr_credit_movement WHERE account_id=@account_id "
        "AND movement_id=@movement_id" in sql
    ):
        rec = (
            txn._typed_current(
                "tr_credit_movement",
                (str(params["account_id"]), str(params["movement_id"])),
            )
            if txn is not None
            else db.typed.get("tr_credit_movement", {}).get(
                (str(params["account_id"]), str(params["movement_id"]))
            )
        )
        if rec is None:
            return []
        columns = [
            column.strip()
            for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [[rec.get(column) for column in columns]]
    if (
        "FROM tr_credit_movement WHERE account_id=@account_id "
        "AND kind='user_transfer_out' AND created_at>=@day_start" in sql
    ):
        total = sum(
            -int(rec["amount_microdollars"])
            for rec in _typed_rows("tr_credit_movement")
            if rec["account_id"] == params["account_id"]
            and rec["kind"] == "user_transfer_out"
            and rec["created_at"] >= params["day_start"]
        )
        return [[total]]
    if (
        "SELECT shard, total_credits, total_usage, reserved "
        "FROM tr_credit_balance WHERE workspace_id=@workspace_id" in sql
    ):
        rows = [
            rec
            for rec in _typed_rows("tr_credit_balance")
            if rec["workspace_id"] == params["workspace_id"]
            and 0 <= int(rec["shard"]) < int(params["shard_count"])
        ]
        rows.sort(key=lambda rec: int(rec["shard"]))
        return [
            [rec["shard"], rec["total_credits"], rec["total_usage"], rec["reserved"]]
            for rec in rows
        ]
    if (
        "FROM tr_credit_movement " in sql
        and "WHERE kind='custom_model_payout' AND created_at>=@since" in sql
    ):
        movements = [
            dict(rec)
            for rec in db.typed.get("tr_credit_movement", {}).values()
            if rec["kind"] == "custom_model_payout"
            and rec["created_at"] >= params["since"]
        ]
        movements.sort(
            key=lambda rec: (
                rec["created_at"],
                rec["account_id"],
                rec["movement_id"],
            )
        )
        columns = [
            column.strip()
            for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [[rec.get(column) for column in columns] for rec in movements]
    if "FROM tr_credit_movement@{FORCE_INDEX=tr_credit_movement_by_time}" in sql:
        records = list(db.typed.get("tr_credit_movement", {}).items())
        visible = [
            txn._typed_current("tr_credit_movement", pk) if txn is not None else dict(rec)
            for pk, rec in records
        ]
        movements = [rec for rec in visible if rec is not None]
        movements = [rec for rec in movements if rec["account_id"] == params["account_id"]]
        if "kind IN UNNEST(@kinds)" in sql:
            movements = [rec for rec in movements if rec["kind"] in params["kinds"]]
        if "created_at < @before" in sql:
            movements = [rec for rec in movements if rec["created_at"] < params["before"]]
        if "kind='custom_model_payout'" in sql:
            totals: dict[str, int] = {}
            for rec in movements:
                custom_model_id = rec.get("custom_model_id")
                if (
                    rec["kind"] == "custom_model_payout"
                    and custom_model_id is not None
                    and rec["created_at"] >= params["since"]
                ):
                    totals[str(custom_model_id)] = totals.get(str(custom_model_id), 0) + int(
                        rec["amount_microdollars"]
                    )
            return [[model_id, total] for model_id, total in sorted(totals.items())]
        movements.sort(
            key=lambda rec: (rec["created_at"], rec["movement_id"]),
            reverse=True,
        )
        movements = movements[: int(params["limit"])]
        columns = [
            column.strip() for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [[rec.get(column) for column in columns] for rec in movements]
    if "FROM tr_earnings_balance" in sql:
        pk = (params["user_id"], 0)
        rec = (
            txn._typed_current("tr_earnings_balance", pk)
            if txn is not None
            else db.typed.get("tr_earnings_balance", {}).get(pk)
        )
        if rec is None:
            return []
        columns = [
            column.strip() for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [[rec.get(column) for column in columns]]
    if "FROM tr_user_lifetime_topup" in sql:
        pk = (params["user_id"],)
        rec = (
            txn._typed_current("tr_user_lifetime_topup", pk)
            if txn is not None
            else db.typed.get("tr_user_lifetime_topup", {}).get(pk)
        )
        return [] if rec is None else [[rec["total_microdollars"]]]
    if sql.startswith("SELECT payload FROM tr_generation"):
        generation_id = str(params["generation_id"])
        generation = (
            txn._generation_record_current(generation_id)
            if txn is not None
            else db.generation_records.get(generation_id)
        )
        return [[str(generation["payload"])]] if generation is not None else []
    if sql.startswith("SELECT payload FROM tr_gateway_authorization "):
        rows = [
            rec
            for rec in db.gateway_authorizations.values()
            if rec.get("settled")
            and rec.get("created_at") >= params["since"]
            and rec.get("payload")
        ]
        rows.sort(key=lambda rec: (rec["created_at"], rec["authorization_id"]))
        return [[str(rec["payload"])] for rec in rows]
    if "FROM tr_reservation@{FORCE_INDEX=tr_reservation_by_authorization}" in sql:
        _require_pred(sql, "WHERE authorization_id=@aid LIMIT 1", "orphan reservation guard")
        aid = params["aid"]
        if txn is not None:
            txn.read_versions.setdefault(("res_auth", aid), db.reservation_auth_versions.get(aid, 0))
        ids = set(db.reservations)
        if txn is not None:
            ids.update(op[1]["reservation_id"] for op in txn.pending_writes
                       if op[0] == "insert_reservation")
        for rid in ids:
            committed = db.reservations.get(rid)
            if committed is not None and committed.get("authorization_id") != aid:
                continue
            rec = txn._reservation_current(rid) if txn is not None else committed
            if rec is not None and rec.get("authorization_id") == aid:
                return [[rid]]
        return []
    # Guarded legacy terminal_at backfill. These narrow handlers intentionally
    # assert every real predicate they model (MF6); a production SQL regression
    # must fail tests instead of being repaired by the fake's Python filtering.
    if sql.startswith("SELECT reservation_id FROM tr_reservation"):
        _require_pred(
            sql,
            "WHERE settled AND terminal_at IS NULL",
            "reservation-terminal-backfill-scan",
        )
        _require_pred(
            sql,
            "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox o",
            "reservation-terminal-backfill-scan",
        )
        _require_pred(
            sql,
            "o.authorization_id = tr_reservation.authorization_id",
            "reservation-terminal-backfill-scan",
        )
        _require_pred(
            sql,
            f"o.status IN ({_GUARD_STATUS_SQL})",
            "reservation-terminal-backfill-scan",
        )
        _require_pred(
            sql,
            "ORDER BY reservation_id LIMIT @batch",
            "reservation-terminal-backfill-scan",
        )
        rows = [
            [rid]
            for rid, rec in sorted(db.reservations.items())
            if rec.get("settled")
            and rec.get("terminal_at") is None
            and not any(
                outbox.get("authorization_id") == rec.get("authorization_id")
                and outbox.get("status") in GUARD_STATUSES
                for outbox in db.settle_outbox.values()
            )
        ]
        return rows[: int(params["batch"])]
    if sql.startswith("SELECT COUNT(*) FROM tr_reservation") and not params:
        if "AND EXISTS (SELECT 1 FROM tr_settle_outbox o" in sql:
            _require_pred(
                sql,
                "WHERE settled AND terminal_at IS NULL",
                "reservation-terminal-backfill-excluded-count",
            )
            _require_pred(
                sql,
                "o.authorization_id = tr_reservation.authorization_id",
                "reservation-terminal-backfill-excluded-count",
            )
            _require_pred(
                sql,
                f"o.status IN ({_GUARD_STATUS_SQL})",
                "reservation-terminal-backfill-excluded-count",
            )
            return [
                [
                    sum(
                        1
                        for rec in db.reservations.values()
                        if rec.get("settled")
                        and rec.get("terminal_at") is None
                        and any(
                            outbox.get("authorization_id") == rec.get("authorization_id")
                            and outbox.get("status") in GUARD_STATUSES
                            for outbox in db.settle_outbox.values()
                        )
                    )
                ]
            ]
        if "terminal_at IS NULL" in sql:
            _require_pred(
                sql,
                "WHERE settled AND terminal_at IS NULL",
                "reservation-terminal-backfill-candidate-count",
            )
            return [
                [
                    sum(
                        1
                        for rec in db.reservations.values()
                        if rec.get("settled") and rec.get("terminal_at") is None
                    )
                ]
            ]
        if "terminal_at IS NOT NULL" in sql:
            _require_pred(
                sql,
                "WHERE settled AND terminal_at IS NOT NULL",
                "reservation-terminal-backfill-armed-count",
            )
            return [
                [
                    sum(
                        1
                        for rec in db.reservations.values()
                        if rec.get("settled") and rec.get("terminal_at") is not None
                    )
                ]
            ]
        _require_pred(
            sql,
            "WHERE NOT settled",
            "reservation-terminal-backfill-open-count",
        )
        return [[sum(1 for rec in db.reservations.values() if not rec.get("settled"))]]
    if sql.startswith("SELECT COUNT(*) FROM tr_gateway_authorization"):
        _require_pred(
            sql,
            "WHERE settled AND terminal_at IS NULL",
            "gateway-authorization-terminal-backfill-cross-check",
        )
        return [
            [
                sum(
                    1
                    for rec in db.gateway_authorizations.values()
                    if rec.get("settled") and rec.get("terminal_at") is None
                )
            ]
        ]
    # Reaper scan: expired unsettled reservations. This must precede the generic
    # tr_settle_outbox dispatcher because the guarded scan names both tables; match
    # the more specific query first.
    reaper_scan = (
        "SELECT reservation_id, authorization_id, credit_reserved_micro, key_reserved_micro "
        "FROM tr_reservation"
    )
    if sql in _FROZEN_REAPER_SCANS:
        # The frozen reference's own scan (tests/fakes/frozen_package.py),
        # matched whole: no index, no order, and leased rows among the others.
        frozen_out: list[list] = []
        for rid, rec in db.reservations.items():
            expires_at = rec.get("expires_at")
            if (
                rec.get("settled") or expires_at is None
                or _utc_datetime(expires_at) >= _utc_datetime(params["now"])
                or "NOT EXISTS" in sql and any(
                    row.get("authorization_id") == rec.get("authorization_id")
                    and row.get("status") in GUARD_STATUSES
                    for row in db.settle_outbox.values()
                )
            ):
                continue
            frozen_out.append([
                rid, rec.get("authorization_id"), rec.get("credit_reserved_micro"), rec.get("key_reserved_micro"),
            ])
        return frozen_out[: int(params["limit"])]
    if reaper_scan in sql:
        _require_pred(
            sql,
            "FROM tr_reservation@{FORCE_INDEX=tr_reservation_by_expiry} WHERE settled=false ",
            "reaper-scan",
        )
        _require_pred(sql, "expires_at < @now", "reaper-scan")
        _require_pred(
            sql,
            "AND NOT EXISTS (SELECT 1 FROM tr_gateway_authorization a "
            "WHERE a.authorization_id = tr_reservation.authorization_id "
            "AND a.lease_id IS NOT NULL)",
            "reaper-scan-unleased",
        )
        _require_pred(sql, "ORDER BY expires_at, reservation_id LIMIT @limit", "reaper-scan")
        guarded = "FROM tr_settle_outbox o" in sql
        if guarded:
            _require_pred(
                sql,
                "o.authorization_id = tr_reservation.authorization_id",
                "reaper-scan-guard",
            )
            _require_pred(sql, f"o.status IN ({_GUARD_STATUS_SQL})", "reaper-scan-guard")
        now = params["now"]
        limit = int(params.get("limit", 100))
        out: list[list] = []
        for rid, rec in _expired_open_reservations(db, now):
            aid = rec.get("authorization_id")
            auth_rec = db.gateway_authorizations.get(aid) if aid is not None else None
            if auth_rec is not None and auth_rec.get("lease_id") is not None:
                continue
            if guarded:
                # Model NOT EXISTS semantics before LIMIT (MF6): a dropped guard
                # predicate must fail tests instead of letting frozen rows consume
                # the reaper's scan window.
                if any(
                    row.get("authorization_id") == aid and row.get("status") in GUARD_STATUSES
                    for row in db.settle_outbox.values()
                ):
                    continue
            out.append(
                [
                    rid,
                    rec.get("authorization_id"),
                    rec.get("credit_reserved_micro"),
                    rec.get("key_reserved_micro"),
                ]
            )
            if len(out) >= limit:
                break
        return out
    # Leased reaper scan: expired unsettled leased reservations, earliest first.
    if (
        "FROM tr_reservation@{FORCE_INDEX=tr_reservation_by_expiry} "
        "WHERE settled=false AND expires_at < @now" in sql
    ):
        _require_pred(
            sql,
            "SELECT authorization_id, credit_reserved_micro, key_reserved_micro "
            "FROM tr_reservation@{FORCE_INDEX=tr_reservation_by_expiry} ",
            "leased-reaper-scan",
        )
        _require_pred(sql, "expires_at < @now", "leased-reaper-scan")
        _require_pred(
            sql,
            "AND EXISTS (SELECT 1 FROM tr_gateway_authorization a "
            "WHERE a.authorization_id = tr_reservation.authorization_id "
            "AND a.lease_id IS NOT NULL)",
            "leased-reaper-scan-leased",
        )
        _require_pred(
            sql,
            "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox o "  # noqa: S608
            "WHERE o.authorization_id = tr_reservation.authorization_id "
            f"AND o.status IN ({_GUARD_STATUS_SQL}))",
            "leased-reaper-scan-guard",
        )
        _require_pred(
            sql,
            "ORDER BY expires_at, reservation_id LIMIT @limit",
            "leased-reaper-scan",
        )
        now = params["now"]
        limit = int(params["limit"])
        if limit <= 0:
            return []
        leased_out: list[list] = []
        for _rid, rec in _expired_open_reservations(db, now):
            aid = rec.get("authorization_id")
            if aid is None:
                continue
            auth_rec = db.gateway_authorizations.get(aid)
            if auth_rec is None or auth_rec.get("lease_id") is None:
                continue
            if any(
                row.get("authorization_id") == aid and row.get("status") in GUARD_STATUSES
                for row in db.settle_outbox.values()
            ):
                continue
            leased_out.append(
                [
                    aid,
                    rec.get("credit_reserved_micro"),
                    rec.get("key_reserved_micro"),
                ]
            )
            if len(leased_out) >= limit:
                break
        return leased_out
    # tr_settle_outbox (durable settle outbox) — modeled explicitly so a guard/
    # column/status typo makes a test FAIL rather than silently matching a
    # generic branch (the substring-collision hazard the design flags).
    if "tr_settle_outbox" in sql:
        return _execute_settle_outbox_sql(db, txn, sql, params)
    if "FROM tr_stage_d_policy_watermark" in sql:
        plane = str(params["plane"])
        rec = (
            txn._stage_d_policy_watermark_current(plane)
            if txn is not None
            else db.stage_d_policy_watermarks.get(plane)
        )
        return [] if rec is None else [[rec.get("highest_sequence")]]
    if "FROM tr_gateway_authorization" in sql:
        if "gateway_request_id=@gateway_request_id" in sql:
            gateway_request_id = params["gateway_request_id"]
            matches = [
                rec
                for rec in db.gateway_authorizations.values()
                if rec.get("gateway_request_id") == gateway_request_id
            ]
            cols = [
                col.strip()
                for col in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
            ]
            return [[rec.get(col) for col in cols] for rec in matches]
        authorization_id = params["authorization_id"]
        rec = (
            txn._gateway_authorization_current(authorization_id)
            if txn is not None
            else db.gateway_authorizations.get(authorization_id)
        )
        if rec is None:
            return []
        cols = [col.strip() for col in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")]
        return [[rec.get(col) for col in cols]]
    # Repair: any OPEN holds on a nonzero shard? (checked first — its query string
    # contains the generic count substrings below.)
    if "key_shard!=0" in sql:
        kh = params["kh"]
        return [
            [
                sum(
                    1
                    for rec in db.reservations.values()
                    if rec.get("key_hash") == kh
                    and not rec.get("settled")
                    and rec.get("key_shard", 0) != 0
                )
            ]
        ]
    if "ws_shard!=0" in sql:
        ws = params["ws"]
        return [
            [
                sum(
                    1
                    for rec in db.reservations.values()
                    if rec.get("workspace_id") == ws
                    and not rec.get("settled")
                    and rec.get("ws_shard", 0) != 0
                )
            ]
        ]
    if (
        "FROM tr_reservation WHERE workspace_id=@ws AND settled=false" in sql
        and "GROUP BY credit_shard, ws_shard" in sql
    ):
        ws = params["ws"]
        groups: dict[tuple[Any, Any], list[int]] = {}
        for rec in db.reservations.values():
            if rec.get("workspace_id") != ws or rec.get("settled"):
                continue
            group = (rec.get("credit_shard"), rec.get("ws_shard", 0))
            values = groups.setdefault(group, [0, 0])
            values[0] += 1
            values[1] += int(rec.get("credit_reserved_micro") or 0)
        return [
            [credit_shard, ws_shard, values[0], values[1]]
            for (credit_shard, ws_shard), values in groups.items()
        ]
    if (
        "FROM tr_reservation WHERE key_hash=@kh AND settled=false" in sql
        and "GROUP BY key_shard" in sql
    ):
        kh = params["kh"]
        groups: dict[Any, list[int]] = {}
        for rec in db.reservations.values():
            if rec.get("key_hash") != kh or rec.get("settled"):
                continue
            shard = rec.get("key_shard", 0)
            values = groups.setdefault(shard, [0, 0])
            values[0] += 1
            values[1] += int(rec.get("key_reserved_micro") or 0)
        return [[shard, values[0], values[1]] for shard, values in groups.items()]
    # Open typed holds for this workspace. Checked BEFORE the generic count
    # below, which this query string contains.
    if "COUNT(*) FROM tr_reservation WHERE workspace_id=@ws AND settled = false" in sql:
        ws = params["ws"]
        return [
            [
                sum(
                    1
                    for rec in db.reservations.values()
                    if rec.get("workspace_id") == ws and not rec.get("settled")
                )
            ]
        ]
    if "COUNT(*) FROM tr_reservation WHERE key_hash=@kh AND settled = false" in sql:
        kh = params["kh"]
        return [
            [
                sum(
                    1
                    for rec in db.reservations.values()
                    if rec.get("key_hash") == kh and not rec.get("settled")
                )
            ]
        ]
    # Flip-reconcile: does this workspace have ANY typed reservation history?
    if "COUNT(*) FROM tr_reservation WHERE workspace_id=@ws" in sql:
        ws = params["ws"]
        return [[sum(1 for rec in db.reservations.values() if rec.get("workspace_id") == ws)]]
    # Repair: open holds for ONE scope (checked before the grouped sums below,
    # which match the same SUM(...) substring).
    if "SUM(credit_reserved_micro)" in sql and "workspace_id=@ws" in sql:
        ws = params["ws"]
        return [
            [
                sum(
                    rec.get("credit_reserved_micro") or 0
                    for rec in db.reservations.values()
                    if rec.get("workspace_id") == ws
                    and not rec.get("settled")
                    and rec.get("ws_shard", 0) == 0
                )
            ]
        ]
    if "SUM(key_reserved_micro)" in sql and "key_hash=@kh" in sql:
        kh = params["kh"]
        return [
            [
                sum(
                    rec.get("key_reserved_micro") or 0
                    for rec in db.reservations.values()
                    if rec.get("key_hash") == kh
                    and not rec.get("settled")
                    and rec.get("key_shard", 0) == 0
                )
            ]
        ]
    # Invariant auditor: open typed-origin holds summed by (scope, shard).
    if "SUM(credit_reserved_micro)" in sql:
        sums: dict[tuple, int] = {}
        for rec in db.reservations.values():
            if not rec.get("settled") and rec.get("workspace_id") is not None:
                grp = (
                    rec["workspace_id"],
                    rec.get("credit_shard"),
                    rec.get("ws_shard", 0),
                )
                sums[grp] = sums.get(grp, 0) + (rec.get("credit_reserved_micro") or 0)
        return [
            [ws, credit_shard, ws_shard, total]
            for (ws, credit_shard, ws_shard), total in sums.items()
        ]
    if "SUM(key_reserved_micro)" in sql:
        ksums: dict[tuple, int] = {}
        for rec in db.reservations.values():
            if not rec.get("settled") and rec.get("key_hash") is not None:
                grp = (rec["key_hash"], rec.get("key_shard", 0))
                ksums[grp] = ksums.get(grp, 0) + (rec.get("key_reserved_micro") or 0)
        return [[kh, shard, total] for (kh, shard), total in ksums.items()]
    if "legacy_reshard_guard" in sql:
        cutoff = params["cutoff"]
        grouped: dict[tuple[str | None, str | None], list[int]] = {}
        for (row_kind, _entity_id), row in db.rows.items():
            if row_kind != "reservation":
                continue
            body = json.loads(row.body)
            if body.get("settled") is not False:
                continue
            key = (body.get("workspace_id"), body.get("key_hash"))
            counts = grouped.setdefault(key, [0, 0])
            raw_created = body.get("created_at")
            try:
                created = dt.datetime.fromisoformat(str(raw_created).replace("Z", "+00:00"))
                if created.tzinfo is None:
                    raise ValueError("naive timestamp")
            except (TypeError, ValueError):
                counts[0] += 1
                continue
            counts[0 if created >= cutoff else 1] += 1
        return [
            [workspace_id, key_hash, counts[0], counts[1]]
            for (workspace_id, key_hash), counts in sorted(
                grouped.items(), key=lambda item: repr(item[0])
            )
        ]
    # tr_reservation reads (idempotency replay + by-id for settle/reaper).
    if "FROM tr_reservation WHERE idempotency_scope=@scope" in sql:
        scope = params["scope"]
        rid = None
        if txn is not None:
            for op in reversed(txn.pending_writes):
                if op[0] == "insert_reservation" and op[1].get("idempotency_scope") == scope:
                    rid = op[1]["reservation_id"]
                    break
            if rid is None:
                rid = db.reservation_idemp.get(scope)
            idemp_key = ("idemp", scope)
            if idemp_key not in txn.read_versions:
                txn.read_versions[idemp_key] = 1 if scope in db.reservation_idemp else 0
        else:
            rid = db.reservation_idemp.get(scope)
        if rid is None:
            return []
        rec = txn._reservation_current(rid) if txn is not None else db.reservations.get(rid)
        if rec is None:
            return []
        cols = [c.strip() for c in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")]
        return [[rec.get(c) for c in cols]]
    if "FROM tr_reservation WHERE reservation_id=@rid" in sql:
        rid = params["rid"]
        rec = txn._reservation_current(rid) if txn is not None else db.reservations.get(rid)
        if rec is None:
            return []
        cols = [c.strip() for c in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")]
        return [[rec.get(c) for c in cols]]
    # Typed key-limit point-read (reserve_key 0-row classification). Honors the
    # WHERE, so it must precede the full-scan branch below.
    compact_sql = sql.replace(" ", "")
    if "FROM tr_key_limit WHERE key_hash=@kh" in sql and "shard<@shard_count" in compact_sql:
        items = [
            (pk, rec)
            for pk, rec in db.typed.get("tr_key_limit", {}).items()
            if rec.get("key_hash") == params["kh"]
            and 0 <= int(rec.get("shard", 0)) < int(params["shard_count"])
        ]
        items.sort(key=lambda item: int(item[1].get("shard", 0)))
        recs = [
            txn._typed_current("tr_key_limit", pk) if txn is not None else dict(rec)
            for pk, rec in items
        ]
        cols = [c.strip() for c in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")]
        return [[rec.get(c) for c in cols] for rec in recs if rec is not None]
    if sql == "SELECT 1 FROM tr_key_limit WHERE key_hash=@kh LIMIT 1":
        pks = txn._typed_pks("tr_key_limit") if txn is not None else db.typed.get("tr_key_limit", {})
        for pk in pks:
            if pk[0] == params["kh"]:
                rec = (txn._typed_current("tr_key_limit", pk) if txn is not None
                       else db.typed["tr_key_limit"][pk])
                if rec is not None:
                    return [[1]]
        return []
    if "FROM tr_key_limit WHERE key_hash=@kh" in sql:
        # `shard` may be a literal 0 in the SQL (window/typed-usage point reads)
        # rather than a bound param (reserve_key classification).
        pk = (params["kh"], params.get("shard", 0))
        rec = (
            txn._typed_current("tr_key_limit", pk)
            if txn is not None
            else db.typed.get("tr_key_limit", {}).get(pk)
        )
        if rec is None:
            return []
        cols = [c.strip() for c in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")]
        return [[rec.get(c) for c in cols]]
    if sql.startswith(
        "SELECT workspace_id, shard, trust_tier, trust_latched_at, trust_override_tier, "
        "trust_computed_at, trust_reconciled_through FROM tr_credit_balance"
    ):
        columns = [
            column.strip()
            for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        recs = sorted(
            db.typed.get("tr_credit_balance", {}).values(),
            key=lambda rec: (str(rec.get("workspace_id")), int(rec.get("shard", 0))),
        )
        if "ids" in params:
            wanted = set(params["ids"])
            recs = [rec for rec in recs if str(rec.get("workspace_id")) in wanted]
        return [[rec.get(column) for column in columns] for rec in recs]
    if "SELECT DISTINCT workspace_id FROM tr_credit_balance" in sql:
        return [
            [workspace_id]
            for workspace_id in sorted(
                {str(pk[0]) for pk in db.typed.get("tr_credit_balance", {})}
            )
        ]
    if "FROM tr_trust_backfill" in sql:
        rows = [
            row for row in _typed_rows("tr_trust_backfill")
            if all(
                row.get(column) == params[column]
                for column in _TYPED_PRIMARY_KEYS["tr_trust_backfill"]
                if column in params
            )
        ]
        if "completed_at IS NOT NULL" in sql:
            rows = [
                row for row in rows
                if row.get("completed_at") is not None
                and row.get("unmatched_count") == 0
                and row.get("semantic_mismatch_count") == 0
            ]
        columns = [
            column.strip()
            for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [[row.get(column) for column in columns] for row in rows]
    if "FROM tr_owner_workspace" in sql:
        rows = _typed_rows("tr_owner_workspace")
        if "owner" in params:
            rows = [
                row for row in rows if row.get("owner_user_id") == params["owner"]
            ]
        rows.sort(
            key=lambda row: (
                str(row.get("owner_user_id")), str(row.get("workspace_id"))
            )
        )
        columns = [
            column.strip()
            for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [[row.get(column) for column in columns] for row in rows]
    if "FROM tr_trust_override" in sql:
        # The tier job's bulk read (trust_tier_bulk.BULK_OVERRIDES_SQL) reads
        # a list of workspaces, @ids, rather than one @pk.
        rows = [
            row
            for row in _typed_rows("tr_trust_override")
            if ("pk" not in params or row.get("workspace_id") == params["pk"])
            and ("ids" not in params or row.get("workspace_id") in set(params["ids"]))
        ]
        columns = [
            column.strip()
            for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [[row.get(column) for column in columns] for row in rows]
    if "FROM tr_trust_demotion_remainder" in sql:
        rows = _typed_rows("tr_trust_demotion_remainder")
        if "owner" in params:
            rows = [
                row
                for row in rows
                if row.get("owner_user_id") == params["owner"]
                and row.get("workspace_id") == params["workspace"]
            ]
        rows.sort(key=lambda row: row.get("created_at"))
        if "limit" in params:
            rows = rows[: int(params["limit"])]
        columns = [
            column.strip()
            for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [[row.get(column) for column in columns] for row in rows]
    if "FROM tr_trust_event" in sql:
        workspace = params.get("pk", params.get("workspace_id"))
        if txn is not None and workspace is not None:
            txn.trust_event_ranges.setdefault(workspace, copy.deepcopy({
                pk: row for pk, row in db.typed.get("tr_trust_event", {}).items()
                if pk[0] == workspace
            }))
        cols = [
            column.strip()
            for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        keys = set(db.typed.get("tr_trust_event", {}))
        if txn is not None:
            keys.update(
                op[2]
                for op in txn.pending_writes
                if op[0] in {"insert_typed_dml", "update_typed"}
                and op[1] == "tr_trust_event"
            )
        rows = [
            txn._typed_current("tr_trust_event", pk)
            if txn is not None
            else db.typed.get("tr_trust_event", {}).get(pk)
            for pk in keys
        ]
        rows = [row for row in rows if row is not None]
        if "@pk" in sql:
            rows = [row for row in rows if row.get("workspace_id") == params["pk"]]
        if "@workspace_id" in sql:
            rows = [
                row for row in rows if row.get("workspace_id") == params["workspace_id"]
            ]
        if "event_id" in params:
            rows = [row for row in rows if row.get("event_id") == params["event_id"]]
        if "ids" in params:
            wanted = set(params["ids"])
            rows = [row for row in rows if row.get("workspace_id") in wanted]
        if "provider" in params:
            rows = [row for row in rows if row.get("provider") == params["provider"]]
        if "original_payment_ref" in params:
            rows = [
                row
                for row in rows
                if row.get("original_payment_ref") == params["original_payment_ref"]
            ]
        if "adverse_ref" in params:
            rows = [
                row for row in rows if row.get("adverse_ref") == params["adverse_ref"]
            ]
        if "kind='payment'" in sql:
            rows = [row for row in rows if row.get("kind") == "payment"]
        if "kind!='payment'" in sql:
            rows = [row for row in rows if row.get("kind") != "payment"]
        if "unrecovered_micro>0" in sql:
            rows = [row for row in rows if int(row.get("unrecovered_micro") or 0) > 0]
        if "ORDER BY occurred_at, event_id" in sql:
            rows.sort(key=lambda row: (row.get("occurred_at"), row.get("event_id")))
        if cols == ["COALESCE(SUM(unrecovered_micro)", "0)"]:
            return [[sum(int(row.get("unrecovered_micro") or 0) for row in rows)]]
        if cols and cols[0].startswith("DISTINCT "):
            # SELECT DISTINCT <columns>: one row per distinct value tuple.
            names = [cols[0][len("DISTINCT "):].strip(), *cols[1:]]
            values = {tuple(row.get(column) for column in names) for row in rows}
            return [list(value) for value in sorted(values, key=str)]
        return [[row.get(column) for column in cols] for row in rows]
    if "FROM tr_trust_inbox" in sql:
        keys = set(db.typed.get("tr_trust_inbox", {}))
        if txn is not None:
            keys.update(
                op[2]
                for op in txn.pending_writes
                if op[0] in {"insert_typed_dml", "update_typed", "delete_typed"}
                and op[1] == "tr_trust_inbox"
            )
        rows = [
            txn._typed_current("tr_trust_inbox", pk)
            if txn is not None
            else db.typed.get("tr_trust_inbox", {}).get(pk)
            for pk in keys
        ]
        rows = [row for row in rows if row is not None]
        if "provider" in params:
            rows = [row for row in rows if row.get("provider") == params["provider"]]
        if "adverse_ref" in params:
            rows = [row for row in rows if row.get("adverse_ref") == params["adverse_ref"]]
        if "kind='trust_inbox_resolution'" in sql:
            rows = [row for row in rows if ("trust_inbox_resolution",
                    f"{row['provider']}:{row['adverse_ref']}") not in db.rows]
        if "older_than" in params:
            rows = [row for row in rows if row.get("received_at") < params["older_than"]]
        rows.sort(
            key=lambda row: (
                row.get("received_at"),
                row.get("provider"),
                row.get("adverse_ref"),
            )
        )
        cols = [
            column.strip()
            for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [[row.get(column) for column in cols] for row in rows]
    # Typed counter tables: full scan (Step 2 reconcile) OR a single-row read by
    # pk (the typed_balance overlay uses WHERE <pk_col>=@pk AND shard=0).
    for typed_table in ("tr_credit_balance", "tr_key_limit"):
        if f"FROM {typed_table}" in sql:
            cols = _select_columns(sql)
            items = list(db.typed.get(typed_table, {}).items())
            if txn is not None:
                # Rows this transaction inserted by DML are visible to its reads.
                known = {pk for pk, _ in items}
                items += [
                    (op[2], op[3])
                    for op in txn.pending_writes
                    if op[0] == "insert_typed_dml" and op[1] == typed_table and op[2] not in known
                ]
            pk_col = "workspace_id" if typed_table == "tr_credit_balance" else "key_hash"
            if "shard_count" in params:
                # A full sharded read of one tenant: the credit-escrow headroom
                # read, and tr_key_limit's reshard read on the same shape. The
                # clauses below are re-implemented in Python only IF present in
                # the SQL, so a dropped clause would silently become a no-op
                # instead of a failure. Losing the pk bound returns EVERY
                # tenant's shard rows keyed by shard number — the escrow would
                # then plan against another workspace's balance; losing the
                # shard bound or the ordering breaks the completeness check
                # that makes an incomplete shard set fail closed.
                what = f"{typed_table}-sharded-read"
                _require_pred(sql, f"WHERE {pk_col}=@pk", what)
                _require_pred(sql, "shard>=0 AND shard<@shard_count", what)
                _require_pred(sql, "ORDER BY shard", what)
            if "@ws" in sql:
                items = [(pk, rec) for pk, rec in items if rec.get(pk_col) == params["ws"]]
                if "shard=@shard" in sql:
                    items = [(pk, rec) for pk, rec in items if rec.get("shard", 0) == params["shard"]]
            if f"WHERE {pk_col}=@{pk_col}" in sql:
                # The watermark reads name the tenant by column, not @pk.
                items = [(pk, rec) for pk, rec in items if rec.get(pk_col) == params[pk_col]]
                if "ORDER BY shard" in sql:
                    items.sort(key=lambda item: int(item[1].get("shard", 0)))
            if "@pk" in sql:
                items = [(pk, rec) for pk, rec in items if rec.get(pk_col) == params["pk"]]
                if "shard=0" in sql.replace(" ", ""):
                    items = [(pk, rec) for pk, rec in items if rec.get("shard", 0) == 0]
                if "shard<@shard_count" in sql.replace(" ", ""):
                    items = [
                        (pk, rec)
                        for pk, rec in items
                        if 0 <= int(rec.get("shard", 0)) < int(params["shard_count"])
                    ]
                if "ORDER BY shard" in sql:
                    items.sort(key=lambda item: int(item[1].get("shard", 0)))
            recs = [
                txn._typed_current(typed_table, pk) if txn is not None else dict(rec)
                for pk, rec in items
            ]
            recs = [rec for rec in recs if rec is not None]
            return [[_typed_column(rec, c) for c in cols] for rec in recs]
    if "SELECT id, body FROM tr_entities WHERE kind='workspace'" in sql:
        rows = sorted(
            (entity_id, row.body)
            for (row_kind, entity_id), row in db.rows.items()
            if row_kind == "workspace"
        )
        return [[entity_id, body] for entity_id, body in rows]
    if "AND id>@after" in sql:
        # Paged PK-prefix scan of one kind (the credit-transfer recovery
        # queue). Reads committed rows plus this transaction's own pending
        # entity DML, so a queue row deleted earlier in the SAME transaction
        # does not reappear in a later page.
        #
        # SQL-SENSITIVE. Losing `kind=@kind` turns this into a scan of the
        # WHOLE entity table, which in production is a read-write range lock
        # over ~14.8M rows; losing `ORDER BY id` makes the `after_id` cursor
        # meaningless, because Spanner guarantees no order without it, and the
        # recovery walk then skips escrowed transfers forever — the exact
        # failure paging was added to prevent.
        _require_pred(sql, "kind=@kind", "credit-transfer-queue-scan")
        _require_pred(sql, "ORDER BY id", "credit-transfer-queue-scan")
        after = str(params.get("after", ""))
        visible = {eid: r.body for (k, eid), r in db.rows.items() if k == kind}
        if txn is not None:
            # RANGE read: record the per-kind version so a concurrent commit
            # touching this kind aborts us, exactly as the outbox range reads
            # above do. The scan drives DELETEs, so acting on a stale range
            # would delete against state this transaction never saw.
            range_key = ("entity_kind", kind)
            if range_key not in txn.read_versions:
                txn.read_versions[range_key] = db.entity_kind_versions.get(kind, 0)
            for op in txn.pending_writes:
                if op[0] in ("insert_entity_dml", "update_entity_dml") and op[1] == kind:
                    visible[op[2]] = op[3]
                elif op[0] == "delete_entity_dml" and op[1] == kind:
                    visible.pop(op[2], None)
        rows = sorted((eid, body) for eid, body in visible.items() if eid > after)
        if "LIMIT @limit" in sql:
            rows = rows[: int(params["limit"])]
        cols = [c.strip() for c in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")]
        return [[(eid if c == "id" else body) for c in cols] for eid, body in rows]
    if "FORCE_INDEX=tr_receipt_key_versions" in sql:
        _require_pred(
            sql,
            "kid IS NOT NULL",
            "receipt-key version partial-index predicate",
        )
        _require_pred(
            sql,
            "att_sha256 IS NOT NULL",
            "receipt-key version partial-index predicate",
        )
        _require_pred(sql, "ORDER BY kid, att_sha256", "receipt-key version order")
        after = (str(params.get("after_kid", "")), str(params.get("after_att_sha256", "")))
        rows: list[tuple[str, str, str]] = []
        for (row_kind, _entity_id), row in db.rows.items():
            if row_kind != kind:
                continue
            body = json.loads(row.body)
            identity = (str(body.get("kid", "")), str(body.get("att_sha256", "")))
            if not all(identity) or identity <= after:
                continue
            if "kid" in params and identity[0] != params["kid"]:
                continue
            rows.append((*identity, row.body))
        rows.sort()
        return [[body] for _, _, body in rows[: int(params["limit"])]]
    if "WHERE kind=@kind AND id=@kid AND kid IS NULL LIMIT 1" in sql:
        row = db.rows.get((kind, str(params["kid"])))
        return [] if row is None else [[row.body]]
    if "AND id=@id" in sql:
        entity_id = params["id"]
        if txn is not None:
            for op in reversed(txn.pending_writes):
                if op[0] == "upsert" and op[2] == kind and op[3] == entity_id:
                    return [[op[4]]]
                if op[0] == "delete" and op[2] == kind and op[3] == entity_id:
                    return []
            if (kind, entity_id) in txn.read_snapshots:
                snapshot = txn.read_snapshots[(kind, entity_id)]
                return [[snapshot]] if snapshot is not None else []
        row = db.rows.get((kind, entity_id))
        if row is None:
            if txn is not None:
                txn.read_snapshots[(kind, entity_id)] = None
                txn.read_versions[(kind, entity_id)] = 0
            return []
        if txn is not None:
            txn.read_snapshots[(kind, entity_id)] = row.body
            txn.read_versions[(kind, entity_id)] = row.version
        return [[row.body]]
    if "STARTS_WITH" in sql:
        prefix = params.get("prefix", "")
        if txn is not None:
            txn.entity_prefix_reads.setdefault((kind, prefix), tuple(sorted(
                (eid, row.version) for (row_kind, eid), row in db.rows.items()
                if row_kind == kind and eid.startswith(prefix)
            )))
        rows = [
            (eid, r.body) for (k, eid), r in db.rows.items() if k == kind and eid.startswith(prefix)
        ]
        rows.sort(key=lambda item: item[0])
        if "LIMIT @limit" in sql:
            rows = rows[: int(params["limit"])]
        columns = [
            column.strip() for column in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")
        ]
        return [
            [(entity_id if column == "id" else body) for column in columns]
            for entity_id, body in rows
        ]
    if "ENDS_WITH" in sql:
        suffix = params.get("suffix", "")
        rows = [
            (eid, r.body) for (k, eid), r in db.rows.items() if k == kind and eid.endswith(suffix)
        ]
        rows.sort(key=lambda item: item[0])
        if "LIMIT @limit" in sql:
            rows = rows[: int(params["limit"])]
        return [[body] for _, body in rows]
    if "SELECT id FROM tr_entities WHERE kind=@kind AND id>@cursor" in sql:
        ids = sorted(eid for k, eid in db.rows if k == kind and eid > params["cursor"])
        return [[eid] for eid in ids[:int(params["limit"])]]
    if "SELECT id, body FROM tr_entities WHERE kind=@kind" in sql:
        rows = [(eid, r.body) for (k, eid), r in list(db.rows.items()) if k == kind]
        if "id IN UNNEST(@ids)" in sql:
            rows = [(eid, body) for eid, body in rows if eid in params["ids"]]
            if txn is not None:
                for entity_id in params["ids"]:
                    row = db.rows.get((kind, entity_id))
                    txn.read_versions[(kind, entity_id)] = row.version if row else 0
        rows.sort(key=lambda item: item[0])
        return [[entity_id, body] for entity_id, body in rows]
    if "WHERE kind=@kind" in sql:
        rows = [(eid, r.body) for (k, eid), r in db.rows.items() if k == kind]
        rows.sort(key=lambda item: item[0])
        if "LIMIT @limit" in sql:
            rows = rows[: int(params["limit"])]
        return [[body] for _, body in rows]
    raise NotImplementedError(sql)


def _execute_owner_model_list(
    db: FakeSpannerDatabase,
    sql: str,
    params: dict[str, Any],
    *,
    index_kind: str,
    model_kind: str,
) -> list[list[str]]:
    """Model the one-statement owner-index hydration queries exactly."""
    marker = f"{model_kind}-owner-list"
    _require_pred(sql, f"model_ref.kind='{index_kind}'", f"{marker} index kind")
    _require_pred(sql, f"model_record.kind='{model_kind}'", f"{marker} model kind")
    _require_pred(
        sql,
        "model_record.id=JSON_VALUE(model_ref.body, '$.model_id')",
        f"{marker} pointer join",
    )
    _require_pred(sql, "STARTS_WITH(model_ref.id, @prefix)", f"{marker} owner index")
    _require_pred(
        sql,
        "model_ref.id=CONCAT(@owner_user_id, '#', "
        "JSON_VALUE(model_ref.body, '$.model_id'))",
        f"{marker} canonical index id",
    )
    _require_pred(
        sql,
        "JSON_VALUE(model_record.body, '$.owner_user_id')=@owner_user_id",
        f"{marker} body owner boundary",
    )
    _require_pred(
        sql,
        "ORDER BY JSON_VALUE(model_record.body, '$.created_at'), model_ref.id",
        f"{marker} deterministic order",
    )
    prefix = str(params["prefix"])
    owner_user_id = str(params["owner_user_id"])
    hydrated: list[tuple[str, str, str]] = []
    for (row_kind, ref_id), ref_row in db.rows.items():
        if row_kind != index_kind or not ref_id.startswith(prefix):
            continue
        model_id = str(json.loads(ref_row.body).get("model_id") or "")
        if ref_id != f"{owner_user_id}#{model_id}":
            continue
        model_row = db.rows.get((model_kind, model_id))
        if model_row is None:
            continue
        body = json.loads(model_row.body)
        if str(body.get("owner_user_id")) != owner_user_id:
            continue
        hydrated.append((str(body.get("created_at") or ""), ref_id, model_row.body))
    hydrated.sort(key=lambda item: (item[0], item[1]))
    return [[body] for _created_at, _ref_id, body in hydrated]


def make_fake_store(
    *,
    ready_barrier: threading.Barrier | None = None,
    request_record_write_mode: str = "legacy",
    operational_analytics_outbox_enabled: bool = False,
    generation_records_enabled: bool = False,
    analytics_outbox_enabled: bool = False,
) -> tuple[Any, FakeSpannerDatabase]:
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_gcp_analytics_outbox import SpannerAnalyticsOutbox
    from trusted_router.storage_gcp_attribution import SpannerAcquisitionAttribution
    from trusted_router.storage_gcp_auth_sessions import SpannerAuthSessions
    from trusted_router.storage_gcp_broadcast import SpannerBroadcastDestinations
    from trusted_router.storage_gcp_byok import SpannerByok
    from trusted_router.storage_gcp_custom_models import SpannerCustomModels
    from trusted_router.storage_gcp_email_blocks import SpannerEmailBlocks
    from trusted_router.storage_gcp_generations import SpannerGenerations
    from trusted_router.storage_gcp_group_buy import SpannerBedrockGroupBuy
    from trusted_router.storage_gcp_io import SpannerIO
    from trusted_router.storage_gcp_keys import SpannerApiKeys
    from trusted_router.storage_gcp_oauth_apps import SpannerOAuthApps
    from trusted_router.storage_gcp_oauth_codes import SpannerOAuthCodes
    from trusted_router.storage_gcp_operational_analytics_outbox import (
        SpannerOperationalAnalyticsOutbox,
    )
    from trusted_router.storage_gcp_rate_limits import SpannerRateLimits
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
    from trusted_router.storage_gcp_user_models import SpannerUserProvidedModels
    from trusted_router.storage_gcp_verification_tokens import SpannerVerificationTokens
    from trusted_router.storage_gcp_video_jobs import SpannerVideoJobs
    from trusted_router.storage_gcp_wallet_challenges import SpannerWalletChallenges

    db = FakeSpannerDatabase(ready_barrier=ready_barrier)
    store = object.__new__(SpannerStore)
    store._spanner = _SpannerModule
    store._param_types = _ParamTypes
    store._database = db
    store.request_record_write_mode = request_record_write_mode
    store.max_workspaces_per_owner = 25
    store.trust_qualifying_providers = frozenset({"stripe", "x402"})
    store.trust_settings = None
    store.trust_tier3_min_days = 30
    store.trust_tier3_min_paid_microdollars = 50_000_000
    store._generation_records_enabled = generation_records_enabled
    # `object.__new__` skips __init__, so every attribute the real constructor
    # sets has to be set here too.
    store._operational_analytics = None
    from trusted_router.storage_gcp_authorize import ExhaustedKeyCache
    from trusted_router.storage_gcp_credit_shards import CreditShardCountCache

    store._lifetime_cap_exhausted_keys = ExhaustedKeyCache()
    store._insufficient_credit_workspaces = ExhaustedKeyCache()
    store._credit_shard_counts = CreditShardCountCache()
    store.leased_replay_reservation_mismatches = 0
    io = SpannerIO(
        database=db,
        spanner_module=_SpannerModule,
        param_types=_ParamTypes,
        write_entity_batch=store._write_entity_batch,
        read_entity_tx=store._read_entity_tx,
        write_entity_tx=store._write_entity_tx,
        write_entity=store._write_entity,
        read_entity=store._read_entity,
        list_entities=store._list_entities,
        delete_entities=store._delete_entities,
        delete_entities_tx=store._delete_entities_tx,
    )
    store.api_keys = SpannerApiKeys(io)
    store.acquisition_store = SpannerAcquisitionAttribution(io)
    store.bedrock_group_buy_store = SpannerBedrockGroupBuy(io)
    store._operational_analytics_outbox = (
        SpannerOperationalAnalyticsOutbox(db, _ParamTypes)
        if operational_analytics_outbox_enabled
        else None
    )
    store.generation_store = SpannerGenerations(
        io,
        param_types=_ParamTypes,
        generation_records_enabled=generation_records_enabled,
        add_usage_to_key=store.api_keys.add_usage,
        analytics_outbox=(
            SpannerAnalyticsOutbox(db, _ParamTypes) if analytics_outbox_enabled else None
        ),
        operational_analytics_outbox=store._operational_analytics_outbox,
    )
    store.byok_store = SpannerByok(io)
    store.custom_model_store = SpannerCustomModels(io)
    store.user_model_store = SpannerUserProvidedModels(io)
    store.broadcast_store = SpannerBroadcastDestinations(io)
    store.video_job_store = SpannerVideoJobs(io)
    if hasattr(type(store), "design_purchases"):  # The differential harness also instantiates frozen main.
        from trusted_router.storage_design_jobs import spanner_design_jobs

        store.design_jobs = spanner_design_jobs(io)
    store.settle_outbox = SpannerSettleOutbox(store._database, store._param_types)
    store.auth_session_store = SpannerAuthSessions(io)
    store.oauth_app_store = SpannerOAuthApps(io)
    store.oauth_code_store = SpannerOAuthCodes(io)
    store.rate_limit_store = SpannerRateLimits(io)
    store.wallet_challenges = SpannerWalletChallenges(io)
    store.verification_tokens = SpannerVerificationTokens(io)
    store.email_blocks = SpannerEmailBlocks(io)
    return store, db
