"""What kinds of settle and heartbeat production sends, counted by kind.

Step 1 of docs/design/fast-admission-terminals.md (section 8). A gate's
synthetic match runs a corpus of cases through both sides of what the gate
compares, and the corpus is generated, not sampled. These counts check the
generator: each case is given the signature its request would have here, and
a signature production counts that no case has is a kind the generator
missed.

Each settle Python answers and each heartbeat it answers is counted in
memory by its kind, and each process writes at most one line per tally once
a minute:

    INFO trusted_router.services.shape_counts metric=settle_shapes more=<0|1> counts={"<signature>":<n>,...}
    INFO trusted_router.services.shape_counts metric=heartbeat_verdicts more=<0|1> counts={"<verdict>":<n>,...}
    INFO trusted_router.services.shape_counts metric=leased_wire more=<0|1> counts={"<kind>":<n>,...}

and, while the lease's owner is compared with the row (RunningTotals, below), one
of another form, which is written again whole each minute:

    INFO trusted_router.services.shape_counts metric=heartbeat_rules process=<hex> last=<0|1> at_ms=<n> totals={...}

Each line is one whole record under LINE_BYTES (3,500) encoded bytes,
newline included. `more` describes the selected snapshot: `more=1` means
entries from that snapshot did not fit on this line (a backlog); `more=0`
means every entry in the snapshot fit, though concurrent additions made
after the snapshot can still remain pending in the tally. Names are written
in the tally's insertion order, not sorted. A name that is counted again
during a write moves to the end of the tally behind older unsent names, so
hot kinds cannot starve older ones.

One daemon thread per process is the only writer. It is started explicitly
in the serving lifecycle of counting surfaces (`combined`, `internal`, and
enabled `settle-drain`) via `start`, never by a request or bare import, and
writes to a duplicate of standard error taken once with `os.dup(2)` whose
blocking flags are never changed. There is no `logging`, no Python buffered
stream, no import on the writing path, and no `atexit` handler. Fork is
unsupported: the service runs one process and never forks.

Each encoded line is attempted with one `os.write` and no loop. If the whole
line is written, its counts are subtracted from the tally. If `os.write`
raises `OSError` (including `BrokenPipeError`) or returns 0, nothing was
written, the counts stay in the tally for a later pass, and the tally is not
retried in that pass. On a positive short write, the line's counts are
retired (lost, never replayed), so counts are at-most-once and never
doubled.

Fixed output budget per process:
- Ordinary passes run at most once every INTERVAL_SECONDS (60 s), scheduled
  INTERVAL_SECONDS after the last pass finished so missed ticks do not
  accumulate. Each pass writes at most one line per tally (at most 5 lines,
  under PASS_BYTES = 17,500 bytes).
- Shutdown asking (`Flusher.ask`) can add at most SHUTDOWN_PASSES (2) extra
  passes in the life of a process (at most 10 lines, under SHUTDOWN_BYTES =
  35,000 bytes), waiting at most SHUTDOWN_SECONDS (0.5 s) across waiting
  calls after a completed drain.

Guarantee: counting does no output and starts no thread on a request's
thread. The writer holds no lock a request takes while it validates, formats
or writes. It adds under 17,500 bytes a minute a process to standard error,
which every request's own log lines already write to synchronously, and at
most 35,000 more at shutdown. That can add to the backpressure on request
logging when the log's reader is behind; it is bounded traffic, not
isolation.

On a Linux pipe or FIFO, one successful write under LINE_BYTES (below
Linux's 4,096-byte PIPE_BUF) is contiguous, though it can land between
fragments of another writer's larger record. On other destinations (a file,
a socket, a terminal, macOS pipes) delivery is best effort. A reader takes
each valid line on its own, adds counts by name across lines and processes,
and refuses a malformed or cut line whole. The running totals are the exception:
each of their lines has everything since its process started (`RunningTotals`).

Evidence limits: a kind seen once in a valid line was sent. Silence proves
nothing by itself: "other" (when distinct kinds exceed MAX_NAMES = 500),
"invalid", `more=1`, a stalled or broken log, and any process exit (ordinary
or forced) with counts pending are each a limit on the evidence. Even a
completed drain adds at most two extra lines per tally, which cannot empty a
full tally of 500 long names (about 23 healthy minutes at about 22 kinds a
line). Output loss and backlog can bias leased-wire share estimates; a
comparison's gate reads its running totals, of which a lost line loses nothing.

A signature is a class, never a request. It is made of fixed words and of
one character for each field of the wire's schema, in the schema's order:

    -  not sent            n  sent as null
    t  true                f  false
    0  the number 0        1  the number 1
    s  2 to 999            m  1,000 to 99,999        l  100,000 and over
    p  sent, and not a number (a string, a list, an object, a fraction)

It carries no authorization, workspace, key, endpoint, model or request,
no request-level token counts or charges as numbers (aggregate counts per
kind are numeric), and nothing that ties two of a request's lines together. A line is written only from names its tally allows (`names`,
below, made from the schemas themselves and from what each wire checks
before its settle is counted) and from positive whole numbers: a name that
is none of them (or an allowed name too long to fit a line alone) is counted
as "invalid" and never written. Counting never fails its caller.
"""

from __future__ import annotations

import contextvars
import json
import math
import os
import re
import secrets
import threading
import time
import types
import typing
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from trusted_router.config import Settings

