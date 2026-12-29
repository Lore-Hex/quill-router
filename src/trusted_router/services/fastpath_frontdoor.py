"""The fast path's front door, as the control plane calls it for the pilot.

`docs/design/fast-admission-pilot.md`: for a workspace in the pilot set, from
a control plane in a pilot region, an authorize is admitted by the fast path
(`fastpath/internal/frontdoor`, `POST /v1/authorize`) under a lease instead
of a credit reservation, and the authorization's terminal is forwarded there
(`/v1/settle`, `/v1/refund`). Everything else about the request stays on
today's path: the key, the model, the estimate, the authorization row and the
generation's record are Python's.

The front door answers every handled request 200 with the outcome in
`Status`. Three answers mean "take today's path" and are not errors:
`off` (the workspace is not on the fast path's own switch), `busy` (no lease
took it; the design says never 402 for this, and today's path reserves as it
always did) and `invalid` (a request no retry makes good). An unreachable
front door, a timeout or a body that does not parse count the same, and a
breaker keeps a failing front door from being tried on every request.

The front doors are the fleet's serving members (`tr_fastpath_member`), read
from Spanner and cached: a node replaced by a deploy changes address, and the
membership row is the only registry the fleet has.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from trusted_router.storage_gcp_io import shared_rpc_budget_remaining

if TYPE_CHECKING:
    from trusted_router.storage_models import ApiKey
    from trusted_router.types import SettleOrigin


logger = logging.getLogger("trusted_router.fastpath")

# The fleet's serving front doors, each a host:port the control plane
# reaches inside the VPC.
FAST_PATH_FRONT_DOORS = (
    "/* fastpath_front_doors */ SELECT address FROM tr_fastpath_member "
    "WHERE state = 'serving' AND 'frontdoor' IN UNNEST(roles) ORDER BY address"
)
FRONT_DOORS_TTL_SECONDS = 30.0
# Consecutive failures before a front door is skipped, and for how long.
BREAKER_THRESHOLD = 5
BREAKER_COOLDOWN_SECONDS = 30.0
CONNECT_TIMEOUT_SECONDS = 0.25
# How many front doors one call may try within its budget: a cell has
# two, and a stale membership row must not spend the budget on a third. One
# whose breaker is open is passed over and is no try.
DOORS_PER_CALL = 2
# Calls in flight at once; past it a call is today's path at once.
WORKERS = 64
# Heartbeats in flight at once, a pool of their own: a heartbeat has no
# other path to fall back to (one that is not answered stops its stream), so
# a burst of authorizes must not take its permits
# (docs/design/fast-admission-streams.md section 4.7).
HEARTBEAT_WORKERS = 256
# A heartbeat the front door answered `retry` is sent once more, the same
# bytes, within the same budget: the owner answers a resend of a heartbeat it
# took as a replay of it, by the record it already handed over, and takes one
# it refused as the first (owner Lease.Heartbeat), so the resend never adds a
# record. An acknowledgement that came after the front door's owner wait then
# lands on the resend instead of stopping the stream with a 503
# (docs/design/fast-admission-streams.md section 8.3). A `retry` answered
# sooner than HEARTBEAT_RESEND_AFTER_SECONDS after the first send (a lease
# whose publishes are failing refuses a new heartbeat at once, and resumes
# them after a backoff) is resent only then; none is sent with less than
# HEARTBEAT_RESEND_FLOOR_SECONDS of the budget left.
HEARTBEAT_RESEND_AFTER_SECONDS = 0.25
HEARTBEAT_RESEND_FLOOR_SECONDS = 0.1

ADMITTED = "admitted"
BUSY = "busy"
OFF = "off"
INVALID = "invalid"
WON = "won"
RECORDED = "recorded"
SETTLED = "settled"
FAILED = "failed"
ENDPOINT_MISMATCH = "endpoint_mismatch"
# A heartbeat's answers (fastpath/internal/frontdoor/answers.go): accepted
# with the deadline it grants, or why not. Retry stops the stream.
ACCEPTED = "accepted"
RETRY = "retry"
STALE = "stale"
REJECTED = "rejected"
DEADLINE_PASSED = "deadline_passed"
DECIDED = "decided"
# The rules of its own that an owner refuses a stream's heartbeat by, each a
# reason of the enclave's closed set too.
HOLD_RULES = frozenset({"stale_seq", "endpoint_mismatch", "usage_regression"})
# A disposition's answers besides settled (the stored outcome): pending, none
# found yet; and unserved, the client's own for a front door from before the
# path (a 404).
PENDING = "pending"
UNSERVED = "unserved"

# A lease ID is 16 random bytes encoded with unpadded base64url: 22 ASCII
# characters (fastpath/internal/store/ids.go, isID).
LEASE_ID_LENGTH = 22
_LEASE_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{22}\Z")


def is_valid_lease_id(value: Any) -> bool:
    """True when value is a string of the lease id's exact form and length."""
    return type(value) is str and bool(_LEASE_ID_RE.match(value))


@dataclass(frozen=True)
class Admitted:
    """An admitted authorize: the sealed envelope its terminal must carry,
    the hold's end of life, and the lease id when the front door sent one."""

    envelope: str
    end_of_life: datetime
    lease_id: str | None = None


@dataclass(frozen=True)
class ReapSnapshot:
    """The heartbeat a reap charged at: its token counts, its endpoint and the
    charge."""

    counts: dict[str, int]
    endpoint: str
    charge: int


@dataclass(frozen=True)
class Terminal:
    """A terminal's answer: `won` with the charge the owner decided,
    `recorded` (durable, the lease's order decides), or `settled` (the
    authorization's disposition answers, whose outcome can still be pending).
    A reap's may say which of the hold's heartbeats it charged at, 0 for none,
    and have that one's snapshot."""

    status: str
    kind: str
    charge: int
    outcome: str
    cost: int
    cost_known: bool
    snapshot_seq: int | None = None
    snapshot: ReapSnapshot | None = None
    digest: bytes | None = None


@dataclass(frozen=True)
class HeldHold:
    """What the owner held of a stream as it judged a heartbeat: the sequence
    held `before` it (0 for none), the `rule` that refused it, if one did, and
    the counts and endpoint that the hold keeps once it is accepted."""

    before: int
    rule: str | None = None
    counts: dict[str, int] | None = None
    endpoint: str | None = None


@dataclass(frozen=True)
class HeartbeatAnswer:
    """A heartbeat's answer: its status, and for `accepted` the deadline the
    owner granted (None for any other status, and for a check); `resent` when
    it is the answer to the resend of a first send answered `retry`; `hold`
    when it was asked for, and the owner said it in a form that can be read."""

    status: str
    deadline: datetime | None
    resent: bool = False
    hold: HeldHold | None = None


