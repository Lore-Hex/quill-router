"""Spanner IO adapter for SpannerStore feature classes.

The composed feature stores (SpannerWalletChallenges,
SpannerVerificationTokens, SpannerEmailBlocks) need a small set of Spanner
primitives — read/write/batch + transaction runner. Pulling them into a
typed adapter lets each feature class declare exactly what it depends on
without importing SpannerStore (which would be a cycle).

The adapter is a plain dataclass holding callables; SpannerStore
wires it up once in __init__ from its own bound methods. There's no logic
here, just plumbing.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, ParamSpec, TypeVar, cast

from google.api_core.exceptions import DeadlineExceeded, GoogleAPIError, InternalServerError

T = TypeVar("T")
P = ParamSpec("P")
SPANNER_RPC_METHODS = (
    "begin_transaction", "commit", "execute_sql", "execute_batch_dml",
    "execute_streaming_sql", "read", "streaming_read", "rollback",
)


def spanner_failure_fields(exc: Exception) -> dict[str, str | int]:
    """Fixed RPC names and bounded timings only; never exception text or SQL."""
    method = getattr(exc, "tr_spanner_rpc_method", None)
    elapsed = getattr(exc, "tr_spanner_rpc_elapsed_ms", None)
    if type(method) is not str or method not in SPANNER_RPC_METHODS:
        return {}
    result: dict[str, str | int] = {"spanner_rpc_method": method}
    if type(elapsed) is int and 0 <= elapsed <= 2_147_483_647:
        result["spanner_rpc_elapsed_ms"] = elapsed
    return result


class SpannerTransportReset(InternalServerError):
    """Content-free Commit/Begin/Rollback reset bypassing SDK exact-class retry."""


# Total wall-clock budget for a retried transaction. Must sit safely BELOW the
# upstream HTTP client timeout (30s) so a contended hot-path txn fails RETRYABLY
# inside the caller's budget instead of hanging past it and surfacing as an
# upstream 502. Previously up to 8 outer attempts each carried the Spanner
# client's own ~30s internal retry deadline, with no timeout_secs ever passed
# inward — so sustained hot-row contention could stall a call for minutes. 20s
# leaves room for serialization + transit + an actionable error. Maintenance
# txns (grants/reconcile) normally finish in well under a second, so this cap
# does not affect them in practice; it only truncates the contended tail.
TXN_BUDGET_SECONDS = 20.0
_MIN_INNER_TIMEOUT_SECONDS = 0.5
# The least time that all tries of one transaction's Rollback have together. The
# failing statement usually spent the shared ContextVar budget, and
# ``configure_spanner_rpc_deadlines`` sends no other RPC once that is gone. A
# Rollback refused with them would leave the server-side locks held for
# Spanner's idle reap (~16s) instead of releasing them now.
_ROLLBACK_FLOOR_SECONDS = 2.0
_SPANNER_RPC_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "trusted_router_spanner_rpc_deadline",
    default=None,
)


@dataclass
class _Run:
    """What one ``run_in_transaction`` has sent, over all of its transactions."""

    # Those of which a Commit may have gone out.
    commits: set[bytes] = field(default_factory=set)
    # When (monotonic) each try of each one's Rollback began.
    rollbacks: dict[bytes, list[float]] = field(default_factory=dict)


_RUN: contextvars.ContextVar[_Run | None] = contextvars.ContextVar(
    "trusted_router_spanner_run", default=None,
)
_SPANNER_RPC_MAX_SECONDS: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "trusted_router_spanner_rpc_max_seconds", default=None,
)


@dataclass
class SpannerRpcCounter:
    """Request-local wrapper invocations, including transaction retry attempts.

    GAPIC-internal transport retries are below this wrapper and not counted.
    The lock also permits a caller to copy its context into concurrent workers.
    """

    count: int = 0
    lock: Any = field(default_factory=threading.Lock)

    def increment(self) -> None:
        with self.lock:
            self.count += 1

    def value(self) -> int:
        with self.lock:
            return self.count


_SPANNER_RPC_COUNTER: contextvars.ContextVar[SpannerRpcCounter | None] = contextvars.ContextVar(
    "trusted_router_spanner_rpc_counter", default=None,
)


@contextlib.contextmanager
def count_spanner_rpcs() -> Iterator[SpannerRpcCounter]:
    counter = SpannerRpcCounter()
    token = _SPANNER_RPC_COUNTER.set(counter)
    try:
        yield counter
    finally:
        _SPANNER_RPC_COUNTER.reset(token)


_STRICT_RPC_DEADLINE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "strict_spanner_deadline", default=False,
)


@contextlib.contextmanager
def spanner_rpc_deadline(deadline: float, *, max_rpc_seconds: float | None = None) -> Iterator[None]:
    """Absolute completion/handoff deadline, including rollback and retries.

    Async statements reserve cleanup time; cleanup has a bounded 50 ms floor
    even if a late RPC/scheduler wakeup crosses the deadline. It cannot borrow
    the legacy two-second floor. A failed rollback never permits transaction reuse.
    An optional per-RPC cap is independent of the shared transaction deadline.
    """
    if max_rpc_seconds is not None and not 0 < max_rpc_seconds < float("inf"):
        raise ValueError("Spanner per-RPC budget must be finite and positive")
    existing_max = _SPANNER_RPC_MAX_SECONDS.get()
    rpc_max = existing_max if max_rpc_seconds is None else (
        min(existing_max, max_rpc_seconds) if existing_max is not None else max_rpc_seconds)
    maximum = _SPANNER_RPC_MAX_SECONDS.set(rpc_max)
    existing = _SPANNER_RPC_DEADLINE.get()
    token = _SPANNER_RPC_DEADLINE.set(min(deadline, existing) if existing else deadline)
    strict = _STRICT_RPC_DEADLINE.set(True)
    try:
        remaining_rpc_budget(2.0)
        yield
    finally:
        _STRICT_RPC_DEADLINE.reset(strict)
        _SPANNER_RPC_DEADLINE.reset(token)
        _SPANNER_RPC_MAX_SECONDS.reset(maximum)


@contextlib.contextmanager
def spanner_rpc_until(deadline: float | None) -> Iterator[None]:
    """Let no Spanner call made inside run past ``deadline`` (monotonic).

    For a caller who said how long it waits. A budget begun inside is cut to
    it; None, or a deadline later than one already set, changes nothing. Two
    calls that make no hold keep their own time: a rollback, which lets go of
    a transaction's locks (``_ROLLBACK_FLOOR_SECONDS``), and the client's
    creation of a session, or its look at one long idle (neither is among
    ``SPANNER_RPC_METHODS``).
    """
    existing = _SPANNER_RPC_DEADLINE.get()
    if deadline is not None and existing is not None:
        deadline = min(deadline, existing)
    token = _SPANNER_RPC_DEADLINE.set(existing if deadline is None else deadline)
    try:
        yield
    finally:
        _SPANNER_RPC_DEADLINE.reset(token)


def spanner_rpc_budget(max_seconds: float) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Share one Spanner deadline across every transaction in a hot-path call."""
    if max_seconds <= 0:
        raise ValueError("Spanner RPC budget must be positive")

    def decorate(func: Callable[P, T]) -> Callable[P, T]:
        @functools.wraps(func)
        def budgeted(*args: P.args, **kwargs: P.kwargs) -> T:
            deadline = time.monotonic() + max_seconds
            existing_deadline = _SPANNER_RPC_DEADLINE.get()
            if existing_deadline is not None:
                deadline = min(deadline, existing_deadline)
            token = _SPANNER_RPC_DEADLINE.set(deadline)
            try:
                return func(*args, **kwargs)
            finally:
                _SPANNER_RPC_DEADLINE.reset(token)

        return budgeted

    return decorate