INTERVAL_SECONDS = 60.0
# The most distinct kinds a tally names at once; the rest fold into "other".
MAX_NAMES = 500
OTHER = "other"
# A name its tally's validator does not allow, or one too long to fit a line
# alone: none of this module's functions makes one.
INVALID = "invalid"
# Below Linux's PIPE_BUF (4,096), so one successful write to a Linux pipe or
# FIFO is contiguous. Every encoded line, newline included, stays strictly
# under this limit.
LINE_BYTES = 3_500
# As the console handler writes a line ("%(levelname)s %(name)s %(message)s",
# main.py), so the log's readers and filters see one more like the rest.
PREFIX = "INFO " + __name__ + " "
# How long a completed server shutdown waits for the last lines, once.
SHUTDOWN_SECONDS = 0.5
# At most two extra passes from asking in the life of a process: pre-drain
# and post-drain.
SHUTDOWN_PASSES = 2
# Three tallies and two RunningTotals, at most one line under LINE_BYTES each
# per pass.
PASS_BYTES = 5 * LINE_BYTES
SHUTDOWN_BYTES = SHUTDOWN_PASSES * PASS_BYTES

# The route types the gateway and the control plane send, by name. The field
# is free text on the older wire, so only a word listed here is ever written:
# a route the gateway composes under a family ("fusion.<role>") reads as its
# family, one that names whose it is reads as a fixed word, and any other
# text reads "other".
ROUTES = frozenset({
    "chat.completions", "responses", "messages", "embeddings", "rerank", "images", "videos", "designs",
    "audio.speech", "audio.transcriptions", "decide", "tools.fetch", "responses.input_tokens",
    "batch", "batch.native.chat.completions", "batch.native.embeddings",
    "responses.web_search", "responses.web_search.planner", "responses.web_search.final",
    "chat.completions.web_search", "chat.completions.web_search.planner", "chat.completions.web_search.final",
})
# Alone or with a role after a dot.
ROUTE_FAMILIES = ("fusion", "subagent", "advisor", "combo")
# polyphemus.SELECT_ROUTE_TYPE, and partner_billing's routes: "partner.",
# whose it is, then ".top_level" or ".internal.<role>". A test holds these
# to those modules' own words.
SELECT_ROUTE = "responses.polyphemus.select"
PARTNER_PREFIX = "partner."
ROUTE_WORDS = ("none", OTHER, "select", "partner.top_level", "partner.internal", "partner")
# What the async-v1 wire's schema allows (billing_snapshot.TerminalEnvelope).
ASYNC_ROUTES = ("chat.completions", "responses", "messages", "decide")
# Not part of a settle's shape: who it is for, and what never reaches a record.
OLDER_SKIPPED = frozenset({"authorization_id", "cache_affinity_key", "cache_affinity_explicit"})
# A settle the older wire answers 503 before it is tried: the key has its
# limit of settles in flight. Its retry is counted by its shape.
OLDER_NOT_ADMITTED = "wire=older kind=settle admission=limited"
# Why Python refuses a heartbeat; any other reads "other".
HEARTBEAT_REASONS = frozenset({
    "unknown_authorization", "boot_not_accepted", "already_terminal", "out_of_cohort", "stale_seq",
    "endpoint_mismatch", "usage_regression", "usage_exceeds_cap",
})
# Why the lease's owner does (fastpath_heartbeat.OWNER_REASONS; a test holds
# the two equal).
OWNER_REASONS = frozenset({
    "stale_seq", "already_terminal", "out_of_cohort",
    "endpoint_mismatch", "usage_regression",
})
# How the owner's word on a heartbeat was to the row's
# (fastpath_heartbeat.compare_owner_rules), and what else a heartbeat comes to
# while they are compared.
OWNER_RULE_VERDICTS = frozenset({"no_verdict", "decided", "other_sequence", "same", "differs"})
HEARTBEAT_RULE_ENDS = OWNER_RULE_VERDICTS | {
    "not_leased", "not_taken", "not_asked", "heartbeat_marked", "failed",
}
# Ends recorded in heartbeat_rules held_back={...} by UTC admission hour.
HEARTBEAT_HELD_BACK_ENDS = frozenset({"same", "differs"})
# Keep 28 UTC admission hours (a full 24-hour day plus margin) so worst-case
# held_back + totals always stay strictly under LINE_BYTES.
HEARTBEAT_HELD_BACK_HOURS = 28
# A heartbeat the route answered and never gave to the row's transaction.
HEARTBEAT_NOT_TAKEN = frozenset({"disabled", "bad_started_at", "bad_usage"})