@dataclass(frozen=True)
class Disposition:
    """A disposition read by envelope: `settled` with the stored outcome
    (settled, refunded, reaped_snapshot or released) and its cost when
    known, or pending, failed or invalid. A reap's snapshot is as Terminal's."""

    status: str
    outcome: str
    cost: int
    cost_known: bool
    snapshot_seq: int | None = None
    snapshot: ReapSnapshot | None = None
    digest: bytes | None = None


class FrontDoorUnavailable(RuntimeError):
    """No front door answered a terminal. The caller keeps the terminal for
    a retry; a terminal is never dropped."""


class MalformedLeaseId(RuntimeError):
    """The front door answered `admitted` with a present but malformed `Lease`.

    Carries the admission's envelope and end of life so the caller can release
    the hold and answer 503 instead of writing an unguarded row with NULL
    lease_id.
    """

    def __init__(self, *, envelope: str, end_of_life: datetime) -> None:
        super().__init__("fastpath authorize admitted with a malformed lease id")
        self.admitted = Admitted(envelope=envelope, end_of_life=end_of_life)


@dataclass
class _Breaker:
    failures: int = 0
    opened_at: float = 0.0

    def is_open(self, now: float) -> bool:
        if self.failures < BREAKER_THRESHOLD:
            return False
        if now - self.opened_at >= BREAKER_COOLDOWN_SECONDS:
            self.failures = 0
            return False
        return True

    def record_failure(self, now: float) -> None:
        self.failures += 1
        if self.failures >= BREAKER_THRESHOLD:
            self.opened_at = now

    def record_success(self) -> None:
        self.failures = 0