def remaining_rpc_budget(max_seconds: float) -> float:
    """Cap an operation to the caller's deadline."""
    deadline = _SPANNER_RPC_DEADLINE.get()
    remaining = max_seconds if deadline is None else min(max_seconds, deadline - time.monotonic())
    if remaining <= 0:
        raise DeadlineExceeded("TrustedRouter shared RPC deadline exceeded")
    return remaining


def shared_rpc_budget_remaining() -> float | None:
    """Seconds left of the caller's shared Spanner deadline; None without one.

    Never raises: a spent budget reads as zero, and the next RPC reports it.
    """
    deadline = _SPANNER_RPC_DEADLINE.get()
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _call_not_sent() -> DeadlineExceeded:
    """The failure of a call whose time was over before it went out: Spanner
    never saw it. A mark and no class of its own, since logs name the class."""
    error = DeadlineExceeded("TrustedRouter Spanner transaction deadline exceeded")
    cast(Any, error).tr_call_not_sent = True
    return error


class TimeLeft(float):
    """The seconds until ``end`` (monotonic), for a call on its way out.

    A timeout counts from when gRPC takes it, so a pause before that would
    lengthen it. gRPC makes its deadline of ``its clock + timeout`` just before
    it sends, on whatever channel, and this answers that sum with the time that
    is left then, or refuses when there is none.
    """

    end: float

    def __new__(cls, end: float) -> TimeLeft:
        left = end - time.monotonic()
        if left <= 0:
            raise _call_not_sent()
        made = super().__new__(cls, left)
        made.end = end
        return made

    def __radd__(self, clock: float) -> float:
        return clock + float(TimeLeft(self.end))