class _Out:
    """The count lines' way out: a duplicate of standard error taken once at
    startup (`open`), leaving its flags unchanged. Only the daemon thread
    calls it, with no lock."""

    def __init__(self, fd: int = 2) -> None:
        self._source = fd
        self._fd: int | None = None

    def open(self) -> None:
        """Duplicate the source descriptor once without altering its flags."""
        if self._fd is None:
            self._fd = os.dup(self._source)

    def __call__(self, text: str) -> int:
        """Write one line in a single `os.write` and no loop.

        Returns the number of bytes written: `len(data)` when whole, a
        smaller positive int on a short write, or 0 when nothing was written
        (not open, zero return, or `OSError`).
        """
        fd = self._fd
        if fd is None:
            return 0
        data = text.encode("ascii", "backslashreplace")
        try:
            wrote = os.write(fd, data)
        except OSError:
            return 0
        return wrote if wrote > 0 else 0

    def close(self) -> None:
        """Close the module's duplicate descriptor, for a test."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)


OUT = _Out()


def emit(text: str) -> int:
    """Write one line, returning bytes written (0 when nothing was written).
    Looked up at each call, so a test can take its place."""
    return OUT(text)


def _entry_bytes(name: str, count: int) -> int:
    # json.dumps escapes non-ASCII to ASCII, so len() equals encoded bytes.
    return len(json.dumps(name)) + 1 + len(str(count))


def line(
    metric: str,
    counts: dict[Any, Any],
    names: Callable[[str], bool] | None,
) -> tuple[str, dict[Any, int]] | None:
    """Pack one whole line under LINE_BYTES from `counts` in insertion order.

    Returns `(text, taken)` where `taken` maps each original key folded into
    the line to its copied count, or `None` when there are no positive whole
    counts. A name refused by `names`, a non-str name, or an allowed name too
    long to fit a line alone adds to "invalid". Stops at the first entry that
    does not fit, marking `more=1` when any valid entry remains untaken.
    """
    head_prefix = f"{PREFIX}metric={metric} more="
    # "0" and "1" have the same width, so the header byte length is fixed.
    head_bytes = len((head_prefix + "0 counts=").encode("ascii", "backslashreplace"))
    empty_bytes = head_bytes + len("{}\n")
    selected: dict[str, int] = {}
    taken: dict[Any, int] = {}
    used = empty_bytes
    more = False

    for name, count in counts.items():
        if type(count) is not int or count <= 0:
            continue
        allowed = type(name) is str and (names is None or names(name))
        if allowed and empty_bytes + _entry_bytes(name, count) < LINE_BYTES:
            target = name
        else:
            target = INVALID
        if target in selected:
            new_count = selected[target] + count
            delta = len(str(new_count)) - len(str(selected[target]))
        else:
            delta = (1 if selected else 0) + _entry_bytes(target, count)
        if used + delta >= LINE_BYTES:
            more = True
            break
        selected[target] = selected.get(target, 0) + count
        used += delta
        taken[name] = count

    if not selected:
        return None
    text = f"{head_prefix}{1 if more else 0} counts=" + json.dumps(selected, separators=(",", ":")) + "\n"
    return text, taken


class MinuteCounts:
    """Counts by name. `add` only counts; `flush` writes at most one line
    and carries the rest in insertion order, and is the flusher's to call,
    never a request's."""

    def __init__(
        self,
        metric: str,
        *,
        names: Callable[[], Callable[[str], bool]] | None = None,
        max_names: int = MAX_NAMES,
    ) -> None:
        self.metric = metric
        self.names = names
        self._max_names = max_names
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def add(self, name: str) -> None:
        with self._lock:
            if name not in self._counts and len(self._counts) >= self._max_names:
                # At most max_names names and "other": max_names + 1 entries.
                name = OTHER
            self._counts[name] = self._counts.get(name, 0) + 1

    def flush(self) -> None:
        """Write at most one line for what is counted now, carrying the rest."""
        with self._lock:
            if not self._counts:
                return
            copied = dict(self._counts)
        allowed = self.names() if self.names is not None else None
        packed = line(self.metric, copied, allowed)
        if packed is None:
            return
        text, taken = packed
        if emit(text) <= 0:
            return
        with self._lock:
            for name, amount in taken.items():
                current = self._counts.get(name)
                if type(current) is not int:
                    continue
                left = current - amount
                del self._counts[name]
                if left > 0:
                    # Counted again during the write: move behind older unsent names.
                    self._counts[name] = left

    def pending(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def clear(self) -> None:
        """Forget what is counted, unwritten: between tests."""
        with self._lock:
            self._counts = {}


class RunningTotals:
    """What the requests of a comparison came to, counted from the process's
    start (docs/design/fast-admission-terminals.md section 8.1, "A day that
    counts"): each as it arrives and, by one word, as it ends. The whole is
    written each minute, so the next line has what a lost one had, and once more
    with `last=1` when the server has drained. A reader takes the difference of
    two lines, never their sum. One that arrived and has no end in a line was in
    flight then. A process whose lines stop without that last one has counts that
    nothing tells of. So one that compares (`on`) writes its line though it has
    counted nothing yet: an idle one that drained is told from one that was ended.

    `keep` is for names that end in a time, which grow in number as a process
    lives: only that many are kept, the last by their text, so the line stays
    under LINE_BYTES. A name that was dropped is of longer ago than any reader
    takes."""

    def __init__(
        self,
        metric: str,
        *,
        keep: int | None = None,
        held_back_keep_hours: int | None = None,
    ) -> None:
        self.metric = metric
        self.keep = keep
        self._held_back_keep_hours = held_back_keep_hours
        self.on = False
        self.last = False
        self._lock = threading.Lock()
        self._totals: dict[str, int] = {}
        self._held_back: dict[str, int] = {}

    def add(self, name: str, *, held_back_key: str | None = None) -> int:
        """Count one, and say how many of its name there are now."""
        with self._lock:
            self._totals[name] = number = self._totals.get(name, 0) + 1
            if held_back_key is not None:
                self._held_back[held_back_key] = self._held_back.get(held_back_key, 0) + 1
                if self._held_back_keep_hours is not None:
                    hours = sorted({key.partition("@")[2] for key in self._held_back})
                    if len(hours) > self._held_back_keep_hours:
                        drop = set(hours[: len(hours) - self._held_back_keep_hours])
                        for key in [k for k in self._held_back if k.partition("@")[2] in drop]:
                            del self._held_back[key]
            if self.keep is not None and len(self._totals) > self.keep:
                # Evict by admission hour first when keys carry " admitted=" so
                # "step=17 admitted=..." is not dropped ahead of older "step=8 admitted=...".
                for old in sorted(
                    self._totals, key=lambda k: (k.partition(" admitted=")[2] or k, k),
                )[: len(self._totals) - self.keep]:
                    del self._totals[old]
                    self._held_back.pop(old, None)
            return number

    def totals(self) -> dict[str, int]:
        with self._lock:
            return dict(self._totals)

    def held_back(self) -> dict[str, int]:
        with self._lock:
            return dict(self._held_back)

    def flush(self) -> None:
        """Write the one line, if this process compares or has counted anything.
        The flusher's to call."""
        # The time and the totals under the lock that a count takes: none comes
        # between the two, so a line has exactly what was counted by its time.
        with self._lock:
            last = self.last
            at_ms = time.time_ns() // 1_000_000
            totals = dict(self._totals)
            held = dict(self._held_back)
        if self.on or totals:
            extra = f" held_back={json.dumps(held, separators=(',', ':'))}" if held else ""
            emit(
                f"{PREFIX}metric={self.metric} process={PROCESS} last={int(last)} "
                f"at_ms={at_ms} totals={json.dumps(totals, separators=(',', ':'))}{extra}\n"
            )

    def clear(self) -> None:
        """Forget everything (a test's to call)."""
        with self._lock:
            self._totals = {}
            self._held_back = {}
        self.on = self.last = False


class _Passes:
    """One thread's passes over the tallies: how many were asked for, how
    many of those are done, and the one shutdown deadline shared by every
    waiting call."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.asked = 0
        self.done = 0
        self.stop = False
        # Set once, by the first waiting call; every later waiting call waits
        # only what is left of it, and nothing once it has passed.
        self.deadline: float | None = None


class Flusher:
    """One daemon thread a process, and the only writer: it writes at most
    one line for each tally once an interval, and sooner when asked (`ask`),
    up to SHUTDOWN_PASSES extra passes in the life of the process.

    Started once in the serving lifecycle of counting surfaces, never by a
    request. Fork is unsupported.
    """

    def __init__(
        self,
        tallies: Callable[[], Iterable[MinuteCounts | RunningTotals]],
        *,
        interval: float = INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        shutdown_passes: int = SHUTDOWN_PASSES,
    ) -> None:
        self.enabled = True
        self._tallies = tallies
        self._interval = interval
        self._clock = clock
        self._shutdown_passes = shutdown_passes
        self._lock = threading.Lock()
        self._started = False
        self._passes: _Passes | None = None
        self._thread: threading.Thread | None = None

    def _start_locked(self) -> None:
        self._passes = passes = _Passes()
        thread = threading.Thread(target=self._run, args=(passes,), name="minute-counts", daemon=True)
        self._thread = thread
        # Started in an empty context so nothing tied to a caller's context
        # is kept on a daemon thread that outlives it.
        try:
            contextvars.Context().run(thread.start)
        except Exception:
            self._thread = self._passes = None
            raise

    def start(self) -> None:
        if self._started or not self.enabled:
            return
        with self._lock:
            if self._started or not self.enabled:
                return
            self._started = True
            self._start_locked()

    def _run(self, passes: _Passes) -> None:
        next_due = self._clock() + self._interval
        while True:
            with passes.cond:
                while not passes.stop and passes.asked <= passes.done:
                    remaining = next_due - self._clock()
                    if remaining <= 0:
                        break
                    passes.cond.wait(remaining)
                if passes.stop:
                    return
                asked = passes.asked
            self.flush()
            finished = self._clock()
            with passes.cond:
                passes.done = asked
                passes.cond.notify_all()
            # Schedule the next ordinary pass INTERVAL_SECONDS after this one
            # finished so missed ticks never accumulate.
            next_due = finished + self._interval

    def flush(self) -> None:
        """One pass: at most one line per tally. The daemon's to call."""
        for counts in self._tallies():
            try:
                counts.flush()
            except Exception:  # noqa: BLE001, S110 - one tally's line never costs another's
                pass

    def ask(self, wait: float = 0.0) -> bool:
        """Have the daemon run a pass now, up to SHUTDOWN_PASSES times in the
        life of the process, and wait up to `wait` seconds for that pass.

        Returns True when the pass it asked for was made within the wait,
        which is not a promise its lines were written (an emit may have
        failed or been short). With no wait it only asks and returns False.
        A call after the shutdown pass budget is spent is answered False
        without a pass. The first waiting call sets one absolute deadline;
        every later waiting call waits only what is left of it, and nothing
        once it has passed.
        """
        passes, thread = self._passes, self._thread
        if passes is None or thread is None or not thread.is_alive():
            return False
        with passes.cond:
            if passes.asked >= self._shutdown_passes:
                return False
            passes.asked += 1
            asked = passes.asked
            passes.cond.notify_all()
            if wait <= 0:
                return False
            now = self._clock()
            if passes.deadline is None:
                passes.deadline = now + wait
            until = min(now + wait, passes.deadline)
            while passes.done < asked and not passes.stop:
                remaining = until - now
                if remaining <= 0:
                    return False
                if not passes.cond.wait(remaining):
                    return passes.done >= asked
                now = self._clock()
            return passes.done >= asked

    def stop(self, timeout: float = 5.0) -> None:
        """End the thread, for a test: a process just ends, its thread a daemon."""
        with self._lock:
            thread, passes = self._thread, self._passes
            self._thread = self._passes = None
            self._started = False
        if passes is not None:
            with passes.cond:
                passes.stop = True
                passes.cond.notify_all()
        if thread is not None:
            thread.join(timeout)


def size(value: int) -> str:
    if value <= 1:
        return "0" if value <= 0 else "1"
    return "s" if value < 1_000 else "m" if value < 100_000 else "l"


def field_class(sent: bool, value: Any) -> str:
    if not sent:
        return "-"
    if value is None:
        return "n"
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, int):
        return size(value)
    return "p"