class SpannerFrontDoors:
    """The serving members' addresses, read from Spanner at most every
    FRONT_DOORS_TTL_SECONDS. An empty read keeps the last addresses: a
    membership read that fails must not turn the pilot off for a request,
    and must not turn it on either."""

    def __init__(self, database: Any, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._database = database
        self._clock = clock
        self._lock = threading.Lock()
        self._addresses: tuple[str, ...] = ()
        self._read_at = float("-inf")

    def __call__(self, timeout_seconds: float | None = None) -> tuple[str, ...]:
        """The addresses, read within `timeout_seconds` when the cache is
        stale: the read is part of the caller's budget."""
        with self._lock:
            now = self._clock()
            if now - self._read_at < FRONT_DOORS_TTL_SECONDS:
                return self._addresses
            try:
                with self._database.snapshot() as snap:
                    rows = (
                        snap.execute_sql(FAST_PATH_FRONT_DOORS, timeout=timeout_seconds)
                        if timeout_seconds is not None
                        else snap.execute_sql(FAST_PATH_FRONT_DOORS)
                    )
                    found = tuple(str(row[0]) for row in rows)
            except Exception:  # noqa: BLE001 - a membership read is advisory; the request goes on
                self._read_at = now
                logger.warning("fastpath front doors: membership read failed; keeping %d", len(self._addresses))
                return self._addresses
            self._addresses = found
            self._read_at = now
            return found


# The switch's enabled rows, as each node's switch copy reads them
# (store.EnabledWorkspaces), for all mode's per-process copy.
FAST_PATH_ENABLED_WORKSPACES = (
    "/* fastpath_enabled_workspaces */ SELECT workspace_id FROM tr_fastpath_workspace WHERE enabled"
)
ENABLED_COPY_INTERVAL_SECONDS = 5.0
ENABLED_COPY_MAX_AGE_SECONDS = 15.0
ENABLED_COPY_READ_TIMEOUT_SECONDS = 2.0


class EnabledWorkspaceCopy:
    """All mode's copy of the switch (docs/design/fast-admission-widening.md
    section 11, PR 5): the enabled rows of tr_fastpath_workspace, read whole
    every ENABLED_COPY_INTERVAL_SECONDS by a daemon thread, so a request only
    looks a workspace up. Its age runs from the start of the read that
    produced it; past ENABLED_COPY_MAX_AGE_SECONDS it enables nobody, and the
    request takes today's path without a front door call. A read that fails
    keeps the last rows, ageing, and is logged.

    Built and started only in all mode, in a process whose serving region may
    admit (gateway._fastpath_switch_copy): anywhere else nothing reads the
    table."""

    def __init__(
        self, read: Callable[[], frozenset[str]], *, clock: Callable[[], float] = time.monotonic,
        interval_seconds: float = ENABLED_COPY_INTERVAL_SECONDS,
        max_age_seconds: float = ENABLED_COPY_MAX_AGE_SECONDS,
    ) -> None:
        self._read = read
        self._clock = clock
        self._interval = interval_seconds
        self._max_age = max_age_seconds
        self._lock = threading.Lock()
        self._enabled: frozenset[str] = frozenset()
        self._read_at = float("-inf")
        self._thread: threading.Thread | None = None
        self.reads = 0
        self.failures = 0

    def refresh(self) -> bool:
        """One read; True when it replaced the rows."""
        started = self._clock()
        self.reads += 1
        try:
            enabled = self._read()
        except Exception as exc:  # noqa: BLE001 - a failed read ages the copy; the request goes on
            self.failures += 1
            logger.warning("fastpath enabled copy: read failed (%s); keeping %d rows", type(exc).__name__,
                           len(self._enabled))
            return False
        with self._lock:
            if started >= self._read_at:
                self._enabled, self._read_at = enabled, started
        return True

    def enables(self, workspace_id: str) -> bool:
        """Whether the switch enables the workspace, by a fresh copy."""
        with self._lock:
            enabled, read_at = self._enabled, self._read_at
        return self._clock() - read_at <= self._max_age and workspace_id in enabled

    def lists(self, workspace_id: str) -> bool:
        """Whether the copy's last rows enable the workspace, however old:
        the pass-over log's test, so a stale copy still names the enabled
        workspaces it turns away."""
        with self._lock:
            return workspace_id in self._enabled

    def start(self) -> None:
        """Start the reading thread, once."""
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._run, name="fastpath-enabled-copy", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        try:
            while True:
                started = self._clock()
                self.refresh()
                time.sleep(max(0.0, self._interval - (self._clock() - started)))
        except BaseException as exc:  # noqa: BLE001 - logged once; the thread ends either way
            # The class name alone: an exception's text can carry anything.
            # From here the copy only ages, and past its maximum age it
            # enables nobody, so every request takes today's path.
            logger.error("fastpath enabled copy: refresh thread exited (%s); the copy ages and enables nobody "
                         "past %.0f s", type(exc).__name__, self._max_age)


def spanner_enabled_workspaces(database: Any) -> Callable[[], frozenset[str]]:
    """The copy's read over the store's Spanner database: one strong
    single-use read of the enabled rows, within its own timeout."""

    def read() -> frozenset[str]:
        with database.snapshot() as snap:
            rows = snap.execute_sql(FAST_PATH_ENABLED_WORKSPACES, timeout=ENABLED_COPY_READ_TIMEOUT_SECONDS)
            return frozenset(str(row[0]) for row in rows)

    return read


class CallersBudget(Protocol):
    """The time that the caller of a settle has for its own work, which that of the
    settle's lease is no part of."""

    def ask(self) -> bool:
        """Stop it while the settle is sent and answered, or False when none is left."""

    def asked(self) -> None:
        """Start it again, if it is stopped."""


class FrontDoorClient:
    """Calls the front doors in turn, with one breaker per address.

    `front_doors` yields the serving addresses; `timeout_seconds` is the
    whole budget of one call, spent inline on a customer request.
    `names_every_row` is whether a call says what its row says of its hold also
    for a row with no mark (fastpath_settle.row_of), which a front door from
    before marks refuses. `cells` are the ranges of the cells to ask, in their
    order (Settings.fastpath_cells_to_ask): a call begins with the next one's
    front doors only once it has none left of the one before, and an address in
    none of them is not asked. With none given, every address is of one cell.
    """

    def __init__(
        self,
        front_doors: Callable[[float], Sequence[str]],
        *,
        timeout_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        names_every_row: bool = False,
        cells: Sequence[ipaddress.IPv4Network] = (),
    ) -> None:
        self.names_every_row = names_every_row
        self._cells = tuple(cells)
        self._front_doors = front_doors
        self._budget = float(timeout_seconds)
        self._clock = clock
        self._sleep = sleep
        self._client = httpx.Client(timeout=timeout_seconds, transport=transport, follow_redirects=False)
        self._breakers: dict[str, _Breaker] = {}
        self._turn = 0
        self._lock = threading.Lock()
        self.malformed_lease_ids = 0
        # The whole call, the membership read included, runs on a thread of
        # its own so the caller's wait is bounded by the budget whatever the
        # SDK or the socket do; a call left behind ends on its own timeouts.
        # One permit per thread: a call with no permit is today's path at
        # once, and nothing is ever queued to start later with a budget of
        # its own.
        self._permits = threading.BoundedSemaphore(WORKERS)
        self._heartbeat_permits = threading.BoundedSemaphore(HEARTBEAT_WORKERS)

    def close(self) -> None:
        self._client.close()

    # -- authorize --------------------------------------------------------

    def authorize(
        self, *, workspace_id: str, request: str, estimate: int, stream: bool, boot: bytes, ceiling: int = 0,
        admission: str = "",
    ) -> Admitted | None:
        """An admission under a lease, or None: today's path. None covers
        `off`, `busy`, `invalid`, a front door that failed, no front door at
        all, and an `admitted` answer missing a usable `Envelope` or
        `EndOfLife`; those reasons are logged, never raised, since a request
        must not fail for a fast path that is not there.

        Once `Envelope` and `EndOfLife` are valid, an absent `Lease` returns
        an ``Admitted`` with ``lease_id=None`` (an older front door), while a
        present but malformed `Lease` increments ``malformed_lease_ids``,
        logs a warning, and raises ``MalformedLeaseId`` carrying the envelope
        and end of life so the caller can release the hold and refuse rather
        than write an unguarded row. Invalid-envelope or end-of-life fallback
        takes precedence over ``MalformedLeaseId``: if either is missing or
        unusable, the method returns None without inspecting `Lease`.

        ``ceiling`` is a stream's spend ceiling above its hold
        (``stream_ceiling``), sent as ``Ceiling`` only when set, so an
        authorize without one is the body it was before the field
        (docs/design/fast-admission-streams.md section 12.4). The owner
        refuses a ceiling below the hold or on a hold that is not a stream,
        so neither is sent.

        ``admission`` is what the row is admitted with
        (``fastpath_marks.admission``), sealed in the envelope, and sent only for
        a workspace whose settles are marked."""
        if estimate < 0 or not boot or not workspace_id:
            return None
        if ceiling < 0 or (ceiling and (not stream or ceiling < estimate)):
            logger.warning("fastpath authorize with an invalid ceiling workspace=%s", workspace_id)
            return None
        body = {
            "Workspace": workspace_id,
            "Request": request,
            "Estimate": int(estimate),
            "Stream": bool(stream),
            "Boot": base64.b64encode(boot).decode("ascii"),
            **({"Ceiling": int(ceiling)} if ceiling else {}),
            **({"Admission": admission} if admission else {}),
        }
        # Not longer than the request's own time: an admission that comes after
        # it could only be given back.
        left = shared_rpc_budget_remaining()
        answer = self._call(
            "/v1/authorize", body, deadline=None if left is None else self._clock() + min(self._budget, left),
        )
        if answer is None:
            return None
        status = answer.get("Status")
        if status != ADMITTED:
            logger.info("fastpath authorize %s workspace=%s", status, workspace_id)
            return None
        envelope = answer.get("Envelope")
        end_of_life = _parse_time(answer.get("EndOfLife"))
        if not isinstance(envelope, str) or not envelope or end_of_life is None:
            logger.warning("fastpath authorize admitted without an envelope or end of life")
            return None
        lease_id: str | None = None
        if "Lease" in answer:
            raw_lease = answer["Lease"]
            if is_valid_lease_id(raw_lease):
                lease_id = raw_lease
            else:
                with self._lock:
                    self.malformed_lease_ids += 1
                logger.warning("fastpath authorize admitted with a malformed lease id workspace=%s", workspace_id)
                raise MalformedLeaseId(envelope=envelope, end_of_life=end_of_life)
        return Admitted(envelope=envelope, end_of_life=end_of_life, lease_id=lease_id)

    # -- terminals --------------------------------------------------------

    def settle(
        self,
        *,
        envelope: str,
        charge: int,
        full: bytes,
        money: dict[str, Any],
        origin: SettleOrigin | None = None,
        row: Mapping[str, Any] | None = None,
        budget: CallersBudget | None = None,
        endpoint: str | None = None,
    ) -> Terminal:
        """The authorization's settle, with the charge Python priced and the
        full record the pending work needs. ``origin`` is sent as ``Origin``
        only when given, since an older front door refuses unknown fields, and
        so is ``row``, which the envelope was read off (fastpath_settle.row_of).
        ``endpoint`` is sent as ``Endpoint`` only for a second-marked open row
        whose settle names an endpoint the catalog no longer lists, so the
        owner checks it against its hold's heartbeats. The settle is not sent
        once ``budget`` is spent. Raises FrontDoorUnavailable when no front
        door answered."""
        body: dict[str, Any] = {
            "Envelope": envelope,
            "Charge": int(charge),
            "Full": _bytes(full),
            "Money": _money(money),
        }
        if origin is not None:
            body["Origin"] = origin
        if endpoint is not None:
            body["Endpoint"] = endpoint
        return self._terminal("/v1/settle", body, row, budget)

    def refund(self, *, envelope: str, money: dict[str, Any], row: Mapping[str, Any] | None = None) -> Terminal:
        body = {"Envelope": envelope, "Money": _money(money)}
        return self._terminal("/v1/refund", body, row)

    def _terminal(
        self, path: str, body: dict[str, Any], row: Mapping[str, Any] | None, budget: CallersBudget | None = None,
    ) -> Terminal:
        if row is not None:
            body["Row"] = dict(row)
        answer = self._call(path, body, strict_json=True, budget=budget)
        if answer is None:
            raise FrontDoorUnavailable(path)
        try:
            return _read_answer(answer, disposition=False)
        except ValueError as exc:
            raise FrontDoorUnavailable(f"{path}: malformed answer") from exc

    # -- heartbeats -------------------------------------------------------

    def heartbeat(
        self,
        *,
        envelope: str,
        seq: int,
        digest: bytes,
        usage: int,
        running: int,
        basis: bytes | None,
        counts: Mapping[str, int] | None = None,
        endpoint: str | None = None,
        row: Mapping[str, Any] | None = None,
        tell: bool = False,
    ) -> HeartbeatAnswer:
        """A leased stream's heartbeat (docs/design/fast-admission-streams.md
        section 4.2), on the heartbeat permits. `digest` is the 32 bytes of
        the heartbeat's hash; `basis` is sent only on a hold's first
        heartbeat. `counts` and `endpoint` are the request's token counts so
        far (counts_fit) and the endpoint serving it, both or neither: a front
        door refuses one alone. `row` is the stream's (fastpath_settle.row_of).
        `tell` asks for the answer's `hold` too, for a comparison alone: one that
        is missing or cannot be read changes nothing else of the answer.
        No echoed deadline is sent: Python keeps none,
        so every
        heartbeat after a hold's first carries EchoGranted, which has the owner
        take the deadline it last granted as the echo (section 4.6 item 1). A
        front door or owner from before increment 2 refuses the field, so the
        setting that admits streams moves only once increment 2b is pinned on
        every owner and front door (docs/runbooks/fastpath-streams.md).

        A first send answered `retry` is sent once more, the same body, within
        what remains of the same budget (HEARTBEAT_RESEND_AFTER_SECONDS), so
        the whole call, both sends and the wait between them, never takes
        longer than one call did. Raises FrontDoorUnavailable when no front
        door answered, or the answer does not parse."""
        body = _heartbeat_body(envelope, seq, digest, usage, running, basis, counts, endpoint, row)
        if tell:
            body["Tell"] = True
        began = self._clock()
        deadline = began + self._budget
        answer = self._call("/v1/heartbeat", body, permits=self._heartbeat_permits, deadline=deadline)
        resent = False
        if answer is not None and answer.get("Status") == RETRY:
            resend_at = max(began + HEARTBEAT_RESEND_AFTER_SECONDS, self._clock())
            if deadline - resend_at >= HEARTBEAT_RESEND_FLOOR_SECONDS:
                pause = resend_at - self._clock()
                if pause > 0:
                    self._sleep(pause)
                answer = self._call("/v1/heartbeat", body, permits=self._heartbeat_permits, deadline=deadline)
                resent = True
        if answer is None:
            raise FrontDoorUnavailable("/v1/heartbeat: resent" if resent else "/v1/heartbeat")
        status, hold = _heartbeat_status(answer), _read_hold(answer) if tell else None
        if status != ACCEPTED:
            return HeartbeatAnswer(status=status, deadline=None, resent=resent, hold=hold)
        granted = _parse_time(answer.get("Deadline"))
        if granted is None:
            raise FrontDoorUnavailable("/v1/heartbeat: accepted without a deadline")
        return HeartbeatAnswer(status=status, deadline=granted, resent=resent, hold=hold)

    def check_heartbeat(
        self,
        *,
        envelope: str,
        seq: int,
        digest: bytes,
        usage: int,
        counts: Mapping[str, int] | None = None,
        endpoint: str | None = None,
        row: Mapping[str, Any] | None = None,
    ) -> HeartbeatAnswer:
        """What the owner would say of a heartbeat by its own rules: it logs and
        keeps nothing of it. One call within its budget, which tries another front
        door when one does not answer, and is not made again for an owner's
        `retry`; by a client that no customer's call goes by
        (gateway._fastpath_checks). Raises FrontDoorUnavailable as heartbeat does."""
        body = _heartbeat_body(envelope, seq, digest, usage, 0, None, counts, endpoint, row)
        body["Check"] = True
        answer = self._call("/v1/heartbeat", body, permits=self._heartbeat_permits)
        if answer is None:
            raise FrontDoorUnavailable("/v1/heartbeat: check")
        return HeartbeatAnswer(status=_heartbeat_status(answer), deadline=None, hold=_read_hold(answer))

    # -- disposition ------------------------------------------------------

    def disposition(
        self, *, envelope: str, row: Mapping[str, Any] | None = None, decided: bool = False,
    ) -> Disposition:
        """An authorization's disposition by its envelope
        (docs/design/fast-admission-streams.md section 6.4), the front
        door's read-only POST /v1/disposition. `row` is the one that the envelope
        was read off (fastpath_settle.row_of). With `decided` its owner is asked
        first, which alone knows a winner that the auditor has not stored yet.
        Raises FrontDoorUnavailable when no front door answered, the answer does
        not parse, or the front doors do not serve the path or the question (a
        release from before it): every one of them is pending to the caller,
        never a refund."""
        body: dict[str, Any] = {"Envelope": envelope}
        if row is not None:
            body["Row"] = dict(row)
        if decided:
            body["Decided"] = True
        answer = self._call("/v1/disposition", body, unserved_ok=True, strict_json=True)
        if answer is None:
            raise FrontDoorUnavailable("/v1/disposition")
        if answer.get("Status") == UNSERVED:
            raise FrontDoorUnavailable("/v1/disposition: not served")
        try:
            got = _read_answer(answer, disposition=True)
        except ValueError as exc:
            raise FrontDoorUnavailable("/v1/disposition: malformed answer") from exc
        return Disposition(
            status=got.status,
            outcome=got.outcome,
            cost=got.cost,
            cost_known=got.cost_known,
            snapshot_seq=got.snapshot_seq,
            snapshot=got.snapshot,
            digest=got.digest,
        )

    # -- transport --------------------------------------------------------

    def _call(
        self,
        path: str,
        body: dict[str, Any],
        *,
        permits: threading.BoundedSemaphore | None = None,
        unserved_ok: bool = False,
        deadline: float | None = None,
        strict_json: bool = False,
        budget: CallersBudget | None = None,
    ) -> dict[str, Any] | None:
        """One JSON call within one budget for the whole call, the membership
        read included: the caller waits at most the budget, or until
        `deadline` (on the client's clock) when one is given, a budget the
        caller has begun to spend. None when no front door answered 200 with
        a JSON object in time. `permits` is the pool the call's worker takes
        from: the authorize and terminal one unless named. `strict_json` reads
        the answer with _strict_json. `budget` is asked before each send, and
        stopped from then until the send is answered, or is waited for no more."""
        pool = permits if permits is not None else self._permits
        if not pool.acquire(blocking=False):
            logger.warning("fastpath %s: every worker busy", path)
            return None
        if deadline is None:
            deadline = self._clock() + self._budget
        wait = min(deadline - self._clock(), self._budget)
        if wait <= 0:
            pool.release()
            logger.warning("fastpath %s: budget spent", path)
            return None
        done = threading.Event()
        answer: list[dict[str, Any] | None] = [None]
        # Of a front door that could not publish: what the caller gets if the
        # next has not answered in time.
        unpublished: list[dict[str, Any]] = []

        def run() -> None:
            try:
                answer[0] = self._call_within(path, body, deadline, unserved_ok, strict_json, budget, unpublished)
            except Exception:  # noqa: BLE001 - a front door call must not fail the request
                logger.exception("fastpath %s failed", path)
                answer[0] = unpublished[-1] if unpublished else None
            finally:
                # The permit comes back before the caller is woken: a
                # caller that calls again at once (a heartbeat's resend) must
                # find it free, not race this thread for it.
                pool.release()
                done.set()

        worker = threading.Thread(target=run, name="fastpath-front-door", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            # Not started, so nothing runs later: the permit comes back now.
            pool.release()
            logger.warning("fastpath %s: no thread", path)
            return None
        # A thread can take long to start, and the caller has no more time for it.
        if not done.wait(max(0.0, min(wait, deadline - self._clock()))):
            if budget is not None:
                budget.asked()
            logger.warning("fastpath %s: budget spent", path)
            return unpublished[-1] if unpublished else None
        return answer[0]

    def _call_within(
        self,
        path: str,
        body: dict[str, Any],
        deadline: float,
        unserved_ok: bool = False,
        strict_json: bool = False,
        budget: CallersBudget | None = None,
        unpublished: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """The call itself, tried on at most DOORS_PER_CALL front doors the
        breakers allow, in turn from a rotating start, each request given what
        remains of the budget. Past the deadline nothing is sent, and an
        answer that comes late changes no breaker: the caller has gone.
        A settle that its front door could not publish (`Unpublished`) is that
        front door's failure, and the next is asked; the answer is given only
        when no other comes in time, and is put in `unpublished` at once. With
        `unserved_ok`, a 404 is answered {"Status": "unserved"} and moves no
        breaker: a front door from before a read-only path. So is a 400 to a
        question that names its row: one from before those refuses a body with a
        field that it does not know."""
        if self._clock() >= deadline:
            return None
        # Its own time, whatever the caller has left: the list is every caller's,
        # and one that failed is kept as it is until the next is due.
        serving = tuple(self._front_doors(self._budget))
        # Each cell's front doors, asked in turn from a start that moves on with
        # every call that has one to ask.
        cells = [[door for door in serving if _is_in(door, cell)] for cell in self._cells] if self._cells else [serving]
        if not any(cells):
            logger.warning("fastpath %s: no serving front door", path)
            return None
        with self._lock:
            turn = self._turn
            self._turn += 1
        addresses = [doors[(turn + i) % len(doors)] for doors in cells for i in range(len(doors))]
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
        unpublished = [] if unpublished is None else unpublished
        tries = 0
        for address in addresses:
            if tries == DOORS_PER_CALL:
                break
            breaker = self._breakers.setdefault(address, _Breaker())
            now = self._clock()
            if breaker.is_open(now):
                continue
            tries += 1
            remaining = deadline - now
            if remaining <= 0:
                logger.warning("fastpath %s: budget spent before %s", path, address)
                break
            if budget is not None and not budget.ask():
                logger.warning("fastpath %s: its caller's budget spent before %s", path, address)
                break
            try:
                try:
                    response = self._client.post(
                        f"http://{address}{path}",
                        content=payload,
                        headers={"Content-Type": "application/json"},
                        timeout=httpx.Timeout(remaining, connect=min(CONNECT_TIMEOUT_SECONDS, remaining)),
                    )
                finally:
                    # What a failure takes to tell of is the caller's time.
                    if budget is not None:
                        budget.asked()
            except httpx.HTTPError as exc:
                self._failed(breaker, deadline)
                logger.warning("fastpath %s via %s failed: %s", path, address, type(exc).__name__)
                continue
            if unserved_ok and (response.status_code == 404 or response.status_code == 400 and body.keys() & {"Row", "Decided"}):
                # A front door from before the path, or the question: it is up, and
                # does not serve this. Neither its health nor a failure; the caller
                # reads it as no answer of the path's own.
                logger.warning("fastpath %s via %s: not served", path, address)
                return {"Status": UNSERVED}
            if response.status_code != 200:
                # 400 and 500 are the front door's own answers to a bad body or
                # a bad encode, and 502 is an owner that it could not reach. Each
                # counts against it, and the call goes on to the next front door.
                self._failed(breaker, deadline)
                logger.warning("fastpath %s via %s answered %d", path, address, response.status_code)
                continue
            try:
                answer = _strict_json(response.content) if strict_json else response.json()
            except ValueError:
                self._failed(breaker, deadline)
                logger.warning("fastpath %s via %s answered no JSON", path, address)
                continue
            if not isinstance(answer, dict):
                self._failed(breaker, deadline)
                continue
            if self._clock() >= deadline:
                # Too late for the caller, who has gone: neither health nor
                # failure, the breaker is left as it was.
                break
            if _is_unpublished(path, answer):
                unpublished.append(answer)
                self._failed(breaker, deadline)
                logger.warning("fastpath %s via %s: publish not acknowledged", path, address)
                continue
            breaker.record_success()
            return answer
        return unpublished[-1] if unpublished else None

    def _failed(self, breaker: _Breaker, deadline: float) -> None:
        """A failure counts only while the caller is still waiting."""
        now = self._clock()
        if now < deadline:
            breaker.record_failure(now)


def _is_unpublished(path: str, answer: dict[str, Any]) -> bool:
    """Whether it is a settle that failed since its front door could not publish
    it. No other answer is sent on for saying so: what it means is its reader's
    to say."""
    if path != "/v1/settle" or answer.get("Unpublished") is not True:
        return False
    try:
        return _read_answer(answer, disposition=False).status == FAILED
    except ValueError:
        return False


def _is_in(address: str, cell: ipaddress.IPv4Network) -> bool:
    """Whether the nodes take a member of this address for one of the cell's
    (fastpath/internal/ring/cell.go, Within): an IP address and a port, an IPv4
    address written as an IPv6 one being the IPv4 one that it is."""
    parts = re.fullmatch(r"(?:\[([0-9A-Fa-f:.]+)\]|([0-9.]+)):([0-9]+)", address)
    if parts is None or int(parts[3]) > 65535:
        return False
    try:
        at = ipaddress.IPv6Address(parts[1]).ipv4_mapped if parts[1] else ipaddress.IPv4Address(parts[2])
    except ValueError:
        return False
    return at is not None and at in cell


def _bytes(value: bytes) -> str:
    """Go's []byte on the wire: standard base64."""
    return base64.b64encode(value).decode("ascii")


def _money(money: dict[str, Any]) -> str:
    """The money fields as the front door takes them, []byte of a JSON
    document, which the drain log keeps as sent."""
    return _bytes(json.dumps(money, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    # Go writes nanoseconds; Python parses at most microseconds.
    if "." in text:
        head, _, rest = text.partition(".")
        digits = ""
        i = 0
        while i < len(rest) and rest[i].isdigit():
            digits += rest[i]
            i += 1
        text = f"{head}.{digits[:6]}{rest[i:]}"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def records_durable(settle_outbox_enabled: bool, typed_store: Any) -> bool:
    """The leased settle writes its records, its resolved intent and its
    activity row in one commit: it needs the settle outbox and a store that
    builds activity rows in that commit. The pilot's ``records_durable`` and
    the fast path's edge policy both read this."""
    return settle_outbox_enabled and callable(
        getattr(getattr(typed_store, "_operational_analytics_outbox", None), "activity_insert_statement", None)
    )


_INT64_MIN, _INT64_MAX = -(1 << 63), (1 << 63) - 1


def counts_fit(counts: Mapping[str, int]) -> bool:
    """Whether a heartbeat's counts fit a signed 64-bit integer: each of them, and the
    sum of input, output, cache read and cache creation. The lease's owner keeps input
    plus output as the scalar usage. The input has the cached tokens in it already
    (normalized_delivered_prompt), so adding them here asks for more than any sum that
    is made of the counts."""
    tokens = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    return max(sum(counts[name] for name in tokens), *counts.values()) <= _INT64_MAX


# -- reading a terminal's and a disposition's answer ----------------------------
#
# The rules are the front door's own (fastpath/internal/frontdoor/http.go), and
# fastpath/testdata/heartbeat_fields_answers_v1.json holds both sides to them.

_DISPOSITION_KEYS = frozenset({"Status", "Outcome", "Cost", "CostKnown", "SnapshotSeq", "Snapshot", "Digest"})
_TERMINAL_KEYS = _DISPOSITION_KEYS | {"Kind", "Charge", "Unpublished"}
_COUNT_KEYS = frozenset({
    "cache_creation_input_tokens", "cache_read_input_tokens", "input_tokens",
    "output_tokens", "price_tier_input_tokens", "reasoning_tokens",
})
# What Go's unicode.IsSpace and GatewayHeartbeatRequest trim from an endpoint's
# ends. str.strip would trim 0x1c to 0x1f as well.
_SPACES = frozenset("\t\n\v\f\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000").union(map(chr, range(0x2000, 0x200B)))


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a JSON key repeated")
    return out


def _plain_int(text: str) -> int:
    if text == "-0":
        raise ValueError("a JSON integer spelled -0")
    return int(text)


def _strict_json(raw: bytes) -> Any:
    """`raw` as json.loads reads it, but only up to the 4 MiB Go's readers take,
    as UTF-8 with no byte order mark, and with no repeated key or -0 at any
    depth."""
    if len(raw) > 4 << 20:
        raise ValueError("an answer past 4 MiB")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_int=_plain_int)


def _uint63(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= _INT64_MAX:
        raise ValueError("not an integer from 0 to 2^63 - 1")
    return value


def _text(value: Any) -> str:
    if type(value) is not str:
        raise ValueError("not a string")
    return value


def _counts(value: Any) -> dict[str, int]:
    if type(value) is not dict or value.keys() != _COUNT_KEYS:
        raise ValueError("a snapshot's counts")
    return {key: _uint63(count) for key, count in value.items()}


def _endpoint(value: Any) -> str:
    endpoint = _text(value)
    if not 1 <= len(endpoint) <= 128 or endpoint[0] in _SPACES or endpoint[-1] in _SPACES:
        raise ValueError("a snapshot's endpoint")
    endpoint.encode("utf-8")  # a UnicodeEncodeError, so a ValueError, for a lone surrogate
    return endpoint


def _reap_snapshot(value: Any) -> ReapSnapshot:
    if type(value) is not dict or value.keys() != {"counts", "endpoint", "charge"}:
        raise ValueError("a snapshot's keys")
    return ReapSnapshot(
        counts=_counts(value["counts"]), endpoint=_endpoint(value["endpoint"]), charge=_uint63(value["charge"]),
    )


def _heartbeat_body(
    envelope: str,
    seq: int,
    digest: bytes,
    usage: int,
    running: int,
    basis: bytes | None,
    counts: Mapping[str, int] | None,
    endpoint: str | None,
    row: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if (counts is None) != (endpoint is None):
        raise ValueError("a heartbeat has counts and an endpoint, or neither")
    body: dict[str, Any] = {
        "Envelope": envelope,
        "GatewaySeq": int(seq),
        "Hash": _bytes(digest),
        "Usage": int(usage),
        "Running": int(running),
    }
    if basis is not None:
        body["Basis"] = _bytes(basis)
    if seq > 1:
        body["EchoGranted"] = True
    if counts is not None:
        body["Counts"] = dict(counts)
        body["Endpoint"] = endpoint
    if row is not None:
        body["Row"] = dict(row)
    return body


def _heartbeat_status(answer: dict[str, Any]) -> str:
    status = answer.get("Status")
    if not isinstance(status, str) or not status:
        raise FrontDoorUnavailable("/v1/heartbeat: malformed answer")
    return status


def _read_hold(answer: dict[str, Any]) -> HeldHold | None:
    """The Hold of a heartbeat's answer, or None when it has none or one that is
    not as the owner says it: what is told for a comparison ends no stream."""
    status, value = answer["Status"], answer.get("Hold")
    if type(value) is not dict or status not in {ACCEPTED, STALE, REJECTED}:
        return None
    try:
        rule = _text(value["Rule"]) if "Rule" in value else None
        if (rule == "stale_seq") != (status == STALE) or rule is not None and (status == ACCEPTED or rule not in HOLD_RULES):
            raise ValueError("a hold's rule")
        kept = "Counts" in value or "Endpoint" in value
        return HeldHold(
            before=_uint63(value["Before"]),
            rule=rule,
            counts=_counts(value["Counts"]) if kept else None,
            endpoint=_endpoint(value["Endpoint"]) if kept else None,
        )
    except (KeyError, ValueError):
        return None


def _read_answer(answer: dict[str, Any], *, disposition: bool) -> Terminal:
    """A terminal's answer, or a disposition's, which has no Kind or Charge and
    leaves a zero Cost out. ValueError for one that breaks the front door's
    rules, or has a key that is none of these: a new field is read here before
    a front door sends it. Refused too, for every row, is a winner told of in an
    answer that is no winner's, a disposition in one that is not settled, and a
    refund or a release that tells a charge: no front door answers with any of
    them, and one part of such an answer was believed before any row was marked."""
    if unknown := answer.keys() - (_DISPOSITION_KEYS if disposition else _TERMINAL_KEYS):
        raise ValueError(f"an answer's keys {sorted(unknown)}")
    unpublished = answer.get("Unpublished", False)
    if type(unpublished) is not bool or (unpublished and answer.get("Status") != FAILED):
        raise ValueError("an answer that is unpublished and not failed")
    digest: bytes | None = None
    if "Digest" in answer:
        raw = _text(answer["Digest"])
        digest = base64.b64decode(raw, validate=True)
        if len(digest) != 32 or base64.b64encode(digest).decode() != raw:
            raise ValueError("a digest must be 32 bytes in standard padded base64")
    got = Terminal(
        status=_text(answer.get("Status")),
        kind=_text(answer.get("Kind", "")),
        charge=_uint63(answer.get("Charge", 0)),
        outcome=_text(answer.get("Outcome", "")),
        cost=_uint63(answer.get("Cost", 0)),
        cost_known=answer.get("CostKnown", False),
        snapshot_seq=_uint63(answer["SnapshotSeq"]) if "SnapshotSeq" in answer else None,
        snapshot=_reap_snapshot(answer["Snapshot"]) if "Snapshot" in answer else None,
        digest=digest,
    )
    if not got.status or type(got.cost_known) is not bool:
        raise ValueError("an answer's Status or CostKnown")
    if got.digest is not None and not (
        (got.status == WON and got.kind in {"settle", "reap"})
        or (got.status == SETTLED and got.outcome in {"settled", "reaped_snapshot"})
    ):
        raise ValueError("an answer cannot carry a digest")
    if not disposition and ((got.status == WON and "Charge" not in answer) or (got.cost_known and "Cost" not in answer)):
        raise ValueError("an answer with no amount")
    if disposition and got.status == WON:
        raise ValueError("a disposition's status")
    if ((got.kind or got.charge) and got.status != WON) or (
            (got.outcome or got.cost_known or got.cost) and got.status != SETTLED):
        raise ValueError("an answer's status has no such fields")

    charged: int | None = None  # what a reap's snapshot must say it charged
    if got.kind == "reap":
        ok = got.snapshot_seq != 0
        charged = got.charge
    elif got.outcome == "reaped_snapshot":
        ok = True
        if got.cost_known:
            charged = got.cost
        else:
            ok = not got.cost
        if got.snapshot_seq == 0:  # a reap of a hold no heartbeat reached
            ok = ok and charged == 0
    else:
        ok = got.snapshot_seq is None
        if got.kind in {"refund", "release"} or got.outcome in {"refunded", "released"}:  # an uncharged end
            ok = ok and not got.charge and not got.cost
    if got.snapshot is not None:
        ok = ok and bool(got.snapshot_seq) and got.snapshot.charge == charged
    if not ok:
        raise ValueError("an answer's fields do not go together")
    return got


def _window_limits(key: ApiKey) -> tuple[object, object, object]:
    """The daily, weekly and monthly limits as stored, unconverted."""
    return (key.limit_daily_microdollars, key.limit_weekly_microdollars, key.limit_monthly_microdollars)


def key_windows_covered(mode: str, key: ApiKey) -> bool:
    """Whether ``fastpath_pilot_key_windows`` covers this key's configured
    spend windows (docs/design/fast-admission-e2-key-windows.md section 5):
    ``alert`` covers an alert-only key, ``enforce`` an alert-only or an
    enforcing one, ``off`` none. The key's fields are read as the Go edge
    reads them (gwstate/facts.go): ``budget_alert_only`` as a strict bool
    (absent is the ApiKey default, false) and each configured window as an
    integer in int64. Python's authorize reads the flag by truthiness and the
    limits with ``int()``; a key whose fields only those readings accept is
    ``key_shape`` on the edge, and is covered by no mode here either."""
    if mode not in {"alert", "enforce"}:
        return False
    for value in _window_limits(key):
        if value is not None and not (type(value) is int and _INT64_MIN <= value <= _INT64_MAX):
            return False
    alert_only = key.budget_alert_only
    if alert_only is True:
        return True
    return alert_only is False and mode == "enforce"


def pilot_key_python_only(key: ApiKey) -> bool:
    """A key whose every request Python admits itself, holding the estimate
    in the key's rows (``ApiKey.python_admission_only``): kept off a lease,
    as gwstate.ParseKey keeps it off the edge as key_limit. Anything but
    False keeps it off, so a value a body should never hold fails safe."""
    return key.python_admission_only is not False


def pilot_key_capped(mode: str, key: ApiKey) -> bool:
    """The cohort's ``key_capped``: a key Python admits alone
    (``pilot_key_python_only``), a lifetime cap, or spend windows the mode
    does not cover. A key with none of them is not capped."""
    if pilot_key_python_only(key) or key.limit_microdollars is not None:
        return True
    if all(value is None for value in _window_limits(key)):
        return False
    return not key_windows_covered(mode, key)


def stream_ceiling(*, enabled: bool, stream: bool, reservation: int, estimate: int) -> int:
    """The Ceiling a stream's admission carries, the Go edge's streamCeiling
    (docs/design/fast-admission-streams.md section 12.2 item 4): with
    ``fastpath_stream_ceiling`` on, a stream whose reservation is below its
    estimate is held at the reservation and cut by its owner at the estimate,
    where Stage D cuts it; 0 for anything else, which sends no ceiling."""
    if enabled and stream and estimate > reservation:
        return int(estimate)
    return 0


def pilot_stream_reason(
    *,
    streams_enabled: bool,
    stage_d_reason: str | None,
    heartbeat_declared: bool,
    snapshot_booking: bool,
    hold_is_ceiling: bool,
) -> str | None:
    """Why a stream stays out of the lease cohort, or None when section 5.1
    of docs/design/fast-admission-streams.md lets it in, the first failing
    condition named:

    - ``stream.switch``: ``fastpath_pilot_streams`` is off;
    - ``stream.stage_d:<reason>``: Stage D's reason is not ``ok``, so the
      enclave will not heartbeat it;
    - ``stream.undeclared``: its boot did not declare usage heartbeats,
      whatever ``stage_d_require_heartbeat_declaration`` says;
    - ``stream.snapshot_booking``: ``reap_snapshot_booking_enabled`` is off,
      and the lease always charges an abandoned stream its snapshot;
    - ``stream.hold``: the reservation is not the estimate, the tripwire for
      a lowered stream reservation, which the lease would cut the stream at.
      ``hold_is_ceiling`` is also true for a stream whose admission carries
      its estimate as its ceiling (``stream_ceiling``), which its owner cuts
      it at instead.
    """
    if not streams_enabled:
        return "stream.switch"
    if stage_d_reason != "ok":
        return f"stream.stage_d:{stage_d_reason}"
    if not heartbeat_declared:
        return "stream.undeclared"
    if not snapshot_booking:
        return "stream.snapshot_booking"
    if not hold_is_ceiling:
        return "stream.hold"
    return None


def fastpath_covers(
    *, pilot_all: bool, pilot_workspace_ids: frozenset[str], pilot_exclude_ids: frozenset[str], workspace_id: str,
) -> bool:
    """Whether the pilot's policy covers the workspace
    (docs/design/fast-admission-widening.md section 9): in all mode, not on
    the exclude list; otherwise in the explicit set. The edge's
    EdgePolicy.Covers reads the same two members."""
    if pilot_all:
        return workspace_id not in pilot_exclude_ids
    return workspace_id in pilot_workspace_ids


def pilot_reason(
    *,
    enabled: bool,
    workspace_id: str,
    pilot_workspace_ids: frozenset[str],
    region: str,
    pilot_region_ids: frozenset[str],
    # Money gates (docs/design/fast-admission-widening.md section 4(c)):
    # required, so no caller is let through by leaving one out.
    federated: bool,
    async_shadow: bool,
    monitor_key: bool,
    stream: bool,
    standard_endpoint_pricing: bool,
    credit_funded: bool,
    boot_verified: bool,
    service_tier: str | None,
    key_capped: bool,
    budget_strict: bool,
    app_markup: bool,
    records_durable: bool,
    streams_enabled: bool = False,
    stage_d_reason: str | None = None,
    heartbeat_declared: bool = False,
    snapshot_booking: bool = False,
    hold_is_ceiling: bool = False,
    pilot_all: bool = False,
    pilot_exclude_ids: frozenset[str] = frozenset(),
    switch_enabled: bool = False,
) -> str | None:
    """Why an authorize stays on today's path, or None when the pilot takes
    it. The cohort is the design's §4.11 at its narrowest: a credit-funded
    key on a standard route, with a verified boot, no service tier, no key
    cap (``pilot_key_capped``), no markup, for a pilot workspace, from a
    pilot region; and a stream only as ``pilot_stream_reason`` lets it
    through (docs/design/fast-admission-streams.md section 5.1), else its
    reason is ``stream``. An idempotency key does not exclude a request (the enclave sends
    one on every authorize; docs/design/fast-admission-pilot.md), and neither
    does its idempotency_key_source. A speculation descriptor never reaches
    an authorize body (it has a route of its own).

    A pilot workspace is one ``fastpath_covers`` names: the explicit set, or
    in all mode (``pilot_all``) every workspace but ``pilot_exclude_ids``,
    and then only one the switch enables (``switch_enabled``, this process's
    fresh copy of the enabled rows; a stale copy enables nobody), so an
    unenabled workspace costs no front door call. Both are ``workspace``.

    Three reasons match the edge's (docs/design/fast-admission-widening.md
    section 4(c)): ``federated``, a federated (deferred-settlement) key or
    workspace (the edge's ``key.federated`` and ``workspace.federated``);
    ``async_shadow``, a workspace in ``async_settle_shadow_workspaces``
    (``policy.async_settle_shadow``); ``monitor_key``, the synthetic
    monitor's key (``policy.monitor_key``)."""
    if not enabled:
        return "disabled"
    if not fastpath_covers(pilot_all=pilot_all, pilot_workspace_ids=pilot_workspace_ids,
                           pilot_exclude_ids=pilot_exclude_ids, workspace_id=workspace_id):
        return "workspace"
    if region not in pilot_region_ids:
        return "region"
    if pilot_all and not switch_enabled:
        return "workspace"
    if federated:
        return "federated"
    if async_shadow:
        return "async_shadow"
    if monitor_key:
        return "monitor_key"
    if stream and pilot_stream_reason(
        streams_enabled=streams_enabled,
        stage_d_reason=stage_d_reason,
        heartbeat_declared=heartbeat_declared,
        snapshot_booking=snapshot_booking,
        hold_is_ceiling=hold_is_ceiling,
    ) is not None:
        return "stream"
    if not standard_endpoint_pricing:
        return "pricing"
    if not credit_funded:
        return "funding"
    if not boot_verified:
        return "boot"
    if service_tier:
        return "service_tier"
    if key_capped or budget_strict:
        return "key_cap"
    if app_markup:
        return "markup"
    if not records_durable:
        # The leased settle writes the activity row in its own commit, so
        # the pilot needs the durable activity outbox, not the direct sink.
        return "records"
    return None