def _noted(rpc: Callable[..., T], went_out: Callable[[], object] | None) -> Callable[..., T]:
    """``rpc``, with ``went_out`` told of every call but one that was not sent."""
    if went_out is None:
        return rpc

    @functools.wraps(rpc)
    def noted(*args: Any, **kwargs: Any) -> T:
        sent = True
        try:
            return rpc(*args, **kwargs)
        except DeadlineExceeded as error:
            sent = not getattr(error, "tr_call_not_sent", False)
            raise
        finally:
            if sent:
                went_out()

    return noted


class _Until:
    """The time of a call that the client may try again: each attempt has what
    is left until ``end`` (monotonic), and none begins after it.

    The client's own (``TimeToDeadlineTimeout``, which it makes of a plain
    number) gives an attempt the whole time again once less than a second is
    left, so a Commit tried again could land long after its caller had gone.
    """

    def __init__(self, end: float, went_out: Callable[[], object] | None = None) -> None:
        self.end, self.went_out = end, went_out

    def __call__(self, rpc: Callable[..., Any]) -> Callable[..., Any]:
        send = _noted(rpc, self.went_out)

        @functools.wraps(rpc)
        def attempt(*args: Any, **kwargs: Any) -> Any:
            return send(*args, **{**kwargs, "timeout": TimeLeft(self.end)})

        return attempt


def commit_never_sent(error: BaseException) -> bool:
    """Whether the failure is of a Commit that never left the process, its time
    being over: nothing of its transaction has applied, or will."""
    return getattr(error, "tr_commit_never_sent", False)