def fields_of(model: Any, *, skip: Iterable[str] = ()) -> str:
    """One character for each of a pydantic model's fields, in its order."""
    skipped = frozenset(skip)
    sent = model.model_fields_set
    values = model.__dict__
    return "".join(
        field_class(name in sent, values.get(name))
        for name in type(model).model_fields if name not in skipped
    )


def _route(value: Any) -> str:
    if value is None:
        return "none"
    if type(value) is not str:
        return OTHER
    if value in ROUTES:
        return value
    if value == SELECT_ROUTE:
        return "select"
    family, dot, _role = value.partition(".")
    if family in ROUTE_FAMILIES:
        return family
    if value.startswith(PARTNER_PREFIX):
        if value.endswith(".top_level"):
            return "partner.top_level"
        return "partner.internal" if ".internal." in value else "partner"
    return OTHER


def older_settle_signature(body: Any, authorization: Any, *, success: bool) -> str:
    """A settle or a refund on the older wire (schemas.GatewaySettleRequest),
    as its handler has it once the authorization is read."""
    selected = getattr(body, "selected_endpoint", None) or getattr(body, "endpoint", None)
    endpoint = "none" if selected is None else "first" if selected == authorization.endpoint_id else "other"
    extra = getattr(body, "model_extra", None)
    return " ".join((
        "wire=older",
        "kind=" + ("settle" if success else "refund"),
        "again=" + ("1" if authorization.settled else "0"),
        "endpoint=" + endpoint,
        "route=" + _route(getattr(body, "route_type", None)),
        "fields=" + fields_of(body, skip=OLDER_SKIPPED),
        "extra=" + ("1" if extra else "0"),
    ))


