"""Backend-neutral storage error taxonomy.

Application code needs two answers about a storage failure: "is retrying
worthwhile?" and "did a concurrent writer abort this?". Today it answers by
importing `google.api_core.exceptions` directly — `main.py` registers an
exception handler on Spanner's `Aborted`, and the settle-outbox drain switches
on a tuple of six Google types. Neither decision is really about Google.

This module is the one place that knows how a concrete backend spells those
conditions. Callers ask `transient_store_error_types()` /
`conflict_store_error_types()` (or the `is_*` predicates) and stay portable;
teaching the system about Postgres means adding one mapping function here, not
editing call sites.

Two deliberate properties:

* **Google is imported lazily.** Importing `trusted_router.main` currently
  hard-requires `google-api-core`. A non-GCP deployment should not need the
  Google client libraries installed at all, so the import sits behind a cached
  helper that degrades to "no Google types" when they are absent.
* **Retry vs. uncertain outcome semantics are explicit.** The transient set
  contains the six retryable backend types (`Aborted` remains the sole conflict
  type). Paths that must avoid consuming attempts or misclassifying ambiguous
  outcomes (the settle outbox apply/drain and zero-reap paths) use
  `uncertain_store_error_types()`, which extends `transient_store_error_types()`
  with SDK `Unknown` and SDK `Cancelled` while keeping application cancellation
  and deterministic store rejections separate.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any


class StoreError(Exception):
    """Base for backend-neutral storage failures."""


class StoreConflict(StoreError):
    """A concurrent writer won; the transaction was aborted.

    Spanner raises `Aborted`; Postgres raises serialization_failure (40001);
    CockroachDB raises a retry error; Aurora DSQL aborts under OCC. All mean
    the same thing — nothing committed, and replaying the whole transaction is
    the correct response.
    """


class StoreUnavailable(StoreError):
    """The backend could not service the request; retry later.

    Covers unavailability, deadline exhaustion, and admission-control or
    overload rejection. Distinct from `StoreConflict` because there is no
    useful *immediate* retry — the caller should back off or park the work.
    """


class CreditRebalanceBusy(StoreUnavailable):
    """The workspace's credit covers the hold but sits on several shards, and
    the per-process rebalance cooldown is held by its other requests.

    A designed, retryable answer of the typed authorize, not a storage
    failure: the backend is healthy and the funds exist, so a 402 would be
    wrong and the caller is asked to retry. A subclass, so every handler of
    `StoreUnavailable` answers it as before (the same 503, message and
    Retry-After). The type exists so the authorize route can write the one
    line that tells this 503 apart from a storage outage
    (billing.credit_rebalance_busy, routes/internal/gateway.py).
    """


class CreditHeadroomRaced(StoreUnavailable):
    """The workspace's credit is spread across shards, and its own concurrent
    requests took the headroom from every bounded repair of the typed
    authorize's credit recovery.

    Raised only when that recovery ran out of attempts and each one ended
    with its repair (a retry on the funded shards, a rebalance and
    re-authorize, a forced shard-count reload, or a wait for the rebalance
    cooldown), without proof that the aggregate balance is exhausted. A
    designed, retryable answer, not a storage failure: a 402 would be an
    accounting lie, so the caller is asked to retry. A recovery that stopped
    early (the forced reload failed, or a rebalance gave an outcome it does
    not handle), or ran after a debt-mark heal that failed (a stale mark,
    not the race, may have refused), raises the plain StoreUnavailable,
    unmarked.

    A subclass, so every handler of `StoreUnavailable` answers it as before
    (the same 503, message and Retry-After). Not a `CreditRebalanceBusy`,
    whose mark is the held cooldown's alone. The type exists so the
    authorize route can write the one line that tells this 503 apart from a
    storage outage (billing.credit_headroom_raced, routes/internal/gateway.py).
    """


class LeasedOutcomeUnknown(StoreError):
    """A leased authorization's insert failed after its client could have
    sent a commit, and no read-back established an unsettled authorization
    belonging to this attempt; or a checked replay found an inconsistent or
    unreadable reservation binding (`reason` says which).

    When `commit_could_be_sent` is True (the default), a commit of this attempt
    may have landed or may still land, so the caller keeps the hold the lease
    granted; otherwise the lease's owner releases it uncharged once its end of
    life and grace have passed. When `commit_could_be_sent` is False, a checked
    replay failed before any commit of this attempt could have been sent (or
    during an ordinary atomic replay or read-only lookup), so the caller
    releases only this attempt's fresh lease hold and leaves any existing
    authorization's hold untouched.
    """

    def __init__(
        self,
        authorization_id: str,
        *,
        reason: str = "insert_outcome_unknown",
        commit_could_be_sent: bool = True,
    ) -> None:
        if reason == "replay_reservation_mismatch":
            detail = f"authorization replay reservation mismatch for {authorization_id}"
        elif reason == "insert_outcome_unknown":
            detail = f"leased insert outcome unknown for {authorization_id}"
        else:
            detail = f"authorization outcome unavailable ({reason}) for {authorization_id}"
        super().__init__(detail)
        self.authorization_id = authorization_id
        self.reason = reason
        self.commit_could_be_sent = commit_could_be_sent


class DeferredSettlementCapReached(StoreError):
    """This plane already holds the maximum unsettled spend for a workspace.

    A refusal, not a failure: the request is admissible again as soon as
    settlements are delivered to the home plane (or the reaper reclaims an
    abandoned authorization). Distinct from insufficient credits, which is a
    statement about the customer's money; this one is a statement about how
    much debt THIS plane is willing to carry on their behalf while the home
    plane is unreachable.

    A StoreError rather than a bare ValueError because the routes must be able
    to tell it apart from "the local balance refused" without matching on
    message text — the two lead to opposite responses.
    """


class ZeroReapIntentConflict(StoreError):
    """A zero-reap settle transaction found a conflicting or abandoned outbox intent."""


class ZeroReapAsyncIntentPresent(StoreError):
    """An older-wire zero-reap settle found an accepted async-v1 intent that owns the generation."""

    def __init__(self, intent: Any) -> None:
        super().__init__("accepted async-v1 settlement intent owns this generation")
        self.intent = intent


class ZeroReapIntentSuperseded(StoreError):
    """A drain zero-reap settle found newer frozen inputs in the claimed intent row."""

    def __init__(self, intent: Any) -> None:
        super().__init__("claimed settlement intent inputs were refreshed before claim")
        self.intent = intent


class ZeroReapIntentLeaseLost(StoreError):
    """A drain zero-reap settle no longer holds an active pending lease on its intent."""


class LeasedAuthorizationSettled(StoreError):
    """A leased finalize missed its settled=false authorization guard: another
    terminal of the same hold committed after the caller read the row open.
    `authorization` is the row as that terminal left it."""

    def __init__(self, authorization: Any, message: str = "leased authorization already settled") -> None:
        super().__init__(message)
        self.authorization = authorization


class ZeroReapAuthorizationSettled(LeasedAuthorizationSettled):
    """A leased finalize missed its settled=false authorization guard against a marked zero-reap row."""

    def __init__(self, authorization: Any) -> None:
        super().__init__(authorization, "leased authorization already settled with zero-reap mark")


@lru_cache(maxsize=1)
def _google_error_types() -> tuple[tuple[type[Exception], ...], tuple[type[Exception], ...]]:
    """`(transient, conflict)` types contributed by the GCP backend.

    Empty when the Google libraries are not installed, which is the expected
    state on a non-GCP deployment.
    """
    try:
        from google.api_core.exceptions import (
            Aborted,
            DeadlineExceeded,
            InternalServerError,
            ResourceExhausted,
            RetryError,
            ServiceUnavailable,
        )
    except ImportError:  # pragma: no cover - only hit without GCP deps
        return ((), ())

    # The same six the settle-outbox drain treats as retryable.
    # ResourceExhausted covers Spanner session-pool / admission-control
    # overload. RetryError subclasses GoogleAPIError rather than
    # GoogleAPICallError, so it must be listed explicitly.
    transient: tuple[type[Exception], ...] = (
        Aborted,
        DeadlineExceeded,
        InternalServerError,
        ResourceExhausted,
        RetryError,
        ServiceUnavailable,
    )
    # Aborted is both transient AND a conflict: it is the one member of the set
    # meaning "a concurrent writer won" rather than "the backend is unwell",
    # and callers that retry immediately key off exactly that distinction.
    conflict: tuple[type[Exception], ...] = (Aborted,)
    return (transient, conflict)


@lru_cache(maxsize=1)
def _postgres_error_types() -> tuple[tuple[type[Exception], ...], tuple[type[Exception], ...]]:
    """``(transient, conflict)`` types contributed by psycopg.

    Psycopg is optional for non-Postgres deployments, so this follows the
    Google adapter's lazy-import boundary.
    """
    try:
        import psycopg
    except ImportError:  # pragma: no cover - only hit without Postgres deps
        return ((), ())

    transient: tuple[type[Exception], ...] = (
        psycopg.InterfaceError,
        psycopg.OperationalError,
    )
    conflict: tuple[type[Exception], ...] = (psycopg.errors.SerializationFailure,)
    return (transient, conflict)


@lru_cache(maxsize=1)
def transient_store_error_types() -> tuple[type[Exception], ...]:
    """Retryable backend error types (transport unavailability, overload, or conflict).

    Returned as a tuple so callers can use it directly in an `except` clause.
    A transient error does not guarantee a write failed to commit; paths that
    must treat ambiguous read/write outcomes as uncertain without spending
    attempts (the settle-outbox apply/drain and zero-reap paths) use
    `uncertain_store_error_types()` instead.
    """
    google_transient, _ = _google_error_types()
    postgres_transient, _ = _postgres_error_types()
    return (
        StoreConflict,
        StoreUnavailable,
        *google_transient,
        *postgres_transient,
    )


@lru_cache(maxsize=1)
def _uncertain_store_sdk_types() -> tuple[type[Exception], ...]:
    """SDK exception classes whose storage read or write outcome is uncertain.

    Covers RPC-level Unknown and SDK Cancelled only; Python application
    cancellation (asyncio.CancelledError, concurrent.futures.CancelledError)
    is deliberately excluded.
    """
    try:
        from google.api_core.exceptions import Cancelled, Unknown
    except ImportError:  # pragma: no cover - only hit without SDK deps
        return ()
    return (Unknown, Cancelled)


@lru_cache(maxsize=1)
def uncertain_store_error_types() -> tuple[type[Exception], ...]:
    """Single tuple of uncertain store errors for zero-reap and drain paths.

    Includes transient_store_error_types() plus SDK Unknown and SDK Cancelled.
    Preserves intentional conflicts, deterministic store rejections, and
    genuine application cancellation semantics.
    """
    return (*transient_store_error_types(), *_uncertain_store_sdk_types())


def is_uncertain_store_error(exc: BaseException) -> bool:
    """True when a typed-store read or write failed with an uncertain outcome."""
    return isinstance(exc, uncertain_store_error_types())


@lru_cache(maxsize=1)
def conflict_store_error_types() -> tuple[type[Exception], ...]:
    """Types meaning "a concurrent writer aborted this; replaying may work"."""
    _, google_conflict = _google_error_types()
    _, postgres_conflict = _postgres_error_types()
    return (StoreConflict, *google_conflict, *postgres_conflict)


def is_transient_store_error(exc: BaseException) -> bool:
    """True when retrying the operation later could succeed.

    Anything unrecognised is a bug rather than an infrastructure blip and
    should propagate to the caller's generic handler instead of being retried
    forever.
    """
    return isinstance(exc, transient_store_error_types())


def is_conflict_error(exc: BaseException) -> bool:
    """True when the transaction lost a write conflict and may be replayed."""
    return isinstance(exc, conflict_store_error_types())


@lru_cache(maxsize=1)
def deterministic_store_error_types() -> tuple[type[Exception], ...]:
    """Types meaning "this statement will fail the same way every time".

    The FOURTH question: a drain replaying a transaction that the store rejects
    deterministically (a duplicate key, a failed precondition, a malformed
    statement) burns its budget re-taking and re-orphaning the same locks and
    walks the row toward dead. The right response is to park the row for an
    operator, not to back off and try again. Transient faults and conflicts are
    deliberately excluded: those are retried by `is_transient_store_error` /
    `is_conflict_error`.
    """
    types: list[type[Exception]] = []
    try:
        from google.api_core.exceptions import AlreadyExists, FailedPrecondition, InvalidArgument
    except ImportError:  # pragma: no cover - only hit without GCP deps
        pass
    else:
        types.extend((AlreadyExists, FailedPrecondition, InvalidArgument))
    try:
        import psycopg
    except ImportError:  # pragma: no cover - only hit without Postgres deps
        pass
    else:
        types.extend((psycopg.errors.IntegrityError, psycopg.errors.SyntaxError))
    return tuple(types)


def is_deterministic_store_error(exc: BaseException) -> bool:
    """True when replaying the same statement can only fail identically."""
    return isinstance(exc, deterministic_store_error_types())


@lru_cache(maxsize=1)
def duplicate_key_store_error_types() -> tuple[type[Exception], ...]:
    """Types meaning "that primary key is already taken".

    The THIRD question application code asks about a storage failure, and the
    one insert-once idempotency is built on: a losing INSERT must be told apart
    from a conflict (replay the transaction) and from a transient fault (retry
    later), because the correct response is neither — it is to go and read what
    the winner wrote.

    Deliberately NOT folded into `conflict_store_error_types`: a conflict means
    nothing committed and re-running is right, whereas a duplicate key means
    somebody else's write DID commit and re-running would fail identically
    forever. Retrying a duplicate key is an infinite loop; replaying a conflict
    is the fix.
    """
    types: list[type[Exception]] = []
    try:
        from google.api_core.exceptions import AlreadyExists
    except ImportError:  # pragma: no cover - only hit without GCP deps
        pass
    else:
        types.append(AlreadyExists)
    try:
        import psycopg
    except ImportError:  # pragma: no cover - only hit without Postgres deps
        pass
    else:
        types.append(psycopg.errors.UniqueViolation)
    return tuple(types)


def is_duplicate_key_error(exc: BaseException) -> bool:
    """True when an insert lost an insert-once race on an existing key."""
    if isinstance(exc, duplicate_key_store_error_types()):
        return True
    # Name-based fallback for the in-process Spanner fake when the Google
    # libraries are absent: `FakeAlreadyExists` subclasses the real type when it
    # can import it and plain `Exception` when it cannot, and in the latter case
    # there is no type left to match on.
    return type(exc).__name__ in ("AlreadyExists", "FakeAlreadyExists")


@lru_cache(maxsize=1)
def precondition_store_error_types() -> tuple[type[Exception], ...]:
    """Types meaning a conditional write failed its precondition (e.g. lost race)."""
    types: list[type[Exception]] = []
    try:
        from google.api_core.exceptions import FailedPrecondition
    except ImportError:  # pragma: no cover - only hit without GCP deps
        pass
    else:
        types.append(FailedPrecondition)
    return tuple(types)


def is_precondition_error(exc: BaseException) -> bool:
    """True when a conditional store write failed its row-count or state guard."""
    if isinstance(exc, precondition_store_error_types()):
        return True
    return type(exc).__name__ in ("FailedPrecondition", "FakeFailedPrecondition")