def configure_spanner_rpc_deadlines(
    database: Any,
    *,
    max_seconds: float = TXN_BUDGET_SECONDS,
) -> None:
    """Apply a real wall-clock deadline to every Spanner transaction RPC.

    ``Database.run_in_transaction(timeout_secs=...)`` only limits the client's
    ABORTED retry loop. It does not propagate that budget to ``Commit`` or the
    statement RPCs. In google-cloud-spanner 3.65, Commit's generated default is
    one hour, so a wedged channel can outlive Cloud Run's five-minute request
    timeout even when ``timeout_secs`` is 20 seconds.

    The database wrapper establishes one deadline for the whole transaction.
    The API wrappers cap each RPC and its generated retry policy to the
    remaining budget. A ContextVar isolates concurrent request threads and also
    stops Transaction.commit's private RST_STREAM retry loop from receiving a
    fresh budget on every attempt. Under a per-RPC cap a transport reset is an
    error at once, instead of the SDK's two-second backoff.

    A Commit whose time is over before it goes out is not sent, and its failure
    says so (``commit_never_sent``). A Rollback has ``_ROLLBACK_FLOOR_SECONDS``
    whatever is left: the client's own, after a callback that refused, would
    else not go out and hide the refusal. It has them once, for all the tries
    that the client makes of it after a transport reset: one more that would
    begin after them is not waited for.
    """
    if max_seconds <= 0:
        raise ValueError("Spanner RPC deadline must be positive")
    if getattr(database, "_trusted_router_rpc_deadlines", False):
        return

    from google.api_core import gapic_v1

    api = database.spanner_api
    transport = getattr(api, "_transport", None)
    wrapped_methods = getattr(transport, "_wrapped_methods", {})

    def tell_if_never_sent(error: Any, went_out: Any, run: _Run | None, ends: Any) -> None:
        """Mark the failure of a transaction's Commit, if none of them went out."""
        if went_out is not None and run is not None and ends not in run.commits:
            error.tr_commit_never_sent = True

    for method_name in SPANNER_RPC_METHODS:
        original = getattr(api, method_name, None)
        if not callable(original):
            continue
        original_method = cast(Callable[..., Any], original)
        transport_method = getattr(transport, method_name, None)
        wrapped_method = wrapped_methods.get(transport_method)
        default_retry = getattr(wrapped_method, "_retry", None)

        @functools.wraps(original_method)
        def bounded_rpc(
            *args: Any,
            _original: Callable[..., Any] = original_method,
            _default_retry: Any = default_retry,
            _wrapped: bool = wrapped_method is not None,
            _method_name: str = method_name,
            **kwargs: Any,
        ) -> Any:
            run = _RUN.get()
            # Which transaction a Commit or a Rollback ends; none for a Commit
            # of mutations alone.
            ends = getattr(kwargs.get("request", args[0] if args else None), "transaction_id", None) or kwargs.get(
                "transaction_id")
            # One reading for the time left and for when it is over: a pause
            # between two would lengthen it.
            began = time.monotonic()
            deadline = _SPANNER_RPC_DEADLINE.get()
            remaining = max_seconds if deadline is None else min(deadline - began, max_seconds)
            own_cleanup = _method_name == "rollback" and not _STRICT_RPC_DEADLINE.get()
            tries: list[float] = []
            if own_cleanup:
                if run is not None and ends:
                    tries = run.rollbacks.setdefault(ends, tries)
                tries.append(began)
                remaining = max(remaining, tries[0] + _ROLLBACK_FLOOR_SECONDS - began)
            went_out = None
            if _method_name == "commit" and run is not None and ends:
                went_out = functools.partial(run.commits.add, ends)
            if remaining <= 0:
                late = _call_not_sent()
                tell_if_never_sent(late, went_out, run, ends)
                raise late
            # Of all its tries. A cap is of each, and ends none of the others.
            over = began + remaining
            rpc_max = _SPANNER_RPC_MAX_SECONDS.get()
            if rpc_max is not None:
                remaining = min(remaining, rpc_max)
            requested_timeout = kwargs.get("timeout", gapic_v1.method.DEFAULT)
            if (
                requested_timeout is gapic_v1.method.DEFAULT
                or requested_timeout is None
            ):
                kwargs["timeout"] = remaining
            else:
                kwargs["timeout"] = min(float(requested_timeout), remaining)

            requested_retry = kwargs.get("retry", gapic_v1.method.DEFAULT)
            retry = (
                _default_retry
                if requested_retry is gapic_v1.method.DEFAULT
                else requested_retry
            )
            send = _original
            tried_again = retry is not None and hasattr(retry, "with_timeout")
            if tried_again:
                kwargs["retry"] = retry.with_timeout(remaining)
            # The generated client asks a timeout that is a function at every
            # attempt, also of a stream, which it never tries again.
            if tried_again or _wrapped:
                kwargs["timeout"] = _Until(began + kwargs["timeout"], went_out)
            else:
                send = _noted(_original, went_out)
            counter = _SPANNER_RPC_COUNTER.get()
            if counter is not None:
                counter.increment()
            started = time.monotonic()
            try:
                return send(*args, **kwargs)
            except GoogleAPIError as error:
                tell_if_never_sent(error, went_out, run, ends)
                cast(Any, error).tr_spanner_rpc_method = _method_name
                cast(Any, error).tr_spanner_rpc_elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
                # Billing sets no per-RPC cap and keeps the SDK's reset
                # retries, including its private, unbounded sleep. A caller
                # that caps each call (the starter credit gate) is optional
                # work that fails open, and never takes that two-second sleep,
                # whatever its deadline has room for. Nor does a Rollback whose
                # own time it would outlast: the client waits two seconds after
                # the first try, and twice as long after each further one.
                # Match _helpers._retry's
                # exact class and _check_rst_stream_error's two markers; never
                # carry the transport's text into diagnostics.
                transport_reset = (
                    _method_name in ("commit", "begin_transaction", "rollback")
                    and (rpc_max is not None and deadline is not None
                         or own_cleanup and time.monotonic() + 2 ** len(tries) >= over)
                    and type(error) is InternalServerError
                    and any(marker in (getattr(error, "message", None) or "") for marker in (
                        "RST_STREAM", "Received unexpected EOS on DATA frame from server",
                    ))
                )
                if not transport_reset:
                    raise
            # Leave the handler so the private transport error is not retained
            # as __context__; suppressing its display alone is insufficient.
            raise SpannerTransportReset("transport_reset") from None

        setattr(api, method_name, bounded_rpc)

    original_run_in_transaction = database.run_in_transaction

    @functools.wraps(original_run_in_transaction)
    def bounded_run_in_transaction(
        func: Callable[..., T],
        *args: Any,
        **kwargs: Any,
    ) -> T:
        requested_budget = kwargs.get("timeout_secs")
        budget = (
            max_seconds
            if requested_budget is None
            else min(float(requested_budget), max_seconds)
        )
        budget = remaining_rpc_budget(max(budget, _MIN_INNER_TIMEOUT_SECONDS))
        kwargs["timeout_secs"] = budget
        deadline = time.monotonic() + budget
        existing_deadline = _SPANNER_RPC_DEADLINE.get()
        if existing_deadline is not None:
            deadline = min(deadline, existing_deadline)
        token = _SPANNER_RPC_DEADLINE.set(deadline)
        run = _RUN.set(_Run())
        try:
            return original_run_in_transaction(func, *args, **kwargs)
        finally:
            _RUN.reset(run)
            _SPANNER_RPC_DEADLINE.reset(token)

    database.run_in_transaction = bounded_run_in_transaction
    database._trusted_router_rpc_deadlines = True