def async_settle_signature(value: Any, *, kind: str, synchronous: bool) -> str:
    """A terminal on `async-v1` (async_settle_handler.Input), once its ticket
    has verified. `mode` is the header's: sync is the gateway's second try.
    Its handler does not read the row, and its snapshot lists its candidates
    by id, so which endpoint was authorized first is not known here: the
    signature says whether there was one candidate or several."""
    terminal = value.terminal
    return " ".join((
        "wire=async-v1",
        "kind=" + ("settle" if kind == "settle" else "refund"),
        "mode=" + ("sync" if synchronous else "async"),
        "candidates=" + ("1" if len(value.snapshot.candidates) == 1 else "s"),
        "route=" + _route(terminal.route_type),
        "stream=" + ("t" if terminal.streamed else "f"),
        "raw=" + fields_of(value.raw),
        "usage=" + fields_of(terminal.usage),
        "charge=" + size(int(terminal.charge_micro)),
        "observed=" + fields_of(value.observed),
    ))


def older_settle(body: Any, authorization: Any, *, success: bool) -> None:
    try:
        SETTLES.add(older_settle_signature(body, authorization, success=success))
    except Exception:  # noqa: BLE001, S110 - a count never fails a settle
        pass


def older_settle_not_admitted() -> None:
    """A settle the older wire answers 503 at its key's limit of settles in
    flight, before it is tried."""
    try:
        SETTLES.add(OLDER_NOT_ADMITTED)
    except Exception:  # noqa: BLE001, S110 - a count never fails a settle
        pass


def async_settle(value: Any, *, kind: str, synchronous: bool) -> None:
    try:
        SETTLES.add(async_settle_signature(value, kind=kind, synchronous=synchronous))
    except Exception:  # noqa: BLE001, S110 - a count never fails a settle
        pass


def heartbeat_accepted(*, leased: bool, replay: bool) -> None:
    """A heartbeat answered accepted: by the row, and by the lease's owner
    too when the stream is leased."""
    try:
        HEARTBEATS.add(("leased." if leased else "") + ("replay" if replay else "accepted"))
    except Exception:  # noqa: BLE001, S110 - a count never fails a heartbeat
        pass


def heartbeat_refused(reason: str, *, by: str) -> None:
    """A heartbeat refused: by Python (the route's checks and the row's
    transaction) or by the lease's owner."""
    try:
        owner = by == "owner"
        known = reason if reason in (OWNER_REASONS if owner else HEARTBEAT_REASONS) else OTHER
        HEARTBEATS.add("refused." + ("owner" if owner else "python") + "." + known)
    except Exception:  # noqa: BLE001, S110 - a count never fails a heartbeat
        pass


def heartbeat_owner_unavailable() -> None:
    """A leased heartbeat the row accepted and no owner answered: a 503."""
    try:
        HEARTBEATS.add("leased.owner_unavailable")
    except Exception:  # noqa: BLE001, S110 - a count never fails a heartbeat
        pass


def heartbeat_not_taken(why: str) -> None:
    """A heartbeat the route answered and never gave to the row's
    transaction: heartbeats are off (a 503, before the row is read), its
    start time is no time (a 400, after), or it is a leased stream's and has
    counts the lease's owner could not keep (a 400, after)."""
    try:
        HEARTBEATS.add("not_taken." + (why if why in HEARTBEAT_NOT_TAKEN else OTHER))
    except Exception:  # noqa: BLE001, S110 - a count never fails a heartbeat
        pass


class Compared:
    """A heartbeat while the owner's rules are compared with the row's, or, not
    `on`, one that nothing is counted of."""

    def __init__(self, *, on: bool = False) -> None:
        self._on = on
        self._lock = threading.Lock()
        self.end = ""
        self.held_back_hour: str | None = None

    def mark_held_back(self, admitted_hour: str) -> None:
        """Note that this heartbeat is of step 12's hundredth, carrying its
        stream's UTC admission hour ('YYYY-MM-DDTHH')."""
        with self._lock:
            self.held_back_hour = admitted_hour

    def came_to(self, word: str) -> int:
        """Count it by what it came to, and say how many of that word there are
        now. It comes to one thing, the first that is said: by the route when its
        caller has gone, or by the thread that still works for it. A word that is
        none of them is a failure to say it."""
        with self._lock:
            if self.end:
                return 0
            self.end = word if word in HEARTBEAT_RULE_ENDS else "failed"
            held_key = (
                f"{self.end}@{self.held_back_hour}"
                if self.held_back_hour is not None and self.end in HEARTBEAT_HELD_BACK_ENDS
                else None
            )
            return HEARTBEAT_RULES.add(self.end, held_back_key=held_key) if self._on else 0


@contextmanager
def heartbeat_compared(*, on: bool) -> Iterator[Compared]:
    """Count a heartbeat as it arrives, and as it ends: as `failed` if it was not
    said what it came to."""
    one = Compared(on=on)
    if on:
        HEARTBEAT_RULES.add("arrived")
    try:
        yield one
    finally:
        one.came_to("failed")


# Every name a tally can hold, as a validator made from what makes the names:
# the lists above, the wires' own schemas, and what each wire enforces before
# a settle is counted. A test holds each function to its tally's validator,
# and a line is written from nothing else (`line`).

# Integer intervals for the five size classes `size()` produces.
_INT_RANGES: tuple[tuple[str, int | None, int | None], ...] = (
    ("0", None, 0),
    ("1", 1, 1),
    ("s", 2, 999),
    ("m", 1_000, 99_999),
    ("l", 100_000, None),
)


def _iter_meta(meta: Iterable[Any]) -> Iterable[Any]:
    for item in meta:
        yield item
        nested = getattr(item, "metadata", None)
        if isinstance(nested, Iterable) and not isinstance(nested, (str, bytes)):
            yield from _iter_meta(nested)


def _int_classes(meta: Iterable[Any]) -> str:
    """Size classes an int field's ge/gt/le/lt bounds allow."""
    low: int | None = None
    high: int | None = None
    for item in _iter_meta(meta):
        ge = getattr(item, "ge", None)
        if isinstance(ge, (int, float)) and not isinstance(ge, bool) and math.isfinite(ge):
            bound = math.ceil(ge)
            low = bound if low is None else max(low, bound)
        gt = getattr(item, "gt", None)
        if isinstance(gt, (int, float)) and not isinstance(gt, bool) and math.isfinite(gt):
            bound = math.floor(gt) + 1
            low = bound if low is None else max(low, bound)
        le = getattr(item, "le", None)
        if isinstance(le, (int, float)) and not isinstance(le, bool) and math.isfinite(le):
            bound = math.floor(le)
            high = bound if high is None else min(high, bound)
        lt = getattr(item, "lt", None)
        if isinstance(lt, (int, float)) and not isinstance(lt, bool) and math.isfinite(lt):
            bound = math.ceil(lt) - 1
            high = bound if high is None else min(high, bound)
    if low is not None and high is not None and low > high:
        return ""
    return "".join(
        label for label, c_lo, c_hi in _INT_RANGES
        if (low is None or c_hi is None or low <= c_hi)
        and (high is None or c_lo is None or c_lo <= high)
    )


def _annotated_leaves(annotation: Any, meta: tuple[Any, ...] = ()) -> list[tuple[Any, tuple[Any, ...]]]:
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        args = typing.get_args(annotation)
        return _annotated_leaves(args[0], (*meta, *args[1:]))
    if origin in (typing.Union, types.UnionType):
        out: list[tuple[Any, tuple[Any, ...]]] = []
        for arg in typing.get_args(annotation):
            out.extend(_annotated_leaves(arg, meta))
        return out
    if origin is typing.Literal:
        return [(("literal", value), meta) for value in typing.get_args(annotation)]
    return [(annotation, meta)]


def _leaves(annotation: Any) -> set[Any]:
    """The plain types a field's annotation allows, a Literal's by its values."""
    return {leaf for leaf, _meta in _annotated_leaves(annotation)}