def run_in_transaction_with_retry(
    database: Any,
    func: Callable[..., T],
    *,
    attempts: int = 8,
    attempts_out: list[int] | None = None,
    total_budget_seconds: float = TXN_BUDGET_SECONDS,
    transaction_tag: str | None = None,
    also_retry: tuple[type[BaseException], ...] = (),
    read_lock_mode: Any = None,
) -> T:
    """Run a Spanner transaction, retrying on ABORTED within a wall-clock budget.

    Spanner already retries ABORTED to an internal deadline, but sustained
    hot-row contention — e.g. many concurrent /internal/gateway/authorize or
    settle calls for one high-QPS workspace all read-modify-writing its single
    tr_credit_balance row, or the per-key limit counters in storage_gcp_keys
    (reserve_key_limit / _release_limit / add_usage) — can exhaust that
    deadline and surface ``Aborted`` to the caller.

    ``total_budget_seconds`` bounds the ENTIRE retry loop (monotonic clock), and
    each ``database.run_in_transaction`` receives ``timeout_secs`` set to the
    remaining budget so the client's own internal retry can never run past it.
    Without this, up to ``attempts`` outer tries each carried a fresh ~30s inner
    deadline, producing multi-minute hangs past the upstream 30s HTTP timeout.

    Retrying is safe ONLY for idempotent transactions. Spanner already
    re-invokes ``func`` on its own internal retries, so callers already write
    `func` to tolerate re-execution AND guard their externally-visible side
    effects (e.g. settle's ``authorization.settled`` / ``reservation.settled``
    checks, credit's ``stripe_event`` idempotency row); this wrapper only adds
    more attempts of that same safe re-run. Do not pass a transaction whose
    callback performs a non-idempotent side effect. Exponential backoff with
    jitter de-synchronizes contenders so they stop lockstepping on the row.

    By default only ``Aborted`` is retried. ``also_retry`` lets one caller add
    its own typed callback conflict without teaching the Spanner client about
    that exception; every other callback exception (including ``TypeError``)
    propagates unchanged. On budget exhaustion the final retryable exception
    is raised so the caller can map it to its ordinary contention response.

    A transaction whose Commit was never sent, its time being over, is rolled
    back: the client leaves it open, and its locks would stay in the way of
    every later writer until Spanner's idle reap (~16s).

    ``attempts_out``, if given, receives the winning attempt number (1 = no
    retry) — used to attribute finalize latency to contention.

    ``transaction_tag`` is a stable, non-sensitive operation label forwarded
    to Spanner on every retry. It makes lock-stat samples attributable without
    placing workspace, key, request, or authorization identifiers in telemetry.
    Without one, the transaction function's own name is used (``auto:``), so
    every read-write transaction is attributable in SPANNER_SYS statistics.

    ``read_lock_mode`` is passed through only when given. OPTIMISTIC reads take
    no locks; Spanner checks at commit that they are unchanged and aborts (and
    this wrapper retries) otherwise.
    """
    from google.api_core.exceptions import Aborted

    lock_options = {} if read_lock_mode is None else {"read_lock_mode": read_lock_mode}
    if transaction_tag is None:
        transaction_tag = default_transaction_tag(func)
    retryable_errors = (Aborted,) + also_retry
    rolled_back_func = _rollback_on_api_error(func)
    opened: list[Any] = []

    @functools.wraps(rolled_back_func)
    def run(transaction: Any, *args: Any, **kwargs: Any) -> T:
        opened[:] = [transaction]  # each run, the client's own retries too, has a new one
        return rolled_back_func(transaction, *args, **kwargs)

    deadline = time.monotonic() + max(total_budget_seconds, _MIN_INNER_TIMEOUT_SECONDS)
    shared_deadline = _SPANNER_RPC_DEADLINE.get()
    if shared_deadline is not None:
        deadline = min(deadline, shared_deadline)
    delay = 0.05
    last_retryable: BaseException | None = None
    for attempt in range(1, attempts + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0 and last_retryable is not None:
            # Budget spent between the last abort's backoff and here.
            raise last_retryable
        # Cap the client's internal retry to what's left of our wall-clock so a
        # single attempt cannot outlive the caller's budget. A shared caller
        # deadline takes precedence over the normal per-transaction floor.
        inner_timeout = remaining_rpc_budget(max(remaining, _MIN_INNER_TIMEOUT_SECONDS))
        try:
            result = database.run_in_transaction(
                run, timeout_secs=inner_timeout, transaction_tag=transaction_tag,
                **lock_options,
            )
        except retryable_errors as exc:
            last_retryable = exc
            if attempt >= attempts:
                raise
            remaining_after = deadline - time.monotonic()
            if remaining_after <= _MIN_INNER_TIMEOUT_SECONDS:
                # No room for another attempt within budget — fail now.
                raise
            jitter = secrets.randbelow(1_000_000) / 1_000_000 * delay
            sleep_for = min(delay + jitter, remaining_after - _MIN_INNER_TIMEOUT_SECONDS)
            if sleep_for > 0:
                time.sleep(sleep_for)
            delay = min(delay * 2.0, 2.0)
            continue
        except DeadlineExceeded as exc:
            if commit_never_sent(exc) and opened:
                _rollback_discarded_transaction(opened[-1])
            raise
        if attempts_out is not None:
            attempts_out.append(attempt)
        return result
    raise AssertionError("unreachable")  # pragma: no cover


# Spanner accepts transaction tags of at most 50 printable ASCII characters.
_TRANSACTION_TAG_LIMIT = 50


def default_transaction_tag(func: Callable[..., Any]) -> str:
    """``auto:`` and the end of the transaction function's qualified name.

    A function's name identifies the code path and nothing about the data, so
    it is safe in telemetry. The end of the name (``outer_function.txn``) is
    kept when it is too long, since that is what tells call sites apart.
    """

    name = getattr(func, "__qualname__", None) or "transaction"
    name = name.replace("<locals>.", "")
    tag = "auto:" + name
    if len(tag) > _TRANSACTION_TAG_LIMIT:
        tag = "auto:" + name[-(_TRANSACTION_TAG_LIMIT - len("auto:")):]
    return "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in tag)


def _rollback_on_api_error(func: Callable[..., T]) -> Callable[..., T]:
    """Roll back the server-side transaction when the callback fails with a
    non-Aborted ``GoogleAPICallError``.

    google-cloud-spanner's ``Session.run_in_transaction`` rolls back only on
    generic Python exceptions; on ``GoogleAPICallError`` (e.g. ``AlreadyExists``
    from a UNIQUE index, ``FailedPrecondition``) it drops its client-side
    handle and re-raises, and with multiplexed read-write sessions the next
    transaction on the session does not invalidate the orphan either. Its
    ReaderShared/Exclusive locks then outlive the caller by Spanner's idle
    reap (~16s), and every later writer of those rows queues behind them.
    ``Aborted`` is deliberately excluded: the client retries it and owns that
    transaction's lifecycle. Rollback is best-effort — the transaction is
    discarded either way — so its own failure never masks the real error.
    """
    from google.api_core.exceptions import Aborted, GoogleAPICallError

    @functools.wraps(func)
    def rolled_back(transaction: Any, *args: Any, **kwargs: Any) -> T:
        try:
            return func(transaction, *args, **kwargs)
        except Aborted:
            raise
        except GoogleAPICallError:
            _rollback_discarded_transaction(transaction)
            raise
        except Exception:
            # The client rolls this one back itself, as its one attempt.
            if transaction is not None:
                transaction._tr_async_cleanup_attempted = True
            raise

    return rolled_back


def _rollback_discarded_transaction(transaction: Any) -> None:
    rollback = getattr(transaction, "rollback", None)
    if not callable(rollback):
        return
    # A lost reply leaves SDK rolled_back=False. Share the attempt marker across
    # the runner, the callback wrapper and the outer disposer; never grant a
    # second floor.
    if getattr(transaction, "_tr_async_cleanup_attempted", False) is True:
        return
    transaction._tr_async_cleanup_attempted = True
    # Independent floor for the Rollback RPC: the failing statement typically
    # exhausted the shared ContextVar budget, and the bounded RPC wrappers
    # would otherwise raise DeadlineExceeded before the request is even sent.
    # With no budget at all a Rollback would have the store's whole one.
    floor = time.monotonic() + (0.05 if _STRICT_RPC_DEADLINE.get() else _ROLLBACK_FLOOR_SECONDS)
    existing_deadline = _SPANNER_RPC_DEADLINE.get()
    token = None
    if existing_deadline is None or existing_deadline < floor:
        token = _SPANNER_RPC_DEADLINE.set(floor)
    run = _RUN.set(_RUN.get() or _Run())
    try:
        # Best effort: the transaction is discarded either way and the original
        # API error is what propagates to the caller.
        with contextlib.suppress(Exception):
            rollback()
    finally:
        _RUN.reset(run)
        if token is not None:
            _SPANNER_RPC_DEADLINE.reset(token)


@dataclass(frozen=True)
class SpannerIO:
    database: Any
    spanner_module: Any
    write_entity_batch: Callable[[Any, str, str, Any], None]
    read_entity_tx: Callable[[Any, str, str, type], Any]
    write_entity_tx: Callable[[Any, str, str, Any], None]
    write_entity: Callable[[str, str, Any], None]
    read_entity: Callable[[str, str, type], Any]
    list_entities: Callable[..., list[Any]]
    delete_entities: Callable[[str, list[str]], None]
    delete_entities_tx: Callable[[Any, str, list[str]], None]
    # Optional for feature adapters that never issue typed SQL. Production and
    # the user-model slot adapter always provide the real param-types module.
    param_types: Any = None