def _field_classes(field: Any) -> str:
    """The classes `field_class` can give one field of a pydantic model,
    narrowing bounded int fields by their ge/gt/le/lt schema bounds."""
    allowed: set[str] = set() if field.is_required() else {"-"}
    field_meta = tuple(getattr(field, "metadata", ()))
    for leaf, leaf_meta in _annotated_leaves(field.annotation, field_meta):
        if isinstance(leaf, tuple):
            allowed.add(field_class(True, leaf[1]))
        elif leaf is type(None):
            allowed.add("n")
        elif leaf is bool:
            allowed.update("tf")
        elif leaf is int:
            allowed.update(_int_classes(leaf_meta))
        elif leaf in (str, float, bytes) or typing.get_origin(leaf) in (list, dict, tuple, set, frozenset):
            allowed.add("p")
        else:
            # Any, a model, an enum: whatever a value of it may be.
            allowed.update("ntf01smlp")
    return "[" + "".join(sorted(allowed, key="-ntf01smlp".index)) + "]"


def fields_pattern(model: Any, *, skip: Iterable[str] = ()) -> str:
    """What `fields_of` can say of a model: one class a field, in its order."""
    skipped = frozenset(skip)
    return "".join(_field_classes(field) for name, field in model.model_fields.items() if name not in skipped)


def _words(words: Iterable[str]) -> str:
    return "(?:" + "|".join(sorted(re.escape(word) for word in words)) + ")"


def _pattern_check(pattern: re.Pattern[str]) -> Callable[[str], bool]:
    return lambda name: pattern.fullmatch(name) is not None


def settle_names() -> Callable[[str], bool]:
    """Whether a settle signature is one production could have produced,
    enforcing the schema patterns and the wire checks that run before a
    settle is counted (and nothing that only the later pricing check
    enforces)."""
    from trusted_router import billing_snapshot as billing
    from trusted_router.schemas import GatewaySettleRequest

    older_routes = _words((*ROUTES, *ROUTE_FAMILIES, *ROUTE_WORDS))
    older_re = re.compile(
        r"wire=older kind=(?:settle|refund) again=[01] endpoint=(first|other|none)"
        rf" route=({older_routes}) fields=({fields_pattern(GatewaySettleRequest, skip=OLDER_SKIPPED)}) extra=[01]"
    )
    async_re = re.compile(
        r"wire=async-v1 kind=(settle|refund) mode=(?:sync|async) candidates=[1s]"
        rf" route=({_words(ASYNC_ROUTES)}) stream=([tf]) raw={fields_pattern(billing.RawUsage)}"
        rf" usage=({fields_pattern(billing.NormalizedUsage)}) charge=([01sml])"
        rf" observed=({fields_pattern(billing.Eligibility)})"
    )
    fixed = frozenset({OTHER, OLDER_NOT_ADMITTED})

    older_fields = [name for name in GatewaySettleRequest.model_fields if name not in OLDER_SKIPPED]
    older_route_idx = older_fields.index("route_type")
    older_endpoint_idx = older_fields.index("endpoint")
    older_selected_endpoint_idx = older_fields.index("selected_endpoint")

    usage_fields = list(billing.NormalizedUsage.model_fields)
    u_uncached = usage_fields.index("uncached_input_tokens")
    u_total = usage_fields.index("total_prompt_tokens")
    u_output = usage_fields.index("output_tokens")
    u_cache_read = usage_fields.index("cache_read_tokens")
    u_cache_create = usage_fields.index("cache_creation_tokens")
    u_reasoning = usage_fields.index("reasoning_tokens")

    observed_fields = list(billing.Eligibility.model_fields)
    obs_route_idx = observed_fields.index("route_type")
    obs_stream_idx = observed_fields.index("streamed")
    default_obs_route = billing.Eligibility.model_fields["route_type"].default
    default_obs_stream = "t" if billing.Eligibility.model_fields["streamed"].default else "f"

    uint_ranges: dict[str, tuple[int, int]] = {
        "0": (0, 0),
        "1": (1, 1),
        "s": (2, 999),
        "m": (1_000, 99_999),
        "l": (100_000, billing.MAX_INT),
    }

    def allowed(name: str) -> bool:
        if name in fixed:
            return True
        older = older_re.fullmatch(name)
        if older is not None:
            endpoint, route, fields = older.groups()
            # route_type is None (absent or null) iff route is "none".
            if (route == "none") != (fields[older_route_idx] != "p"):
                return False
            # An endpoint other than "none" needs endpoint or selected_endpoint sent as a string.
            if (
                endpoint != "none"
                and fields[older_endpoint_idx] != "p"
                and fields[older_selected_endpoint_idx] != "p"
            ):
                return False
            # Producer evaluates `selected_endpoint or endpoint`: once endpoint
            # is sent as a string (even ""), the result is never None.
            if endpoint == "none" and fields[older_endpoint_idx] == "p":
                return False
            return True
        asynchronous = async_re.fullmatch(name)
        if asynchronous is None:
            return False
        kind, route, stream, usage, charge, observed = asynchronous.groups()
        if kind == "refund" and charge != "0":
            return False
        if route == "decide" and stream != "f":
            return False
        # NormalizedUsage.consistent: total_prompt = uncached + cache_read + cache_creation,
        # and reasoning <= output.
        u_lo, u_hi = uint_ranges[usage[u_uncached]]
        r_lo, r_hi = uint_ranges[usage[u_cache_read]]
        w_lo, w_hi = uint_ranges[usage[u_cache_create]]
        t_lo, t_hi = uint_ranges[usage[u_total]]
        if u_lo + r_lo + w_lo > t_hi or t_lo > u_hi + r_hi + w_hi:
            return False
        if uint_ranges[usage[u_reasoning]][0] > uint_ranges[usage[u_output]][1]:
            return False
        # async_settle_handler.verify binds observed.streamed and observed.route_type
        # to the ticket (and terminal), with omitted fields taking Eligibility defaults.
        obs_stream = observed[obs_stream_idx]
        if (default_obs_stream if obs_stream == "-" else obs_stream) != stream:
            return False
        if observed[obs_route_idx] == "-" and route != default_obs_route:
            return False
        return True

    return allowed


def heartbeat_names() -> Callable[[str], bool]:
    return _pattern_check(re.compile(
        OTHER + "|accepted|replay|leased\\.(?:accepted|replay|owner_unavailable)"
        + "|refused\\.python\\." + _words((OTHER, *HEARTBEAT_REASONS))
        + "|refused\\.owner\\." + _words((OTHER, *OWNER_REASONS))
        + "|not_taken\\." + _words((OTHER, *HEARTBEAT_NOT_TAKEN))
    ))


def leased_names() -> Callable[[str], bool]:
    return _pattern_check(re.compile(
        OTHER
        + "|settle(?:_already_decided)? wire=(?:async-v1|older) age=(?:live|expired|unknown)"
        + " seq=(?:0|1|2-9|10\\+|lease)"
        + "|authorize async=(?:ticket|ticket_ineligible|not_admitted|false_only|replay|no_header)"
    ))


def _once(make: Callable[[], Callable[[str], bool]]) -> Callable[[], Callable[[str], bool]]:
    """Whether a name is one its tally can hold, by a validator made once."""
    lock = threading.Lock()
    made: list[Callable[[str], bool]] = []

    def allowed() -> Callable[[str], bool]:
        if not made:
            with lock:
                if not made:
                    made.append(make())
        return made[0]
    return allowed


# Names this process's running totals, among those of the others.
PROCESS = secrets.token_hex(8)
HEARTBEAT_RULES = RunningTotals(
    "heartbeat_rules",
    held_back_keep_hours=HEARTBEAT_HELD_BACK_HOURS,
)
# services/leased_wire.py: the settles of a step's hundredth that this process
# wrote, by the hour in which each was admitted. A size's gate takes a
# process's last line before the size's end (scripts/fastpath/close_off.py),
# which a minute's count that is carried from one line to the next cannot
# give, and of it the hours that began after the size did: a settle that was
# admitted then is in a window of the size's. There is a name for each step's
# hour: two days of step 8's, and while step 15 or 17 has a share too, a day and a
# half of two steps or a day of all three, which is more than a size lasts. 72 are
# as many as a line under LINE_BYTES has room for.
HELD_BACK_NAMES = 48
HELD_BACK_NAMES_OF_MORE = 72
HELD_BACK = RunningTotals("settle_held_back", keep=HELD_BACK_NAMES)


def start_held_back(settings: Settings) -> None:
    """As a router or the settle drain's worker starts: one that can hold a settle
    back writes the line from its first minute, since a size's gate reads the
    last of a process's lines before the size's end."""
    HELD_BACK.on = settings.fastpath_marked_settles
    HELD_BACK.keep = (
        HELD_BACK_NAMES_OF_MORE
        if settings.fastpath_not_streaming_percent or settings.fastpath_messages_percent
        else HELD_BACK_NAMES
    )


ALL: tuple[MinuteCounts, ...] = ()
FLUSHER = Flusher(lambda: (*ALL, HEARTBEAT_RULES, HELD_BACK))
SETTLES = MinuteCounts("settle_shapes", names=_once(settle_names))
HEARTBEATS = MinuteCounts("heartbeat_verdicts", names=_once(heartbeat_names))
# services/leased_wire.py: a leased settle's wire, and its authorize's ticket.
LEASED = MinuteCounts("leased_wire", names=_once(leased_names))
ALL = (SETTLES, HEARTBEATS, LEASED)


def start() -> None:
    """Build the three validators, duplicate descriptor 2, and start the
    daemon writer, in that order.

    Never raises: a failure in any of the three steps leaves counting on in
    memory, bounded and unwritten, and serving untouched. A second call does
    nothing. Does nothing when FLUSHER.enabled is false.
    """
    if not FLUSHER.enabled or FLUSHER._started:
        return
    with FLUSHER._lock:
        if not FLUSHER.enabled or FLUSHER._started:
            return
        FLUSHER._started = True
        try:
            for counts in ALL:
                if counts.names is not None:
                    counts.names()
            OUT.open()
            FLUSHER._start_locked()
        except Exception:  # noqa: BLE001, S110 - startup failure leaves serving untouched
            FLUSHER._thread = FLUSHER._passes = None
            try:
                OUT.close()
            except OSError:
                pass


def ask_for_lines() -> None:
    """Have the flusher run a pass now, and wait for nothing: the start of
    the server's shutdown, on the thread that still answers requests in
    flight."""
    FLUSHER.ask()


def last_lines() -> None:
    """Have the flusher run a pass now, and wait SHUTDOWN_SECONDS at most
    after a completed server drain. Nothing is written on this thread."""
    HEARTBEAT_RULES.last = HELD_BACK.last = True
    FLUSHER.ask(SHUTDOWN_SECONDS)
