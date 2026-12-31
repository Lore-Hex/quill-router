"""Reads what closes off a counted day, or a size of a step, out of lines taken
from the logs and answers taken from the store and the monitor
(docs/design/fast-admission-terminals.md, section 8, step 7 and section 8.1;
docs/runbooks/fastpath-deploy.md, "Closing off a day, or a size").

    close_off.py age --end E [--project P] [--region R] FILE
    close_off.py waiting FIRST LAST
    close_off.py windows --from S --through R (--day-end E | --of N | --size-end E [--may-be-empty]) [--too-large N] FILE
    close_off.py held-back [--not-streaming | --messages] --from S --to E [--short N] [--need N] FILE
    close_off.py heartbeat-apart --start S --end E --comparison FILE --apart FILE [--auths FILE ...] [--winners FILE ...]

`age` reads Cloud Monitoring's answer for the `oldest_unacked_message_age` of
the auditor's subscription in the given project (production by default) and
region (us-central1 by default), and passes when a sample taken at some time T
after E is less than the time from E to T, to the fraction: the auditor has by
then taken everything that the settle log had at E. Each region with nodes has a
settle log of its own, and is read by itself.

`waiting` reads two answers of the close-off's read of the store, as gcloud
printed them with `--format=json`: the first one that was whole with no
`undecided` row, and the last. It passes when neither has a row that says
`undecided`, and no pack that waited in the first waits in the last. It prints
counts, and no id.

`windows` reads the record comparer's lines, one for each ten minutes of
settles, each with the time of its log entry before a tab:

    gcloud logging read ... --format='value(timestamp,jsonPayload.MESSAGE)'

S is the start of a window. Every window from it to the one R is in counts.
Each counts once, by the last of its lines that say `complete=true`, and one
with no such line is missing. What is wrong is summed over them all, and of
each window the worst that any of its lines shows for certain is what counts:
a later line takes nothing back. A line is of a read that the comparer could
make: ten minutes after its window's end, and not before. A day
(`--day-end`) is 24 hours from S to E, both the start of a window; what there
is of it, the settles compared and those timed, is of its own windows alone,
and it has a thousand compared. A size (`--of N`, the marked rows that the
auditor wrote in it) has as many compared as were written and the ten of the
hundredth beside them, and no more than a hundredth of N late. A record that
Python sent short was not compared, and there may be none but those that a
service named as too large: `--too-large` says how many were. Without a full
record that was timed in it there is nothing to take the hundredth of, which is a
fault. `--may-be-empty`, with `--size-end` alone, is for the time between two
sizes, which is asked for no number: there it is none, unless one was late.

`held-back` reads the lines of the routers' `settle_held_back` totals. A
process writes its totals whole each minute, by the hour in which each settle's
request was admitted. Of each process the last line before E is taken, and of
that the hours that began ten minutes or more after S: the lease let such a
settle win after it admitted the request, so it is in a window of the size's,
though a router's clock be minutes off. With every line there the sum is no
more than were held back in the size. Each process that reports in the window
must report at least once every ten minutes (comparison_day.SILENT) until it
ends cleanly with last=1 or the window ends, and the window itself may have no
ten-minute span with no process reporting. A record that Python sent short was not
compared, and no line says whose it was, a held-back settle's or another's:
`--short` is how many Python sent short (the `python_short` that `windows`
prints), each is taken off, and what is left is the least that were held back
and compared, and no count of them. Left at 0, it takes none off. A read
that lost
a line can have lost the one that shows a process's total to have fallen,
which refuses the read: the runbook runs this only after a read that is whole.
Each name says its step: the hundredth of step 8 is of streams, and with
`--not-streaming` step 17's is taken, of the requests that do not stream
(docs/design/fast-admission-not-streaming.md), and with `--messages` step 15's, of
those of /v1/messages (docs/design/fast-admission-messages.md). No two are summed.

An input that is not whole, or says what cannot be, refuses the read (exit 2):
nothing is summed around it. Exit 1 is a read that was made and does not pass;
0 is one that does.

`heartbeat-apart` checks step 12's gate for streams counted apart by
`comparison_day.py --of heartbeat --apart` (no_verdict, decided, other_sequence,
not_asked): each authorization must end in its lease's books within 15 minutes
of its hold's end of life (a finished winner in `tr_lease_winners`), or with no
winner as released from an auditor-closed lease between 2 hours 21 minutes and
2 hours 31 minutes past its lease's expiry (`MaxLife + Grace` to
`MaxLife + Grace + DrainOverdue`). It reads batched gcloud
`--format=json` answers for the authorizations and their leases' winners,
refuses incomplete or contradictory answers (exit 2), and prints counts with no
ids.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import re
import sys
from bisect import bisect_left
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from comparison_day import (
        BOUNDARY_PRECISION_ERROR,
        SILENT,
        parse_boundary_utc,
        parse_rfc3339,
    )
    from comparison_day import gap_faults as _report_gap_faults
else:
    try:
        from scripts.fastpath.comparison_day import (
            BOUNDARY_PRECISION_ERROR,
            SILENT,
            parse_boundary_utc,
            parse_rfc3339,
        )
        from scripts.fastpath.comparison_day import gap_faults as _report_gap_faults
    except ImportError:  # pragma: no cover - direct script or spec_from_file_location
        _sibling_dir = str(Path(__file__).resolve().parent)
        if _sibling_dir not in sys.path:
            sys.path.insert(0, _sibling_dir)
        from comparison_day import (
            BOUNDARY_PRECISION_ERROR,
            SILENT,
            parse_boundary_utc,
            parse_rfc3339,
        )
        from comparison_day import gap_faults as _report_gap_faults

WINDOW_SECONDS = 600
# fastpath/internal/service/service.go, Compare: the comparer reads a window
# this long after its end, and not before.
COMPARE_DELAY_SECONDS = 600
WINDOW_MARK = "fastpath record compare: window_start="
# fastpath/internal/auditor/compare.go, CompareSummaryLine: its fields, in order.
COUNTS = (
    "settles", "compared", "equal", "differing", "diff_fields", "harmless", "harmless_names",
    "record_missing", "row_missing", "short", "reaps", "refunds", "releases", "timed", "untimed",
    "over_30s", "over_2m", "p99_ms", "max_ms", "short_timed", "short_over_30s", "short_load", "untold",
)  # fmt: skip
WORDS = ("diff_fields", "harmless_names")
INSTANT = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
WINDOW_LINE = re.compile(
    rf"fastpath record compare: window_start=(?P<window_start>{INSTANT}) window_end=(?P<window_end>{INSTANT}) "
    + " ".join(rf"{name}=(?P<{name}>\S+)" if name in WORDS else rf"{name}=(?P<{name}>0|[1-9][0-9]*)" for name in COUNTS)
    + r" complete=(?P<complete>true|false)"
)
ENTRY_TIME = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?Z")
# fastpath/internal/auditor/compare.go, timingHist.p99Ms: upper endpoints of
# buckets 0..702 in ms. Bucket 703 (> 3,600,000 ms) returns max_ms, and any
# other bucket returns min(upper, max_ms), so p99_ms < max_ms is always one of
# these values.
P99_BUCKET_UPPERS: tuple[int, ...] = (
    0,
    *range(10, 1_001, 10),
    *range(1_100, 10_001, 100),
    *range(11_000, 180_001, 1_000),
    *range(190_000, 3_600_001, 10_000),
)
_P99_BUCKET_SET = frozenset(P99_BUCKET_UPPERS)
# Fields that cannot change between two complete readings of one window:
# - settles, reaps, refunds, releases, timed, untimed, over_30s, over_2m,
#   p99_ms, max_ms come only from tr_lease_winners (compare.go, settlesOf and
#   time). Each pack is inserted once (store/commit.go), work_done_at is set
#   once under work_done_at IS NULL (store/close.go), DonePacks is a strong
#   read after a ten-minute delay (store/compare.go, service.go), and tr_lease
#   keeps packs for seven days after retire_at (fastpath.sql).
# - short, short_load, short_timed, short_over_30s come only from that pack
#   and tr_lease_record (compare_record.go, readFullRecord; compare.go, count).
#   Pending.Do writes tr_lease_record before MarkPackDone sets work_done_at
#   (pending.go), the body is pinned to the pack's SHA-256 digest, and
#   tr_lease_record keeps a row for 30 days (fastpath.sql). That is longer than
#   its pack, unless something kept the lease from being retired for weeks: a
#   record that a pack waits for, for which pending_work_overdue is raised each
#   hour, or an authorization that stays open.
# Fields that may differ between complete readings of one window:
# - compared, equal, harmless, harmless_names, differing, diff_fields,
#   row_missing come from Python's mutable tables (tr_gateway_authorization,
#   tr_reservation, tr_generation), which may finish settling between reads.
# - record_missing may drop if a missing record is repaired; ANY_LINE still
#   records any nonzero reading in explain.
# - untold depends on the comparer node's per-30-second alert rate limit
#   across windows (compare.go, alert).
WINDOW_IMMUTABLE = (
    "settles", "reaps", "refunds", "releases",
    "timed", "untimed", "over_30s", "over_2m", "p99_ms", "max_ms",
    "short", "short_load", "short_timed", "short_over_30s",
)
WINDOW_INCOMPLETE_MONOTONIC = tuple(name for name in WINDOW_IMMUTABLE if name != "p99_ms")
# What a reading says of the settles that it timed, and of no other table.
WINDOW_TIMES = ("timed", "untimed", "over_30s", "over_2m", "p99_ms", "max_ms")
# A count that is a part of another, in every line.
PARTS = (
    ("short_load", "short"), ("short_timed", "short"), ("short_timed", "timed"),
    ("short_over_30s", "short_timed"), ("short_over_30s", "over_30s"),
    ("over_2m", "over_30s"), ("over_30s", "timed"), ("p99_ms", "max_ms"),
)  # fmt: skip
# What is wrong, wherever in the windows that count it is.
WRONG = ("differing", "record_missing", "row_missing", "untimed", "over_2m")
# A difference that any of a window's lines has is one to explain, though a
# later line has it no more.
ANY_LINE = ("differing", "record_missing", "row_missing")
# fastpath/internal/auditor/compare_record.go, HarmlessGenerationTime: the one
# harmless difference compareWindow.run writes in harmless_names.
HARMLESS_NAME = "generation_created_at"
# fastpath/internal/auditor/compare_record.go: fixed field names formatted by
# compare.go, formatCounts (lowercase dotted identifiers, never "none").
DIFF_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")

HELD_BACK_MARK = "metric=settle_held_back"
# src/trusted_router/services/shape_counts.py, RunningTotals.flush.
HELD_BACK_LINE = re.compile(
    r"INFO trusted_router\.services\.shape_counts metric=settle_held_back process=(?P<process>[0-9a-f]{16}) "
    r"last=(?P<last>[01]) at_ms=(?P<at_ms>0|[1-9][0-9]{0,14}) totals=(?P<totals>\{.*\})"
)
# src/trusted_router/services/leased_wire.py, settled: the step and the hour of admission.
HELD_BACK_NAME = re.compile(r"(step=(?:8|15|17)) admitted=([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2})")
HELD_BACK_STEP = "step=8"
HELD_BACK_MESSAGES_STEP = "step=15"
HELD_BACK_NOT_STREAMING_STEP = "step=17"
# src/trusted_router/services/shape_counts.py, HELD_BACK_NAMES: how many names a
# process keeps, and HELD_BACK_NAMES_OF_MORE, while step 15 or 17 has a share too.
HELD_BACK_KEEP = 48
HELD_BACK_KEEP_OF_MORE = 72
# How far a router's clock may be from the store's, and more.
CLOCK_SECONDS = 600
# Section 8.1: what a gate's day compared, and what a size's hundredth did.
DAY_NEED = 1000
HELD_BACK_NEED = 10
# Cloud Monitoring: a whole answer says nothing under these.
NOT_WHOLE = ("nextPageToken", "executionErrors", "unreachable")
# What each of them is in an answer that is whole and has it all the same: empty, and of its kind.
NOT_WHOLE_EMPTY: tuple[Any, ...] = ("", [], [])
# The members of a time series of an answer.
SERIES_MEMBERS = frozenset({"metric", "metricKind", "points", "resource", "valueType"})
AGE_METRIC = "pubsub.googleapis.com/subscription/oldest_unacked_message_age"
# What Cloud Monitoring says the values of that metric's answer are: seconds.
# An answer of series whose units differ, or that have none, says another.
AGE_UNIT = "s"
# docs/runbooks/fastpath-deploy.md: production project in the monitoring URL.
AGE_PROJECT = "quill-cloud-proxy"
# The first region, whose auditor's subscription has no region in its name
# (fastpath/internal/settlelog/settlelog.go, Names).
AGE_REGION = "us-central1"
# The close-off's read of the store: its columns, their Spanner type codes, and
# what a row says (docs/runbooks/fastpath-deploy.md, step 2).
READ_COLUMNS = (
    ("what", "STRING"),
    ("workspace_id", "STRING"),
    ("lease_id", "STRING"),
    ("authorization_id", "STRING"),
    ("commit_version", "INT64"),
)
READ_FIELDS = tuple(name for name, _ in READ_COLUMNS)
READ_KINDS = ("undecided", "waiting")
_CANONICAL_INT64 = re.compile(r"0|[1-9][0-9]{0,18}")
# docs/design/fast-admission-terminals.md, section 8, step 12:
# winner within hold end_of_life + 15 minutes; winnerless auditor release
# between expiry + MaxLife (2h20m) + Grace (1m) = 2h21m and
# expiry + MaxLife + Grace + DrainOverdue (10m) = 2h31m
# (fastpath/internal/service/service.go:207-208,528-532, store/lease.go:393-394,
# store/close.go:49-54, auditor/runtime.go:844-859).
APART_WINNER_ALLOWANCE_SECONDS = 900
APART_MAX_LIFE_SECONDS = 2 * 3600 + 20 * 60
APART_STREAM_REAP_AFTER_ADMISSION_SECONDS = 2 * 3600
APART_FIRST_HEARTBEAT_SECONDS = 10
APART_GRACE_SECONDS = 60
APART_SKEW_SECONDS = 2
APART_PUBLISH_DEADLINE_SECONDS = 5
APART_FENCE_SECONDS = APART_SKEW_SECONDS + APART_PUBLISH_DEADLINE_SECONDS
APART_CLOSED_MIN_SECONDS = APART_MAX_LIFE_SECONDS + APART_GRACE_SECONDS
APART_CLOSED_ALLOWANCE_SECONDS = APART_CLOSED_MIN_SECONDS + 10 * 60
APART_WINNER_KINDS = frozenset({"settle", "refund", "reap", "release"})
APART_DRAIN_WINNER_KINDS = frozenset({"settle", "refund", "reap"})
APART_LEASE_STATES = frozenset({"open", "draining", "closed"})
_APART_STATE_ORDER = {"open": 0, "draining": 1, "closed": 2}
APART_CLOSE_KINDS = frozenset({"auditor", "operator"})
APART_LEASE_MARKS = frozenset({"settle", "settle,hb"})
APART_AUTH_COLUMNS = (
    ("authorization_id", "STRING"),
    ("workspace_id", "STRING"),
    ("key_hash", "STRING"),
    ("reservation_id", "STRING"),
    ("estimated_microdollars", "INT64"),
    ("idempotency_fingerprint", "STRING"),
    ("idempotency_key", "STRING"),
    ("lease_mark", "STRING"),
    ("payload_lease_mark", "STRING"),
    ("lease_id", "STRING"),
    ("fastpath_envelope", "STRING"),
    ("fastpath_end_of_life", "STRING"),
    ("state", "STRING"),
    ("close_kind", "STRING"),
    ("expiry", "TIMESTAMP"),
    ("closed_at", "TIMESTAMP"),
    ("lease_commit_version", "INT64"),
)
APART_WINNER_COLUMNS = (
    ("row_kind", "STRING"),
    ("workspace_id", "STRING"),
    ("lease_id", "STRING"),
    ("state", "STRING"),
    ("close_kind", "STRING"),
    ("expiry", "TIMESTAMP"),
    ("closed_at", "TIMESTAMP"),
    ("lease_commit_version", "INT64"),
    ("holds_listed_seq", "INT64"),
    ("boundary_seq", "INT64"),
    ("gap_seq", "INT64"),
    ("pack_count", "INT64"),
    ("hold_count", "INT64"),
    ("drain_auth_count", "INT64"),
    ("commit_version", "INT64"),
    ("winner_count", "INT64"),
    ("pack", "BYTES"),
    ("work_done_at", "TIMESTAMP"),
    ("authorization_id", "STRING"),
    ("record_id", "STRING"),
    ("charge", "INT64"),
    ("estimate", "INT64"),
    ("door_raise", "INT64"),
    ("record_digest", "BYTES"),
    ("money", "BYTES"),
    ("snapshot_owner_seq", "INT64"),
    ("cause", "STRING"),
)
_ENVELOPE_KEYS = ("a", "w", "l", "o", "e", "s", "eol", "r")
_ENVELOPE_REQUIRED = frozenset({"a", "w", "l", "o", "e", "s", "eol"})
_ENVELOPE_ALLOWED = _ENVELOPE_REQUIRED | {"r"}
_ADMISSION_HEX = re.compile(r"[0-9a-f]{64}")
_DRAIN_SETTLE_ID = re.compile(r"settle-[0-9a-f]{32}")
_DRAIN_REFUND_ID = re.compile(r"refund-[0-9a-f]{32}")
_DRAIN_TERMINAL_CAUSES = frozenset({"unreachable", "budget", "past_cutoff"})
_STD_B64 = re.compile(r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)?")
_PACK_KEYS = ("v", "winners")
_WINNER_KEYS = ("a", "kind", "charge", "from_drain", "record_id", "work")
_WORK_KEYS = (
    "v", "est", "digest", "boot", "snap", "money", "cause",
    "counts", "endpoint", "gseq", "usage", "hash", "basis", "origin", "began", "acked",
)
_AUDITOR_WORK_KEYS = frozenset({
    "v", "est", "digest", "boot", "snap", "money", "cause",
    "counts", "endpoint", "origin", "began", "acked",
})
_VALID_ORIGIN = re.compile(r"[a-z0-9_]{1,32}")
_HEARTBEAT_WORK_KEYS = ("counts", "endpoint", "gseq", "usage", "hash", "basis")
_COUNTS_KEYS = frozenset({
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "input_tokens",
    "output_tokens",
    "price_tier_input_tokens",
    "reasoning_tokens",
})
_MAX_ENDPOINT_RUNES = 128
_MAX_ENDPOINT_BYTES = _MAX_ENDPOINT_RUNES * 4
_GO_WHITESPACE = frozenset({
    "\t", "\n", "\v", "\f", "\r", " ", "\u0085", "\u00a0", "\u1680",
    *(chr(cp) for cp in range(0x2000, 0x200B)),
    "\u2028", "\u2029", "\u202f", "\u205f", "\u3000",
})
_JSON_WS = b" \t\r\n"
_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")
_JSON_ESCAPES = frozenset(b'"\\/bfnrt')
_CANONICAL_UINT63_BYTES = re.compile(rb"0|[1-9][0-9]{0,18}")
_ROW_EOL = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{6}))?(Z|([+-])(\d{2}):(\d{2})(?::(\d{2}))?)$"
)
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_GO_ZERO_TIME = dt.datetime(1, 1, 1, tzinfo=dt.UTC)


class Refused(Exception):
    """The lines cannot be read as what they are said to be."""


def instant(text: str) -> dt.datetime:
    if not re.fullmatch(INSTANT, text):
        raise Refused(f"not a time as 2026-01-02T03:04:05Z: {text!r}")
    try:
        return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    except ValueError as exc:
        raise Refused(f"not a time: {text!r}") from exc


def _stamp(when: dt.datetime) -> str:
    if when.microsecond:
        fraction = f".{when.microsecond:06d}".rstrip("0")
        return f"{when:%Y-%m-%dT%H:%M:%S}{fraction}Z"
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise Refused("a JSON object that names a member twice")
    return dict(pairs)


def _json(text: str, what: str) -> Any:
    """JSON in which no object names a member twice: a reader that took the
    last of two would pass over the first."""
    try:
        return json.loads(text, object_pairs_hook=_members)
    except ValueError as exc:
        raise Refused(f"{what}: not JSON") from exc


def _entry(entry: str, number: int) -> str:
    """A log entry's time as text that sorts by time: a fraction of any length
    is filled to nine digits."""
    found = ENTRY_TIME.fullmatch(entry)
    if not found:
        raise Refused(f"line {number}: no time of its log entry before a tab")
    instant(found[1] + "Z")
    return f"{found[1]}.{found[2] or '':0<9}"


def window_of(when: dt.datetime) -> dt.datetime:
    """The start of the ten minutes that an instant is in."""
    seconds = (when - _EPOCH) // dt.timedelta(seconds=1)
    return _EPOCH + dt.timedelta(seconds=seconds - seconds % WINDOW_SECONDS)


def read_windows(lines: Iterable[str]) -> dict[dt.datetime, list[tuple[str, dict[str, Any]]]]:
    """Each window's lines, as (the time of the log entry, the line's fields)."""
    windows: dict[dt.datetime, list[tuple[str, dict[str, Any]]]] = {}
    for number, raw in enumerate(lines, 1):
        line = raw.rstrip("\n")
        if WINDOW_MARK not in line:
            continue
        entry, tab, message = line.partition("\t")
        if not tab:
            raise Refused(f"line {number}: no time of its log entry before a tab")
        at = _entry(entry, number)
        found = WINDOW_LINE.search(message)
        if not found or found.end() != len(message) or message.count(WINDOW_MARK) != 1:
            raise Refused(f"line {number}: not one whole window line")
        fields: dict[str, Any] = {
            name: found[name] if name in WORDS else int(found[name]) for name in COUNTS
        }
        fields["complete"] = found["complete"] == "true"
        start, end = instant(found["window_start"]), instant(found["window_end"])
        if window_of(start) != start or (end - start).total_seconds() != WINDOW_SECONDS:
            raise Refused(f"line {number}: not a window of ten minutes from a tenth minute")
        if instant(at[:19] + "Z") < end + dt.timedelta(seconds=COMPARE_DELAY_SECONDS):
            raise Refused(f"line {number}: written before its window could be read")
        # Relations held by fastpath/internal/auditor/compare.go on every line,
        # complete or incomplete:
        # 1. settlesOf and time: timed + untimed == settles.
        # 2. count: compared == equal + harmless + differing, and
        #    compared + record_missing + row_missing + short <= settles (== when complete).
        # 3. count and time subsets (PARTS): short_load <= short, short_timed <= short,
        #    short_timed <= timed, short_over_30s <= short_timed,
        #    short_over_30s <= over_30s, over_2m <= over_30s <= timed, p99_ms <= max_ms.
        # 4. count and time complements: short - short_timed <= untimed (untimed shorts
        #    are untimed), and over_30s - short_over_30s <= timed - short_timed
        #    (equivalently short_timed - short_over_30s <= timed - over_30s).
        # 5. timingHist and roundedUpMs (lateWarn = 30s, latePage = 2m,
        #    target = (timed * 99 + 99) // 100):
        #    timed == 0 implies max_ms == 0;
        #    over_30s > 0 implies max_ms >= 30_000 and max_ms > 30_000 implies over_30s > 0
        #    (max_ms == 30_000 can come from 29.999s < lag < 30s rounded up);
        #    over_2m > 0 iff max_ms > 120_000 (strict lag > 2m);
        #    for timed > 0, target == timed implies p99_ms == max_ms,
        #    timed - over_30s < target implies p99_ms >= 30_000,
        #    p99_ms > 30_000 implies timed - over_30s < target, and
        #    p99_ms > 120_000 iff timed - over_2m < target.
        # 6. alert: untold <= over_2m + differing + record_missing + row_missing.
        # 7. run, formatCounts and count: harmless_names is "none" when harmless == 0
        #    and "generation_created_at=<harmless>" otherwise; diff_fields is "none" or
        #    strictly sorted unique name=count entries (count >= 1), each count <=
        #    differing + record_missing + row_missing, and their sum >= differing.
        if fields["timed"] + fields["untimed"] != fields["settles"]:
            raise Refused(f"line {number}: timed and untimed are not its settles")
        if fields["compared"] != fields["equal"] + fields["harmless"] + fields["differing"]:
            raise Refused(f"line {number}: compared is not equal, harmless and differing")
        counted = fields["compared"] + fields["record_missing"] + fields["row_missing"] + fields["short"]
        if counted > fields["settles"] or (fields["complete"] and counted != fields["settles"]):
            raise Refused(f"line {number}: counts do not add up to settles")
        for part, whole in PARTS:
            if fields[part] > fields[whole]:
                raise Refused(f"line {number}: more {part} than {whole}")
        if fields["short"] - fields["short_timed"] > fields["untimed"]:
            raise Refused(f"line {number}: more untimed short settles than untimed settles")
        if fields["over_30s"] - fields["short_over_30s"] > fields["timed"] - fields["short_timed"]:
            raise Refused(f"line {number}: more full late settles than full timed settles")
        timed, over_30s, over_2m = fields["timed"], fields["over_30s"], fields["over_2m"]
        p99_ms, max_ms = fields["p99_ms"], fields["max_ms"]
        if timed == 0 and max_ms != 0:
            raise Refused(f"line {number}: a timing maximum with no timed settle")
        if (over_30s > 0 and max_ms < 30_000) or (max_ms > 30_000 and over_30s == 0):
            raise Refused(f"line {number}: over_30s and max_ms contradict each other")
        if (over_2m > 0) != (max_ms > 120_000):
            raise Refused(f"line {number}: over_2m and max_ms contradict each other")
        if timed > 0:
            if p99_ms < max_ms and p99_ms not in _P99_BUCKET_SET:
                raise Refused(f"line {number}: p99_ms is not a histogram bucket endpoint")
            target = (timed * 99 + 99) // 100
            if target == timed and p99_ms != max_ms:
                raise Refused(f"line {number}: p99_ms must equal max_ms when timed is under 100")
            if (timed - over_30s < target and p99_ms < 30_000) or (p99_ms > 30_000 and timed - over_30s >= target):
                raise Refused(f"line {number}: p99_ms and over_30s contradict each other")
            if (p99_ms > 120_000) != (timed - over_2m < target):
                raise Refused(f"line {number}: p99_ms and over_2m contradict each other")
        affected = fields["differing"] + fields["record_missing"] + fields["row_missing"]
        if fields["untold"] > over_2m + affected:
            raise Refused(f"line {number}: more untold alerts than alertable settles")
        expected_harmless = f"{HARMLESS_NAME}={fields['harmless']}" if fields["harmless"] else "none"
        if fields["harmless_names"] != expected_harmless:
            raise Refused(f"line {number}: harmless_names does not match harmless")
        diff_total = 0
        if fields["diff_fields"] != "none":
            prev_name = ""
            for entry_part in fields["diff_fields"].split(","):
                name, eq, raw_count = entry_part.partition("=")
                if (
                    not eq
                    or name == "none"
                    or not DIFF_FIELD_NAME.fullmatch(name)
                    or not re.fullmatch(r"[1-9][0-9]*", raw_count)
                    or name <= prev_name
                ):
                    raise Refused(f"line {number}: malformed diff_fields")
                count = int(raw_count)
                if count > affected:
                    raise Refused(f"line {number}: diff_fields count exceeds differing and missing settles")
                diff_total += count
                prev_name = name
        if diff_total < fields["differing"]:
            raise Refused(f"line {number}: diff_fields has fewer entries than differing settles")
        # The entry's time orders a window's lines. The same line read twice is
        # one, and two of one time that differ have no order.
        lines_of = windows.setdefault(start, [])
        same = [other for when, other in lines_of if when == at]
        if any(other != fields for other in same):
            raise Refused(f"line {number}: two lines of one window and one time that differ")
        if not same:
            lines_of.append((at, fields))
    for window_start, lines_of in windows.items():
        _check_window_lines(window_start, lines_of)
    return windows


def _check_window_lines(window_start: dt.datetime, lines: Sequence[tuple[str, dict[str, Any]]]) -> None:
    """Hold every reading of one window to its immutable pack and short counts."""
    complete = [fields for _, fields in lines if fields["complete"]]
    # The packs of a window are read in one order (store/compare.go, DonePacks),
    # so two readings that stopped at as many settles timed the same ones.
    stopped: dict[int, dict[str, Any]] = {}
    for _, inc in lines:
        if inc["complete"]:
            continue
        same = stopped.setdefault(inc["settles"], inc)
        for name in WINDOW_TIMES:
            if inc[name] != same[name]:
                raise Refused(
                    f"window {_stamp(window_start)}: incomplete lines of {inc['settles']} settles disagree on {name}"
                )
    if not complete:
        return
    first = complete[0]
    stamp = _stamp(window_start)
    for other in complete[1:]:
        for name in WINDOW_IMMUTABLE:
            if other[name] != first[name]:
                raise Refused(f"window {stamp}: complete lines disagree on {name}")
    # An incomplete reading stops partway through DonePacks (for pack counts)
    # and partway through compare/count (for short counts), so every disjoint
    # count it saw is at most the complete reading's.
    full_timed = first["timed"]
    full_target = (full_timed * 99 + 99) // 100 if full_timed else 0
    full_bucket = bisect_left(P99_BUCKET_UPPERS, first["p99_ms"])
    for _, inc in lines:
        if inc["complete"]:
            continue
        for name in WINDOW_INCOMPLETE_MONOTONIC:
            if inc[name] > first[name]:
                raise Refused(f"window {stamp}: incomplete line exceeds complete line on {name}")
        if inc["timed"] - inc["over_30s"] > full_timed - first["over_30s"]:
            raise Refused(f"window {stamp}: incomplete line has more on-time settles than complete line")
        if inc["over_30s"] - inc["over_2m"] > first["over_30s"] - first["over_2m"]:
            raise Refused(f"window {stamp}: incomplete line has more 30s-to-2m settles than complete line")
        if inc["short"] - inc["short_load"] > first["short"] - first["short_load"]:
            raise Refused(f"window {stamp}: incomplete line has more Python short settles than complete line")
        if inc["short"] - inc["short_timed"] > first["short"] - first["short_timed"]:
            raise Refused(f"window {stamp}: incomplete line has more untimed short settles than complete line")
        if inc["short_timed"] - inc["short_over_30s"] > first["short_timed"] - first["short_over_30s"]:
            raise Refused(f"window {stamp}: incomplete line has more on-time short settles than complete line")
        if inc["compared"] + inc["row_missing"] > first["settles"] - first["short"]:
            raise Refused(f"window {stamp}: incomplete line has more full settles than complete line allows")
        # A reading that has seen as many late settles as the window has, has
        # seen them all, and the slowest of the window is one of them.
        if inc["over_30s"] == first["over_30s"] > 0 and inc["max_ms"] != first["max_ms"]:
            raise Refused(f"window {stamp}: incomplete line with every late settle disagrees on max_ms")
        inc_timed = inc["timed"]
        if inc_timed == full_timed:
            for name in ("over_30s", "over_2m", "p99_ms", "max_ms"):
                if inc[name] != first[name]:
                    raise Refused(f"window {stamp}: incomplete line with all timed settles disagrees on {name}")
        elif inc_timed > 0:
            inc_target = (inc_timed * 99 + 99) // 100
            inc_bucket = bisect_left(P99_BUCKET_UPPERS, inc["p99_ms"])
            if inc_bucket > full_bucket and inc_timed - inc_target + 1 > full_timed - full_target:
                raise Refused(f"window {stamp}: incomplete line p99_ms exceeds what complete line allows")
            if inc_bucket < full_bucket and inc_target >= full_target:
                raise Refused(f"window {stamp}: incomplete line p99_ms is lower than complete line allows")


def established_late(fields: Mapping[str, Any]) -> int:
    """The settles that a line shows to have been timed at 30 seconds or more
    and has not said were short (the comparer counts a lag of 30 s as late,
    and one of more than two minutes as `over_2m`), whether the reading was
    complete or not. A reading times every settle of a page before it says of
    any whether its record is short (compare.go, read), so one that stopped
    can have timed settles that it has not said that of: each of those is
    taken for a late short one. What is left of the late ones has a full
    record, or a record that was missing, which could have been short and is
    counted as `record_missing`. The packs and their records do not change,
    so the window has at least as many as any of its lines shows."""
    unsaid = (
        fields["settles"] - fields["compared"] - fields["record_missing"] - fields["row_missing"] - fields["short"]
    )
    return max(0, fields["over_30s"] - fields["short_over_30s"] - unsaid)


def close_windows(
    windows: dict[dt.datetime, list[tuple[str, dict[str, Any]]]],
    *,
    start: dt.datetime,
    through: dt.datetime,
    day_end: dt.datetime | None = None,
    of: int | None = None,
    size_end: dt.datetime | None = None,
    may_be_empty: bool = False,
    too_large: int = 0,
) -> dict[str, Any]:
    if (day_end is not None) + (of is not None) + (size_end is not None) != 1:
        raise Refused("one of --day-end, for a day, --of, for a settle size, and --size-end, for a heartbeat size, is needed")
    if may_be_empty and size_end is None:
        raise Refused("--may-be-empty is for --size-end alone")
    if size_end is None and window_of(start) != start:
        raise Refused("--from is not the start of a window: a tenth minute, and no seconds")
    if through < start:
        raise Refused("--through is before --from")
    if day_end is not None:
        # A day's own windows are whole ones, and a day is no shorter, so that
        # nothing from outside it is counted as of it.
        if day_end - start != dt.timedelta(hours=24):
            raise Refused("--day-end is not 24 hours after --from")
        if through < day_end:
            raise Refused("--through is before --day-end")
    if size_end is not None:
        if size_end <= start:
            raise Refused("--size-end is not after --from")
        if through < size_end:
            raise Refused("--through is before --size-end")
    numbers = [name for name in COUNTS if name not in WORDS]
    sums = dict.fromkeys(numbers, 0)
    in_day = dict.fromkeys(("settles", "compared", "timed", "short_timed"), 0)
    missing: list[str] = []
    explain: list[dict[str, Any]] = []
    counted = 0
    late = 0
    at = window_of(start)
    last = window_of(through)
    while at <= last:
        counted += 1
        lines = sorted(windows.get(at, []), key=lambda line: line[0])
        _check_window_lines(at, lines)
        complete = [fields for _, fields in lines if fields["complete"]]
        for name in ANY_LINE:
            most = max((fields[name] for _, fields in lines), default=0)
            if most:
                explain.append({"window": _stamp(at), "field": name, "most": most})
        # The gate goes by the line of the window that shows the most late:
        # a later reading that calls them short ones takes nothing back.
        late += max((established_late(fields) for _, fields in lines), default=0)
        if not complete:
            missing.append(_stamp(at))
        else:
            counts = complete[-1]
            for name in numbers:
                if name in ("p99_ms", "max_ms"):
                    sums[name] = max(sums[name], counts[name])
                else:
                    sums[name] += counts[name]
            if size_end is not None:
                # Only complete ten-minute windows wholly inside [start, size_end)
                # contribute to the timed-full-record denominator, so settles
                # before start or after size_end never inflate the denominator.
                in_denominator = at >= start and at + dt.timedelta(seconds=WINDOW_SECONDS) <= size_end
            else:
                in_denominator = day_end is None or at < day_end
            if in_denominator:
                for name in in_day:
                    in_day[name] += counts[name]
        at += dt.timedelta(seconds=WINDOW_SECONDS)
    python_short = sums["short"] - sums["short_load"]
    whole = of if of is not None else in_day["timed"] - in_day["short_timed"]
    faults = [f"{len(missing)} windows have no complete line"] if missing else []
    faults += [f"{name}={sums[name]}" for name in WRONG if sums[name]]
    faults += [f"explain has {len(explain)}: each a window and a count that a line of it has above 0"] if explain else []
    if too_large > python_short:
        raise Refused(f"--too-large is {too_large}, and Python sent {python_short} short")
    if python_short > too_large:
        faults.append(
            f"short is {python_short} more than short_load"
            + (f", of which {too_large} were too large" if too_large else "")
        )
    if whole <= 0 and not may_be_empty:
        faults.append("nothing to take a hundredth of")
    elif late * 100 > whole:
        faults.append(f"late is {late} over the windows: a hundredth of {whole} allows {whole // 100}")
    if day_end is not None and in_day["compared"] < DAY_NEED:
        faults.append(f"{in_day['compared']} were compared in the day, of {DAY_NEED} needed")
    if of is not None and sums["compared"] < of + HELD_BACK_NEED:
        faults.append(
            f"{sums['compared']} were compared, fewer than the {of} written and the {HELD_BACK_NEED} of the hundredth"
        )
    out: dict[str, Any] = {
        "from": _stamp(window_of(start)),
        "through": _stamp(last),
        "windows": counted,
        "missing": missing,
        "sums": sums,
        "in_day": in_day,
        "late": late,
        "hundredth_of": whole,
        "python_short": python_short,
        "explain": explain,
        "faults": faults,
    }
    if size_end is not None:
        out["size_from"] = _stamp(start)
        out["size_end"] = _stamp(size_end)
    return out


def _held_back_hour(name: str, where: str = "") -> tuple[str, dt.datetime]:
    """A name's step and its hour of admission."""
    found = HELD_BACK_NAME.fullmatch(name)
    if not found:
        prefix = f"{where}: " if where else ""
        raise Refused(f"{prefix}a name that is not a step's hour of admission: {name!r}")
    return found[1], instant(found[2] + ":00:00Z")


def _held_back_order(name: str) -> tuple[str, str]:
    """The order in which RunningTotals drops names: by the hour, whichever step's."""
    return name.partition(" admitted=")[2], name


def read_held_back(lines: Iterable[str]) -> dict[str, list[tuple[int, bool, dict[str, int]]]]:
    """Each process's lines, as (its time, last, its totals by the hour of admission), by time."""
    processes: dict[str, set[tuple[int, bool, str]]] = {}
    for number, raw in enumerate(lines, 1):
        line = raw.rstrip("\n")
        if HELD_BACK_MARK not in line:
            continue
        found = HELD_BACK_LINE.fullmatch(line)
        if not found:
            raise Refused(f"line {number}: not one whole line of the totals")
        totals = _json(found["totals"], f"line {number}: its totals")
        # src/trusted_router/services/shape_counts.py, RunningTotals.add: every
        # entry starts at 1 and entries past its keep are evicted.
        if not isinstance(totals, dict) or not all(
            type(count) is int and count > 0 for count in totals.values()
        ):
            raise Refused(f"line {number}: totals that are not positive counts by name")
        if len(totals) > HELD_BACK_KEEP_OF_MORE:
            raise Refused(f"line {number}: more than {HELD_BACK_KEEP_OF_MORE} hours in totals")
        for name in totals:
            _held_back_hour(name, f"line {number}")
        # As text, so that the same line read twice is one.
        processes.setdefault(found["process"], set()).add(
            (int(found["at_ms"]), found["last"] == "1", json.dumps(totals, sort_keys=True))
        )
    out: dict[str, list[tuple[int, bool, dict[str, int]]]] = {}
    for process, seen in processes.items():
        # RunningTotals only grows each kept count and evicts strictly older
        # names once it is full. It has one keep for its life, which is the
        # larger if any line has more names than the smaller, or a name of step
        # 15's or 17's, whose hundredth a process has only while its percent is
        # above 0 (fastpath_marks.held_back_of, start_held_back). last_lines
        # sets last=True only once after the server drains and never resets it
        # (shape_counts.py, last_lines; serve.py, _drain_completed). For any
        # valid transition between distinct snapshots, (last, len, sorted keys,
        # sum) strictly increases, so sorting by it places same-millisecond
        # lines in their unique valid order when one exists.
        keep = HELD_BACK_KEEP
        extra_steps = (f"{HELD_BACK_NOT_STREAMING_STEP} ", f"{HELD_BACK_MESSAGES_STEP} ")
        if any(
            len(totals) > keep or any(name.startswith(extra_steps) for name in totals)
            for totals in (json.loads(text) for _, _, text in seen)
        ):
            keep = HELD_BACK_KEEP_OF_MORE
        ordered = sorted(
            ((at, is_last, json.loads(text)) for at, is_last, text in seen),
            key=lambda line: (
                line[0], line[1], len(line[2]), sorted(map(_held_back_order, line[2])), sum(line[2].values())
            ),
        )
        for (_, before_last, before), (_, after_last, after) in zip(ordered, ordered[1:], strict=False):
            if before_last:
                if not after_last:
                    raise Refused(f"process {process}: a line with last=0 after last=1")
                if after != before:
                    raise Refused(f"process {process}: totals change after last=1")
            # A process keeps the names of its latest hours (shape_counts.HELD_BACK):
            # one may leave only when after has as many as it keeps and every one
            # of them comes after it; once gone it cannot return.
            first = min(map(_held_back_order, after), default=("", ""))
            for name, count in before.items():
                if name in after:
                    if after[name] < count:
                        raise Refused(f"process {process}: totals that fall")
                elif len(after) != keep or not _held_back_order(name) < first:
                    raise Refused(
                        f"process {process}: totals that fall or drop an hour before {keep} later ones"
                    )
        out[process] = ordered
    return out


def close_held_back(
    processes: dict[str, list[tuple[int, bool, dict[str, int]]]],
    *,
    start: dt.datetime,
    end: dt.datetime,
    short: int = 0,
    need: int = HELD_BACK_NEED,
    not_streaming: bool = False,
    messages: bool = False,
) -> dict[str, Any]:
    if not_streaming and messages:
        raise Refused("--not-streaming and --messages cannot be used together")
    if window_of(start) != start:
        raise Refused("--from is not the start of a window: a tenth minute, and no seconds")
    if end <= start:
        raise Refused("--to is not after --from")
    if short < 0 or need < 0:
        raise Refused("--short and --need are counts")
    # The first hour that began a clock's error or more after the size did.
    guarded = int((start + dt.timedelta(seconds=CLOCK_SECONDS)).timestamp())
    first = dt.datetime.fromtimestamp(guarded + -guarded % 3600, tz=dt.UTC)
    start_ms = (start - _EPOCH) // dt.timedelta(milliseconds=1)
    last_ms = (end - _EPOCH) // dt.timedelta(milliseconds=1)
    step = (
        HELD_BACK_NOT_STREAMING_STEP
        if not_streaming
        else HELD_BACK_MESSAGES_STEP
        if messages
        else HELD_BACK_STEP
    )
    held = counted = 0
    gap_faults: list[str] = []
    in_window_times: list[int] = []
    for process, lines in sorted(processes.items()):
        # Nobody is admitted in an hour that has not begun when the line is
        # written, but for what one machine's clock is ahead of another's.
        for at, _, totals in lines:
            for name in totals:
                if (_held_back_hour(name)[1] - _EPOCH) // dt.timedelta(milliseconds=1) > at + CLOCK_SECONDS * 1000:
                    raise Refused(f"process {process}: a line of {at} has the later hour of {name!r}")
        # A line's time is cut to the millisecond, so one of the end's own
        # millisecond may be of after it.
        before = [totals for at, _, totals in lines if at < last_ms]
        if before:
            counted += 1
            # Compare parsed admission hours as instants: no request was
            # admitted in an hour that began at the end or after it.
            for name, count in before[-1].items():
                its_step, hour = _held_back_hour(name)
                if its_step == step and first <= hour < end:
                    held += count
        if not lines:
            continue
        times = [at for at, _, _ in lines]
        in_window_times.extend(at for at in times if start_ms <= at < last_ms)
        # Unless the process ended cleanly with last=1, silence until window end counts too.
        checked_times = times if lines[-1][1] else [*times, last_ms]
        gap_faults.extend(_report_gap_faults(process, checked_times, start_ms, last_ms))
    in_window_times.sort()
    for one, after in zip([start_ms, *in_window_times], [*in_window_times, last_ms], strict=True):
        if after - one > SILENT:
            gap_faults.append(f"no process reports from {one} to {after}")
    compared = held - short
    faults = [*gap_faults]
    if compared < need:
        faults.append(f"{compared} held back and compared at least, of {need} needed")
    return {
        "from": _stamp(start),
        "to": _stamp(end),
        "hours_from": _stamp(first),
        **({"of": step} if not_streaming or messages else {}),
        "processes": len(processes),
        "counted_processes": counted,
        "held_back_at_least": held,
        "short": short,
        "compared_at_least": compared,
        "need": need,
        "faults": faults,
    }


Waiting = tuple[int, set[tuple[str, str, int]]]
READ_METADATA_EMPTY = ("transaction", "undeclaredParameters")


def _read_result_set(
    text: str,
    what: str,
    columns: Sequence[tuple[str, str]],
    *,
    columns_error: str,
) -> list[list[Any]]:
    """Parse one whole gcloud Spanner ResultSet JSON answer with exact columns."""
    data = _json(text, what)
    if not isinstance(data, dict):
        raise Refused(f"{what}: not a JSON object")
    # The command's answer for the read (google.spanner.v1.ResultSet for a
    # NORMAL read-only SELECT) has its metadata, and its rows if it has any.
    # Anything else beside them, whatever it is called, is of an answer that
    # is not the whole result of that read: stats is of a PLAN, a PROFILE or
    # DML, and values, chunkedValue, resumeToken and last are of a part.
    extra = sorted(set(data) - {"metadata", "rows"})
    if extra:
        raise Refused(f"{what}: not a whole result: it has {extra[0]}, which the read's answer has not")
    # And its metadata is the read's, whole: the expected columns with their
    # types and nothing beside them at any depth, and the two members that
    # the command prints beside them, each empty as it prints it for a read
    # with no parameter and no transaction of its own. A member more, or
    # one of the two fewer, is of an answer that is not this read's as the
    # command prints it, whatever it says.
    metadata = data.get("metadata")
    row_type = {"fields": [{"name": name, "type": {"code": code}} for name, code in columns]}
    if metadata != {"rowType": row_type, **dict.fromkeys(READ_METADATA_EMPTY, {})}:
        raise Refused(columns_error)
    rows = data.get("rows", [])
    if not isinstance(rows, list):
        raise Refused(f"{what}: rows that are not a list")
    # gcloud leaves out the NULLs that a row ends with, so a row with fewer
    # values than the read has columns is one whose last columns are NULL. The
    # reader of each row refuses a NULL where the read has none.
    width = len(columns)
    for row in rows:
        if not isinstance(row, list) or not 0 < len(row) <= width:
            raise Refused(f"{what}: a row that is not one of the read's")
    return [[*row, *[None] * (width - len(row))] for row in rows]


def _canonical_int64(raw: Any) -> int | None:
    if not isinstance(raw, str) or not _CANONICAL_INT64.fullmatch(raw):
        return None
    value = int(raw)
    return value if value < (1 << 63) else None


def read_store(text: str, what: str) -> Waiting:
    """How many rows of the close-off's read say `undecided`, and the packs that wait."""
    rows = _read_result_set(
        text,
        what,
        READ_COLUMNS,
        columns_error=f"{what}: not an answer of the close-off's read, with its five columns and types",
    )
    undecided = 0
    waiting: set[tuple[str, str, int]] = set()
    for row in rows:
        if row[0] not in READ_KINDS:
            raise Refused(f"{what}: a row that is not one of the read's")
        kind, workspace, lease, authorization, version = row
        if not all(isinstance(value, str) and value for value in (workspace, lease)):
            raise Refused(f"{what}: a row without its lease")
        if kind == "undecided":
            if not isinstance(authorization, str) or not authorization or version is not None:
                raise Refused(f"{what}: an undecided row without its authorization")
            undecided += 1
        elif authorization is not None or (parsed := _canonical_int64(version)) is None:
            raise Refused(f"{what}: a pack that waits without its canonical INT64 version")
        else:
            pack = (workspace, lease, parsed)
            if pack in waiting:
                raise Refused(f"{what}: a pack that waits twice")
            waiting.add(pack)
    return undecided, waiting


def close_waiting(first: Waiting, last: Waiting) -> dict[str, Any]:
    still = len(first[1] & last[1])
    # docs/design/fast-admission-terminals.md, section 8, step 7: the first read
    # must have no undecided row so every pre-end drain row is already in a pack
    # whose pending state is tracked from that read on.
    faults = (
        [
            f"{first[0]} rows of a drain log from before the end are undecided in the first read: "
            "begin from the first read with none undecided"
        ]
        if first[0]
        else []
    )
    faults += [f"{last[0]} rows of a drain log from before the end are in no pack"] if last[0] else []
    faults += [f"{still} packs that waited in the first read wait in the last"] if still else []
    return {
        "first_undecided": first[0],
        "first_waiting": len(first[1]),
        "last_undecided": last[0],
        "last_waiting": len(last[1]),
        "still_waiting": still,
        "faults": faults,
    }


def _moment(raw: Any, *, error: str = "a point without its time or its age in whole seconds") -> tuple[dt.datetime, int]:
    """An RFC 3339 UTC timestamp with up to nine ASCII fractional digits, as
    (whole second, nanoseconds)."""
    found = ENTRY_TIME.fullmatch(raw) if isinstance(raw, str) else None
    if not found:
        raise Refused(error)
    return instant(found[1] + "Z"), int(f"{found[2] or '':0<9}")


def _boundary_moment(raw: Any, *, error: str) -> tuple[dt.datetime, int]:
    """Parse a window boundary timestamp, refusing precision finer than whole milliseconds."""
    if not isinstance(raw, str):
        raise Refused(error)
    try:
        return parse_boundary_utc(raw)
    except ValueError as exc:
        if str(exc) == BOUNDARY_PRECISION_ERROR:
            raise Refused(BOUNDARY_PRECISION_ERROR) from exc
        raise Refused(error) from exc


def _boundary_datetime(raw: Any, *, error: str) -> dt.datetime:
    """Parse a window boundary timestamp as a UTC datetime with millisecond precision."""
    sec, nanos = _boundary_moment(raw, error=error)
    return sec.replace(microsecond=nanos // 1000)


def _delta_ns(later: tuple[dt.datetime, int], earlier: tuple[dt.datetime, int]) -> int:
    """Signed nanosecond difference from `earlier` to `later`."""
    return ((later[0] - earlier[0]) // dt.timedelta(seconds=1)) * 1_000_000_000 + (later[1] - earlier[1])


def _within(
    done: tuple[dt.datetime, int],
    base: tuple[dt.datetime, int],
    allowance_seconds: int,
) -> bool:
    """Whether `done` is no later than `base` plus `allowance_seconds`, to the nanosecond."""
    return _delta_ns(done, base) <= allowance_seconds * 1_000_000_000


def _b64url_canonical(part: str, expected_len: int | None = None) -> bytes | None:
    """Decode unpadded base64url only in its canonical encoding."""
    if not part or "=" in part or not re.fullmatch(r"[A-Za-z0-9_-]+", part):
        return None
    pad = "=" * (-len(part) % 4)
    try:
        raw = base64.urlsafe_b64decode(part + pad)
    except ValueError:
        return None
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != part:
        return None
    if expected_len is not None and len(raw) != expected_len:
        return None
    return raw


def _lease_of_auth_id(lease_auth: str) -> str | None:
    """Return the 22-char lease id embedded in a 48-char gwa- lease auth id
    (fastpath/internal/store/ids.go), or None."""
    if len(lease_auth) != 48 or not lease_auth.startswith("gwa-"):
        return None
    lease_part = lease_auth[4:26]
    rand_part = lease_auth[26:48]
    if _b64url_canonical(lease_part, 16) is None or _b64url_canonical(rand_part, 16) is None:
        return None
    return lease_part


def _ends_at(row_eol: str, env_eol: tuple[dt.datetime, int]) -> bool:
    """Whether `row_eol` equals `env_eol` truncated to microseconds in the exact
    format written by both admission writers (gwauth.EndOfLifeText and
    compare_record.go endsAt)."""
    match = _ROW_EOL.fullmatch(row_eol)
    if match is None:
        return False
    base_str, frac, zone, sign, tz_h, tz_m, tz_s = match.groups()
    if frac == "000000":
        return False
    try:
        local = dt.datetime.strptime(base_str, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    if zone == "Z":
        offset_seconds = 0
    else:
        hh = int(tz_h)
        mm = int(tz_m)
        ss = int(tz_s) if tz_s is not None else 0
        if hh > 23 or mm > 59 or ss > 59:
            return False
        if tz_s is not None and ss == 0:
            return False
        offset_seconds = hh * 3600 + mm * 60 + ss
        if offset_seconds == 0:
            return False
        if sign == "-":
            offset_seconds = -offset_seconds
    utc_second = (local - dt.timedelta(seconds=offset_seconds)).replace(tzinfo=dt.UTC)
    row_micros = int(frac) if frac is not None else 0
    return utc_second == env_eol[0] and row_micros == env_eol[1] // 1000


def _admission_digest(
    *,
    authorization_id: str,
    reservation_id: str,
    workspace_id: str,
    key_hash: str,
    idempotency_key: str,
    fingerprint: str,
    estimate: int,
) -> str:
    """Match fastpath_marks.admission and Go marks.Admission."""
    key_digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    scope = f"{workspace_id}#{key_hash}#{key_digest}"
    said = "\n".join((authorization_id, reservation_id, scope, fingerprint, str(estimate)))
    return hashlib.sha256(said.encode("utf-8")).hexdigest()


def _decode_std_b64(raw: str) -> bytes | None:
    """Decode standard base64 with Go base64.StdEncoding padding rules."""
    cleaned = raw.replace("\r", "").replace("\n", "")
    if _STD_B64.fullmatch(cleaned) is None:
        return None
    return base64.b64decode(cleaned.encode("ascii"), validate=True)


def _skip_json_ws(data: bytes, pos: int) -> int:
    n = len(data)
    while pos < n and data[pos] in _JSON_WS:
        pos += 1
    return pos


def _scan_json_string(data: bytes, pos: int) -> int | None:
    n = len(data)
    if pos >= n or data[pos] != 0x22:  # '"'
        return None
    pos += 1
    while pos < n:
        b = data[pos]
        if b == 0x22:
            return pos + 1
        if b < 0x20:
            return None
        if b == 0x5C:  # '\\'
            pos += 1
            if pos >= n:
                return None
            esc = data[pos]
            if esc in _JSON_ESCAPES:
                pos += 1
            elif esc == 0x75:  # 'u'
                if pos + 4 >= n or not all(c in _HEX_BYTES for c in data[pos + 1 : pos + 5]):
                    return None
                pos += 5
            else:
                return None
        else:
            pos += 1
    return None


def _scan_json_number(data: bytes, pos: int) -> int | None:
    n = len(data)
    if pos < n and data[pos] == 0x2D:  # '-'
        pos += 1
    if pos >= n:
        return None
    if data[pos] == 0x30:  # '0'
        pos += 1
    elif 0x31 <= data[pos] <= 0x39:
        while pos < n and 0x30 <= data[pos] <= 0x39:
            pos += 1
    else:
        return None
    if pos < n and data[pos] == 0x2E:  # '.'
        pos += 1
        if pos >= n or not (0x30 <= data[pos] <= 0x39):
            return None
        while pos < n and 0x30 <= data[pos] <= 0x39:
            pos += 1
    if pos < n and data[pos] in (0x65, 0x45):  # 'e', 'E'
        pos += 1
        if pos < n and data[pos] in (0x2B, 0x2D):  # '+', '-'
            pos += 1
        if pos >= n or not (0x30 <= data[pos] <= 0x39):
            return None
        while pos < n and 0x30 <= data[pos] <= 0x39:
            pos += 1
    return pos


def _scan_json_value(data: bytes, pos: int, depth: int = 0) -> int | None:
    if depth > 256:
        return None
    pos = _skip_json_ws(data, pos)
    n = len(data)
    if pos >= n:
        return None
    b = data[pos]
    if b == 0x7B:  # '{'
        pos = _skip_json_ws(data, pos + 1)
        if pos < n and data[pos] == 0x7D:
            return pos + 1
        while True:
            end_key = _scan_json_string(data, pos)
            if end_key is None:
                return None
            pos = _skip_json_ws(data, end_key)
            if pos >= n or data[pos] != 0x3A:  # ':'
                return None
            end_val = _scan_json_value(data, pos + 1, depth + 1)
            if end_val is None:
                return None
            pos = _skip_json_ws(data, end_val)
            if pos >= n:
                return None
            if data[pos] == 0x7D:  # '}'
                return pos + 1
            if data[pos] != 0x2C:  # ','
                return None
            pos = _skip_json_ws(data, pos + 1)
    if b == 0x5B:  # '['
        pos = _skip_json_ws(data, pos + 1)
        if pos < n and data[pos] == 0x5D:
            return pos + 1
        while True:
            end_elem = _scan_json_value(data, pos, depth + 1)
            if end_elem is None:
                return None
            pos = _skip_json_ws(data, end_elem)
            if pos >= n:
                return None
            if data[pos] == 0x5D:  # ']'
                return pos + 1
            if data[pos] != 0x2C:  # ','
                return None
            pos = _skip_json_ws(data, pos + 1)
    if b == 0x22:  # '"'
        return _scan_json_string(data, pos)
    if b == 0x74 and data[pos : pos + 4] == b"true":
        return pos + 4
    if b == 0x66 and data[pos : pos + 5] == b"false":
        return pos + 5
    if b == 0x6E and data[pos : pos + 4] == b"null":
        return pos + 4
    if b == 0x2D or 0x30 <= b <= 0x39:
        return _scan_json_number(data, pos)
    return None


def _surrogates_paired(raw: bytes) -> bool:
    """Match fastpath/internal/record/hold_usage.go surrogatesPaired."""
    high = False
    i = 0
    n = len(raw)
    while i < n:
        unit = 0
        size = 1
        if raw[i] == 0x5C:
            size = 2
            if raw[i + 1] == 0x75:
                size = 6
                unit = int(raw[i + 2 : i + 6].decode("ascii"), 16)
        low = 0xDC00 <= unit <= 0xDFFF
        if low != high:
            return False
        high = 0xD800 <= unit <= 0xDBFF
        i += size
    return not high


def _decode_strict_string(raw: bytes | None) -> str | None:
    """Match fastpath/internal/record/hold_usage.go DecodeStrictString."""
    if raw is None:
        return None
    trimmed = raw.strip(_JSON_WS)
    if not trimmed or trimmed[0] != 0x22:
        return None
    if _scan_json_string(trimmed, 0) != len(trimmed):
        return None
    try:
        text = trimmed.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not _surrogates_paired(trimmed):
        return None
    try:
        decoded = json.loads(text)
    except ValueError:
        return None
    return decoded if isinstance(decoded, str) else None


def _equal_fold_ascii(candidate: str, ascii_lower: str) -> bool:
    """Match Go strings.EqualFold against a lowercase ASCII field name."""
    if len(candidate) != len(ascii_lower):
        return False
    for ch, want in zip(candidate, ascii_lower, strict=True):
        folded = "k" if ch == "\u212a" else "s" if ch == "\u017f" else ch.lower() if "A" <= ch <= "Z" else ch
        if folded != want:
            return False
    return True


def _scan_strict_object(
    data: bytes,
    *,
    known: Sequence[str] = (),
    opaque: Collection[str] = (),
) -> dict[str, bytes] | None:
    """Match fastpath/internal/record ScanStrictObject plus store/strict.go
    readStrict case-folding checks."""
    end = _scan_json_value(data, 0)
    if end is None or _skip_json_ws(data, end) != len(data):
        return None
    pos = _skip_json_ws(data, 0)
    if pos >= len(data) or data[pos] != 0x7B:
        return None
    pos = _skip_json_ws(data, pos + 1)
    fields: dict[str, bytes] = {}
    if pos < len(data) and data[pos] == 0x7D:
        return fields
    while True:
        end_key = _scan_json_string(data, pos)
        if end_key is None:
            return None
        key = _decode_strict_string(data[pos:end_key])
        if key is None or key in fields:
            return None
        if any(key != k and _equal_fold_ascii(key, k) for k in known):
            return None
        pos = _skip_json_ws(data, end_key)
        if pos >= len(data) or data[pos] != 0x3A:
            return None
        vstart = _skip_json_ws(data, pos + 1)
        vend = _scan_json_value(data, vstart)
        if vend is None:
            return None
        val_raw = data[vstart:vend]
        if key not in opaque:
            try:
                val_raw.decode("utf-8")
            except UnicodeDecodeError:
                return None
        fields[key] = val_raw
        pos = _skip_json_ws(data, vend)
        if pos >= len(data):
            return None
        if data[pos] == 0x7D:
            return fields
        if data[pos] != 0x2C:
            return None
        pos = _skip_json_ws(data, pos + 1)


def _scan_json_array_elements(raw: bytes | None) -> list[bytes] | None:
    """Split a JSON array slice into raw element byte slices."""
    if raw is None:
        return None
    pos = _skip_json_ws(raw, 0)
    if pos >= len(raw) or raw[pos] != 0x5B:
        return None
    end = _scan_json_value(raw, pos)
    if end is None or _skip_json_ws(raw, end) != len(raw):
        return None
    pos = _skip_json_ws(raw, pos + 1)
    elems: list[bytes] = []
    if pos < len(raw) and raw[pos] == 0x5D:
        return elems
    while True:
        estart = _skip_json_ws(raw, pos)
        eend = _scan_json_value(raw, estart)
        if eend is None:
            return None
        elems.append(raw[estart:eend])
        pos = _skip_json_ws(raw, eend)
        if raw[pos] == 0x5D:
            return elems
        pos = _skip_json_ws(raw, pos + 1)


def _parse_strict_uint63(raw: bytes | None) -> int | None:
    """Match fastpath/internal/record/hold_usage.go ParseStrictUint63."""
    if raw is None:
        return None
    trimmed = raw.strip(_JSON_WS)
    if not _CANONICAL_UINT63_BYTES.fullmatch(trimmed):
        return None
    value = int(trimmed.decode("ascii"))
    return value if value < (1 << 63) else None


def _decode_counts(raw: bytes | None) -> dict[str, int] | None:
    """Match fastpath/internal/record/hold_usage.go DecodeCounts."""
    if raw is None:
        return None
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    fields = _scan_strict_object(raw)
    if fields is None or len(fields) != 6 or set(fields) != _COUNTS_KEYS:
        return None
    out: dict[str, int] = {}
    for key in _COUNTS_KEYS:
        value = _parse_strict_uint63(fields[key])
        if value is None:
            return None
        out[key] = value
    return out


def _valid_strict_endpoint(text: str) -> bool:
    """Match fastpath/internal/record/hold_usage.go ValidEndpoint."""
    if not text or len(text) > _MAX_ENDPOINT_RUNES or len(text.encode("utf-8")) > _MAX_ENDPOINT_BYTES:
        return False
    return text[0] not in _GO_WHITESPACE and text[-1] not in _GO_WHITESPACE


def _decode_strict_endpoint(raw: bytes | None) -> str | None:
    """Match fastpath/internal/record/hold_usage.go DecodeStrictEndpoint."""
    text = _decode_strict_string(raw)
    if text is None or not _valid_strict_endpoint(text):
        return None
    return text


def _decode_utc_rfc3339(raw: bytes | None) -> tuple[dt.datetime, int] | None:
    """Decode a UTC RFC 3339 JSON string timestamp as Go time.Time.UnmarshalJSON
    reads it (raw bytes between quotes, no JSON unescaping) and record.go utc()
    validates it (Z suffix, non-zero year 1..9999)."""
    if raw is None:
        return None
    trimmed = raw.strip(_JSON_WS)
    if len(trimmed) < 2 or trimmed[0] != 0x22 or trimmed[-1] != 0x22:
        return None
    if _scan_json_string(trimmed, 0) != len(trimmed):
        return None
    inner = trimmed[1:-1]
    if b"\\" in inner or not inner.endswith(b"Z"):
        return None
    try:
        text = inner.decode("ascii")
    except UnicodeDecodeError:
        return None
    parsed = parse_rfc3339(text)
    if parsed is None or (parsed[0] == _GO_ZERO_TIME and parsed[1] == 0):
        return None
    return parsed


class _DecodedWork(NamedTuple):
    """Typed fields of Go's auditor.Work struct (fastpath/internal/auditor/member.go:142-155)."""

    v: int
    est: int | None
    digest: bytes | None
    boot: bytes | None
    snap: int | None
    money: bytes | None
    cause: str | None
    counts: dict[str, int] | None
    endpoint: str | None
    origin: str | None
    began: tuple[dt.datetime, int] | None
    acked: tuple[dt.datetime, int] | None
    keys: frozenset[str]


def _decode_work(work_raw: Any) -> _DecodedWork | None:
    """Decode a winner's pending work JSON into the fields and types of Go's
    auditor.Work struct, refusing values that Go encoding/json.Unmarshal refuses."""
    if not isinstance(work_raw, bytes) or not work_raw:
        return None
    f = _scan_strict_object(work_raw, known=_WORK_KEYS)
    if f is None:
        return None
    if any(k in f and f[k].strip(_JSON_WS) == b"null" for k in _WORK_KEYS):
        return None
    v = _parse_strict_uint63(f["v"]) if "v" in f else 0
    if v is None:
        return None
    est = _parse_strict_uint63(f["est"]) if "est" in f else None
    if "est" in f and est is None:
        return None
    snap = _parse_strict_uint63(f["snap"]) if "snap" in f else None
    if "snap" in f and snap is None:
        return None
    decoded_bytes: dict[str, bytes | None] = {"digest": None, "boot": None, "money": None}
    for key in decoded_bytes:
        if key in f:
            text = _decode_strict_string(f[key])
            raw_bytes = _decode_std_b64(text) if text is not None else None
            if raw_bytes is None:
                return None
            decoded_bytes[key] = raw_bytes
    decoded_strs: dict[str, str | None] = {"cause": None, "endpoint": None, "origin": None}
    for key in decoded_strs:
        if key in f:
            text = _decode_strict_string(f[key])
            if text is None:
                return None
            decoded_strs[key] = text
    counts = _decode_counts(f["counts"]) if "counts" in f else None
    if "counts" in f and counts is None:
        return None
    began = _decode_utc_rfc3339(f["began"]) if "began" in f else None
    if "began" in f and began is None:
        return None
    acked = _decode_utc_rfc3339(f["acked"]) if "acked" in f else None
    if "acked" in f and acked is None:
        return None
    return _DecodedWork(
        v=v,
        est=est,
        digest=decoded_bytes["digest"],
        boot=decoded_bytes["boot"],
        snap=snap,
        money=decoded_bytes["money"],
        cause=decoded_strs["cause"],
        counts=counts,
        endpoint=decoded_strs["endpoint"],
        origin=decoded_strs["origin"],
        began=began,
        acked=acked,
        keys=frozenset(f),
    )


def _decode_pack_strict(body: bytes, winner_count: int) -> list[dict[str, Any]] | None:
    """Match fastpath/internal/store/load.go decodePackStrict."""
    outer = _scan_strict_object(body, known=_PACK_KEYS, opaque=("winners",))
    if outer is None or _parse_strict_uint63(outer.get("v")) != 1:
        return None
    elems = _scan_json_array_elements(outer.get("winners"))
    if elems is None or len(elems) != winner_count:
        return None
    winners: list[dict[str, Any]] = []
    for elem in elems:
        wf = _scan_strict_object(elem, known=_WINNER_KEYS, opaque=("work",))
        if wf is None:
            return None
        auth = _decode_strict_string(wf.get("a"))
        kind = _decode_strict_string(wf.get("kind"))
        charge = _parse_strict_uint63(wf.get("charge"))
        record_id = _decode_strict_string(wf.get("record_id"))
        # fastpath/internal/record/record.go forbids non-zero charges on
        # refunds and releases.
        if (
            not auth
            or not record_id
            or kind not in APART_WINNER_KINDS
            or charge is None
            or (kind in {"refund", "release"} and charge != 0)
        ):
            return None
        from_drain = False
        if "from_drain" in wf:
            fd_raw = wf["from_drain"].strip(_JSON_WS)
            if fd_raw == b"true":
                from_drain = True
            elif fd_raw == b"false":
                from_drain = False
            else:
                return None
        winners.append({
            "a": auth,
            "kind": kind,
            "charge": charge,
            "from_drain": from_drain,
            "record_id": record_id,
            "work": wf.get("work"),
        })
    return winners


def _drain_row_id(kind: str, charge: int, digest: bytes, money: bytes) -> str:
    """Match fastpath/internal/frontdoor/frontdoor.go rowID."""
    h = hashlib.sha256()
    for part in (kind.encode("ascii"), charge.to_bytes(8, "big"), digest, money):
        h.update(len(part).to_bytes(8, "big"))
        h.update(part)
    return f"{kind}-{h.digest()[:16].hex()}"


def _valid_completed_winner_work(winner: Mapping[str, Any], *, listed: bool = False) -> bool:
    """Validate a completed pack winner's pending work against Go's
    auditor.Work struct, record and drain invariants, and Pending.Do checks
    before MarkPackDone (fastpath/internal/auditor/member.go:142-155,427-463,
    838-883, pending.go:530-566,585-591, owner/requests.go:676-685,
    frontdoor/frontdoor.go:739-746,785-790,835-838, frontdoor/peers.go:83-130,
    record/record.go:296-341,435-438,462-535, store/drain.go:67-80)."""
    work = _decode_work(winner.get("work"))
    if work is None or work.v != 1 or work.est is None:
        return False
    kind = winner.get("kind")
    from_drain = bool(winner.get("from_drain"))
    if kind == "reap":
        return work.digest is not None and len(work.digest) == 32
    if not (work.keys <= _AUDITOR_WORK_KEYS):
        return False
    if kind == "settle":
        if work.digest is None or len(work.digest) != 32:
            return False
        if any(k in work.keys for k in ("boot", "snap", "counts", "endpoint")):
            return False
        if from_drain:
            charge = winner.get("charge")
            if (
                not work.money
                or work.cause not in _DRAIN_TERMINAL_CAUSES
                or type(charge) is not int
                or charge < 0
                or winner.get("record_id") != _drain_row_id("settle", charge, work.digest, work.money)
            ):
                return False
        elif "money" in work.keys or "cause" in work.keys:
            return False
        if "origin" in work.keys and (work.origin is None or _VALID_ORIGIN.fullmatch(work.origin) is None):
            return False
        if ("began" in work.keys) != ("acked" in work.keys):
            return False
        if work.began is not None:
            if work.acked is None or _delta_ns(work.acked, work.began) < 0:
                return False
        return True
    if kind == "refund":
        if any(k in work.keys for k in ("digest", "snap", "counts", "endpoint", "origin", "began", "acked")):
            return False
        if from_drain:
            if (
                not work.money
                or work.cause not in _DRAIN_TERMINAL_CAUSES
                or winner.get("record_id") != _drain_row_id("refund", 0, b"", work.money)
            ):
                return False
            if listed:
                if not work.boot:
                    return False
            elif "boot" in work.keys and not work.boot:
                return False
        else:
            if not work.boot or "money" in work.keys or "cause" in work.keys:
                return False
        return True
    if kind == "release":
        if from_drain or not work.boot:
            return False
        if any(
            k in work.keys
            for k in ("digest", "snap", "money", "cause", "counts", "endpoint", "origin", "began", "acked")
        ):
            return False
        return True
    return False


def _valid_reap_winner(
    lease_key: tuple[str, str],
    lease_auth: str,
    env_estimate: int,
    spend_ceiling: int,
    winner: Mapping[str, Any],
    drain_reaps: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> bool:
    """Validate a reap winner against fastpath/internal/store/records.go
    parseWinnerReapSnapshot, fastpath/internal/record/record.go charge bounds,
    and section 8's snapshot or zero-reap requirement."""
    work = _decode_work(winner.get("work"))
    if work is None or work.v != 1:
        return False
    if not (work.keys <= _AUDITOR_WORK_KEYS):
        return False
    if any(k in work.keys for k in ("boot", "origin", "began", "acked")):
        return False
    charge = winner["charge"]
    if type(charge) is not int or charge < 0 or charge > spend_ceiling:
        return False
    if work.est is None or work.est != env_estimate or work.est > spend_ceiling:
        return False
    if work.digest is None or len(work.digest) != 32:
        return False
    if work.snap is not None and work.snap <= 0:
        return False
    snap_seq = work.snap or 0
    if (work.counts is not None) != (work.endpoint is not None):
        return False
    has_snapshot = False
    if work.counts is not None:
        if work.endpoint is None or not _valid_strict_endpoint(work.endpoint):
            return False
        has_snapshot = True
    record_id = winner["record_id"]
    if winner["from_drain"]:
        if record_id != f"reap-{lease_auth}" or work.cause != "reap" or "boot" in work.keys:
            return False
        money_bytes = work.money
        if money_bytes is None:
            return False
        m = _scan_strict_object(money_bytes)
        if m is None:
            return False
        m_charge = _parse_strict_uint63(m.get("charge"))
        m_est = _parse_strict_uint63(m.get("est"))
        if m_charge != charge or m_est != work.est:
            return False
        if work.est == spend_ceiling:
            if set(m) != {"charge", "est"}:
                return False
            bound = work.est
        else:
            if set(m) != {"charge", "est", "ceil"} or _parse_strict_uint63(m["ceil"]) != spend_ceiling:
                return False
            bound = spend_ceiling
        if charge > bound:
            return False
        drain_row = drain_reaps.get((lease_key[0], lease_key[1], lease_auth, record_id))
        if any(
            ws == lease_key[0] and lease == lease_key[1] and d_auth == lease_auth and d_rid != record_id
            for ws, lease, d_auth, d_rid in drain_reaps
        ):
            return False
        if drain_row is None or not (
            drain_row["charge"] == charge
            and drain_row["estimate"] == work.est
            and drain_row["door_raise"] == max(charge - work.est, 0)
            and drain_row["record_digest"] == work.digest
            and drain_row["money"] == money_bytes
            and drain_row["snapshot_owner_seq"] == snap_seq
            and drain_row["cause"] == "reap"
        ):
            return False
        if snap_seq > 0:
            return has_snapshot
        if charge != 0 or any(k in work.keys for k in _HEARTBEAT_WORK_KEYS):
            return False
        return True
    if not isinstance(record_id, str) or not record_id.startswith("o"):
        return False
    owner_seq = _canonical_int64(record_id[1:])
    if owner_seq is None or not (0 < snap_seq < owner_seq):
        return False
    if "money" in work.keys or "cause" in work.keys:
        return False
    if any(
        ws == lease_key[0] and lease == lease_key[1] and d_auth == lease_auth
        for ws, lease, d_auth, _rid in drain_reaps
    ):
        return False
    return has_snapshot


def _decode_envelope(
    raw: str,
) -> tuple[str, str, str, tuple[dt.datetime, int], int, str | None] | None:
    """Decode the v1 stream envelope's unsealed middle JSON and validate all
    required fields and invariants (fastpath/internal/frontdoor/envelope.go)."""
    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return None
    payload_bytes = _b64url_canonical(parts[1])
    if payload_bytes is None or _b64url_canonical(parts[2], 32) is None:
        return None
    fields = _scan_strict_object(payload_bytes, known=_ENVELOPE_KEYS)
    if fields is None:
        return None
    keys = set(fields)
    if not (_ENVELOPE_REQUIRED <= keys <= _ENVELOPE_ALLOWED):
        return None
    lease_auth = _decode_strict_string(fields["a"])
    workspace = _decode_strict_string(fields["w"])
    lease = _decode_strict_string(fields["l"])
    owner = _decode_strict_string(fields["o"])
    estimate = _parse_strict_uint63(fields["e"])
    if not (lease_auth and workspace and lease and owner) or estimate is None:
        return None
    if fields["s"].strip(_JSON_WS) != b"true":
        return None
    eol = _decode_utc_rfc3339(fields["eol"])
    if eol is None or fields["eol"] != f'"{_moment_str(eol)}"'.encode("ascii"):
        return None
    if eol[0].year < 1970:
        return None
    admission: str | None = None
    if "r" in fields:
        admission_raw = _decode_strict_string(fields["r"])
        if admission_raw is None or _ADMISSION_HEX.fullmatch(admission_raw) is None:
            return None
        admission = admission_raw
    if _lease_of_auth_id(lease_auth) != lease:
        return None
    return lease_auth, workspace, lease, eol, estimate, admission


def _moment_str(when: tuple[dt.datetime, int]) -> str:
    sec, nanos = when
    fraction = f".{f'{nanos:09d}'.rstrip('0')}" if nanos else ""
    return f"{sec:%Y-%m-%dT%H:%M:%S}{fraction}Z"


def read_heartbeat_comparison(
    text: str,
    what: str = "comparison",
) -> tuple[int, str, tuple[dt.datetime, int], tuple[dt.datetime, int]]:
    """Read the successful comparison_day.py --of heartbeat JSON output and
    return (apart_count, apart_sha256, start, end)."""
    data = _json(text, what)
    if not isinstance(data, dict):
        raise Refused(f"{what}: not a JSON object")
    if data.get("of") != "heartbeat":
        raise Refused(f"{what}: not a heartbeat comparison result")
    if data.get("whole") is not True or data.get("counts") is not True:
        raise Refused(f"{what}: comparison did not pass")
    if data.get("faults") != 0 or data.get("wrong") != {}:
        raise Refused(f"{what}: comparison reported faults or wrong ends")
    apart_count = data.get("apart")
    if type(apart_count) is not int or apart_count < 0:
        raise Refused(f"{what}: missing non-negative apart count")
    apart_sha256 = data.get("apart_sha256")
    if not isinstance(apart_sha256, str) or _ADMISSION_HEX.fullmatch(apart_sha256) is None:
        raise Refused(f"{what}: missing valid apart_sha256")
    if apart_count == 0 and apart_sha256 != hashlib.sha256(b"").hexdigest():
        raise Refused(f"{what}: apart_sha256 does not match an empty apart list")
    start = _boundary_moment(data.get("start"), error=f"{what}: missing valid start timestamp")
    end = _boundary_moment(data.get("end"), error=f"{what}: missing valid end timestamp")
    if end <= start:
        raise Refused(f"{what}: end timestamp is not after start")
    return apart_count, apart_sha256, start, end


def read_apart_ids(lines: Iterable[str]) -> list[str]:
    """Read sorted unique authorization ids one per line from comparison_day.py --apart."""
    ids: list[str] = []
    seen: set[str] = set()
    for number, raw in enumerate(lines, 1):
        text = raw.rstrip("\r\n")
        if not text:
            raise Refused(f"apart line {number}: empty line")
        if not re.fullmatch(r"[!-~]{1,128}", text):
            raise Refused(f"apart line {number}: not a single authorization id")
        if text in seen:
            raise Refused("apart file names an authorization twice")
        if ids and text < ids[-1]:
            raise Refused("apart file is not sorted")
        seen.add(text)
        ids.append(text)
    return ids


def _parse_lease_fields(
    *,
    what: str,
    lease: str | None,
    state: Any,
    close_kind: Any,
    expiry: Any,
    closed_at: Any,
    lease_commit_version_raw: Any,
    required: bool,
) -> dict[str, Any] | None:
    for optional in (state, close_kind, expiry, closed_at):
        if optional is not None and not isinstance(optional, str):
            raise Refused(f"{what}: a lease column value of the wrong type")
    if state is None:
        if required:
            raise Refused(f"{what}: missing lease state")
        if any(v is not None for v in (close_kind, expiry, closed_at, lease_commit_version_raw)):
            raise Refused(f"{what}: lease fields present with no lease state")
        return None
    if state not in APART_LEASE_STATES or not lease:
        raise Refused(f"{what}: invalid lease state or missing lease id")
    if expiry is None:
        raise Refused(f"{what}: a lease row without its expiry")
    parsed_expiry = _moment(expiry, error=f"{what}: invalid lease expiry timestamp")
    lease_commit_version = _canonical_int64(lease_commit_version_raw)
    if lease_commit_version is None:
        raise Refused(f"{what}: a lease row without a canonical INT64 lease_commit_version")
    if state == "closed":
        if closed_at is None or close_kind not in APART_CLOSE_KINDS:
            raise Refused(f"{what}: a closed lease without its closed_at or valid close_kind")
        parsed_closed = _moment(closed_at, error=f"{what}: invalid lease closed_at timestamp")
        if close_kind == "auditor":
            if lease_commit_version < 2:
                raise Refused(f"{what}: an auditor-closed lease must have lease_commit_version >= 2")
            # fastpath/internal/store/lease.go:308,393-394, auditor/member.go:907-910,
            # and store/close.go:50,128: the boundary commit follows the fence tick
            # past expiry + Skew + PublishDeadline, and closure follows the boundary.
            if _delta_ns(parsed_closed, parsed_expiry) < APART_FENCE_SECONDS * 1_000_000_000:
                raise Refused(f"{what}: an auditor-closed lease cannot close before expiry plus fence")
    else:
        if closed_at is not None or close_kind is not None:
            raise Refused(f"{what}: an unclosed lease carrying closed_at or close_kind")
        parsed_closed = None
    return {
        "state": state,
        "close_kind": close_kind,
        "expiry": parsed_expiry,
        "closed_at": parsed_closed,
        "lease_commit_version": lease_commit_version,
    }


def read_apart_auths(files: Sequence[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    """Read batched authorization and lease answers for heartbeat-apart."""
    out: dict[str, dict[str, Any]] = {}
    for what, text in files:
        rows = _read_result_set(
            text,
            what,
            APART_AUTH_COLUMNS,
            columns_error=f"{what}: not an answer of the heartbeat-apart authorizations read",
        )
        for row in rows:
            (
                auth_id,
                workspace,
                key_hash,
                reservation_id,
                estimate_raw,
                fingerprint,
                idempotency_key,
                lease_mark,
                payload_lease_mark,
                lease,
                envelope,
                end_of_life,
                state,
                close_kind,
                expiry,
                closed_at,
                lease_commit_version_raw,
            ) = row
            if not (
                isinstance(auth_id, str)
                and auth_id
                and isinstance(workspace, str)
                and workspace
                and isinstance(key_hash, str)
                and key_hash
            ):
                raise Refused(f"{what}: a row without its authorization, workspace, or key_hash")
            estimate = _canonical_int64(estimate_raw)
            if estimate is None:
                raise Refused(f"{what}: a row without a canonical INT64 estimated_microdollars")
            for optional in (
                reservation_id,
                fingerprint,
                idempotency_key,
                lease_mark,
                payload_lease_mark,
                lease,
                envelope,
                end_of_life,
            ):
                if optional is not None and not isinstance(optional, str):
                    raise Refused(f"{what}: a column value of the wrong type")
            if lease_mark is not None and lease_mark not in APART_LEASE_MARKS:
                raise Refused(f"{what}: unknown lease_mark {lease_mark!r}")
            if payload_lease_mark is not None and payload_lease_mark not in APART_LEASE_MARKS:
                raise Refused(f"{what}: unknown payload_lease_mark {payload_lease_mark!r}")
            lease_info = _parse_lease_fields(
                what=what,
                lease=lease,
                state=state,
                close_kind=close_kind,
                expiry=expiry,
                closed_at=closed_at,
                lease_commit_version_raw=lease_commit_version_raw,
                required=False,
            )
            entry = {
                "workspace_id": workspace,
                "key_hash": key_hash,
                "reservation_id": reservation_id,
                "estimated_microdollars": estimate,
                "idempotency_fingerprint": fingerprint,
                "idempotency_key": idempotency_key,
                "lease_mark": lease_mark,
                "payload_lease_mark": payload_lease_mark,
                "lease_id": lease,
                "envelope": envelope,
                "end_of_life": end_of_life,
                "state": lease_info["state"] if lease_info else None,
                "close_kind": lease_info["close_kind"] if lease_info else None,
                "expiry": lease_info["expiry"] if lease_info else None,
                "closed_at": lease_info["closed_at"] if lease_info else None,
                "lease_commit_version": lease_info["lease_commit_version"] if lease_info else None,
            }
            if auth_id in out:
                raise Refused(f"{what}: duplicate or conflicting rows for one authorization")
            out[auth_id] = entry
    return out


ApartLeaseSnapshots = dict[tuple[str, str], dict[str, Any]]
ApartWinners = dict[tuple[str, str, str], dict[int, tuple[dict[str, Any], tuple[dt.datetime, int] | None]]]
ApartDrainReaps = dict[tuple[str, str, str, str], dict[str, Any]]


def _classify_winner_record_id(winner: Mapping[str, Any], lease_auth: str) -> tuple[str, int | None]:
    """Validate a winner's record_id against Go's owner, adoption, and drain
    formats (fastpath/internal/auditor/member.go:426-463,
    frontdoor/frontdoor.go:739-746, record/record.go:363-375).
    Returns ('drain', None), ('owner_seq', seq), or ('adopted', None)."""
    kind = winner.get("kind")
    record_id = winner.get("record_id")
    if not isinstance(kind, str) or kind not in APART_WINNER_KINDS:
        raise Refused(f"unknown winner kind {kind!r}")
    if not isinstance(record_id, str) or not record_id:
        raise Refused("winner is missing its record_id")
    if winner.get("from_drain"):
        if kind not in APART_DRAIN_WINNER_KINDS:
            raise Refused(f"a from_drain winner cannot have kind {kind!r}")
        if kind == "settle":
            if _DRAIN_SETTLE_ID.fullmatch(record_id) is None:
                raise Refused("from_drain settle winner carries an invalid record_id")
        elif kind == "refund":
            if _DRAIN_REFUND_ID.fullmatch(record_id) is None:
                raise Refused("from_drain refund winner carries an invalid record_id")
        elif record_id != f"reap-{lease_auth}":
            raise Refused("from_drain reap winner carries an invalid record_id")
        return "drain", None
    if record_id.startswith("o"):
        seq = _canonical_int64(record_id[1:])
        if seq is not None and seq >= 1:
            return "owner_seq", seq
    if kind == "release":
        raise Refused("release winner must carry a canonical o<seq> owner record_id")
    if kind == "reap":
        raise Refused("owner reap winner must carry a canonical o<seq> owner record_id")
    if kind == "settle" and _DRAIN_SETTLE_ID.fullmatch(record_id) is not None:
        return "adopted", None
    if kind == "refund" and _DRAIN_REFUND_ID.fullmatch(record_id) is not None:
        return "adopted", None
    raise Refused(f"owner {kind} winner carries an invalid record_id")


def _winner_reap_snap_seq(winner: Mapping[str, Any]) -> int | None:
    """Return the positive heartbeat snapshot owner sequence from a reap
    winner's decoded work, if present and valid."""
    if winner.get("kind") != "reap":
        return None
    work = _decode_work(winner.get("work"))
    return work.snap if work is not None and work.snap is not None and work.snap > 0 else None


def _expected_pack_count(snapshot: Mapping[str, Any]) -> int:
    """How many commits the lease has had: each stored one pack at most."""
    lease_ver = snapshot["lease_commit_version"]
    assert type(lease_ver) is int
    if snapshot["state"] == "closed" and snapshot["close_kind"] == "auditor":
        return lease_ver - 1
    return lease_ver


def _empty_commits(
    occupied: Iterable[int],
    snapshot: Mapping[str, Any] | None,
    *,
    max_owner: int | None,
    min_drain: int | None,
) -> tuple[dict[int, int], int]:
    """The commits without a winner, in the gaps that the versions with one leave:
    how many numbers of the owner's each gap took, by the version after it (the
    last gap's by the lease's version plus one), and how many commits after the
    owner's last winner may have taken none. Counted, never listed: the export
    names the lease's version, which may be any."""
    taken: dict[int, int] = {}
    trailing = 0
    if snapshot is None:
        return taken, trailing
    last = _expected_pack_count(snapshot)
    versions = sorted(set(occupied))
    if versions and not 1 <= versions[0] <= versions[-1] <= last:
        raise Refused("a pack with commit_version outside its lease_commit_version bound")
    previous = 0
    for version in [*versions, last + 1]:
        first, end = previous + 1, version - 1
        previous = version
        if end < first:
            continue
        if min_drain is not None and end > min_drain:
            raise Refused("empty pack cannot appear after a drain-winner pack")
        numbered = end if snapshot["state"] == "open" else min(end, (max_owner or 0) - 1)
        taken[version] = max(0, numbered - first + 1)
        trailing += end - first + 1 - taken[version]
    return taken, trailing


def _check_lease_owner_sequences(
    winners: ApartWinners,
    drain_reaps: ApartDrainReaps,
    *,
    lease_snapshots: ApartLeaseSnapshots | None = None,
    pack_orders: Mapping[tuple[str, str], Mapping[int, Sequence[tuple[str, Mapping[str, Any]]]]] | None = None,
) -> None:
    """Enforce per-lease winner kind, record_id format, sequence uniqueness,
    adoption and empty-owner-pack sequence-space reservation, listing history
    bounds (leaving room for a handoff chunk when required), commit-version
    ordering, and drain-boundary separation (fastpath/schema/fastpath.sql:485,
    record/record.go:363-375, owner/adopt.go:315-325, owner/handoff.go:141-166,
    205-230, owner/requests.go:748-767, frontdoor/frontdoor.go:739-746,
    auditor/member.go:426-463,655-706,729-732,870-883,905-915,975-1003,
    auditor/runtime.go:1263-1264, store/commit.go:575,586)."""
    claimed: dict[tuple[str, str, int], tuple[str, str, int | None]] = {}
    blocked: dict[tuple[str, str], set[int]] = {}
    owner_items_by_pack: dict[tuple[str, str], dict[int, list[int | None]]] = {}
    drain_versions: dict[tuple[str, str], set[int]] = {}
    max_owner_ver: dict[tuple[str, str], int] = {}
    min_drain_ver: dict[tuple[str, str], int] = {}
    drain_reap_leases: set[tuple[str, str]] = set()
    lease_snap_seqs: dict[tuple[str, str], set[int]] = {}

    def claim(lease_key: tuple[str, str], seq: int, role: str, auth: str, version: int | None) -> None:
        key = (lease_key[0], lease_key[1], seq)
        entry = (role, auth, version)
        prior = claimed.get(key)
        if prior is None:
            claimed[key] = entry
            if role != "terminal":
                blocked.setdefault(lease_key, set()).add(seq)
            return
        if role == "hb" and prior == entry:
            return
        raise Refused("conflicting owner sequence claims on one lease")

    if lease_snapshots is not None:
        for lease_key, snapshot in lease_snapshots.items():
            listed_seq = snapshot.get("holds_listed_seq")
            if type(listed_seq) is int and listed_seq >= 1:
                claim(lease_key, listed_seq, "listed", "", None)

    for (ws, lease, auth), packs in winners.items():
        lease_key = (ws, lease)
        for version, (winner, _done) in packs.items():
            kind = winner["kind"]
            if kind in {"refund", "release"} and winner["charge"] != 0:
                raise Refused(f"{kind} winner carries a non-zero charge")
            id_kind, owner_seq = _classify_winner_record_id(winner, auth)
            if id_kind == "drain":
                drain_versions.setdefault(lease_key, set()).add(version)
                prev_min = min_drain_ver.get(lease_key)
                if prev_min is None or version < prev_min:
                    min_drain_ver[lease_key] = version
            else:
                prev_max = max_owner_ver.get(lease_key)
                if prev_max is None or version > prev_max:
                    max_owner_ver[lease_key] = version
                if owner_seq is not None:
                    claim(lease_key, owner_seq, "terminal", auth, version)
                if pack_orders is None:
                    owner_items_by_pack.setdefault(lease_key, {}).setdefault(version, []).append(owner_seq)
            snap_seq = _winner_reap_snap_seq(winner)
            if snap_seq is not None:
                lease_snap_seqs.setdefault(lease_key, set()).add(snap_seq)
                if snap_seq != owner_seq:
                    claim(lease_key, snap_seq, "hb", auth, None)

    for (ws, lease, auth, _rid), drain_row in drain_reaps.items():
        lease_key = (ws, lease)
        drain_reap_leases.add(lease_key)
        snap_seq = drain_row.get("snapshot_owner_seq")
        if type(snap_seq) is int and snap_seq > 0:
            lease_snap_seqs.setdefault(lease_key, set()).add(snap_seq)
            claim(lease_key, snap_seq, "hb", auth, None)

    for lease_key, drain_v in min_drain_ver.items():
        owner_v = max_owner_ver.get(lease_key)
        if owner_v is not None and owner_v >= drain_v:
            raise Refused("owner winner cannot appear in or after a drain-winner pack")

    owner_seq_limits: dict[tuple[str, str], int] = {}
    listed_seqs: dict[tuple[str, str], int] = {}
    boundary_seqs: dict[tuple[str, str], int] = {}
    gap_limits: dict[tuple[str, str], int] = {}
    needs_chunk: set[tuple[str, str]] = set()
    if lease_snapshots is not None:
        for lease_key, snapshot in lease_snapshots.items():
            listed_seq = snapshot.get("holds_listed_seq")
            if type(listed_seq) is int and listed_seq >= 1:
                listed_seqs[lease_key] = listed_seq
                has_drain = lease_key in min_drain_ver or lease_key in drain_reap_leases
                open_holds = snapshot.get("open_holds")
                hold_count = snapshot.get("hold_count")
                has_open_holds = bool(open_holds) or (type(hold_count) is int and hold_count > 0)
                has_remaining = has_drain or has_open_holds
                if has_remaining:
                    needs_chunk.add(lease_key)
                limit = listed_seq - 2 if has_remaining else listed_seq - 1
                if limit < 0:
                    raise Refused("holds_listed_seq leaves no room for a required handoff chunk")
                owner_seq_limits[lease_key] = limit
                for snap_seq in lease_snap_seqs.get(lease_key, ()):
                    if snap_seq > limit:
                        raise Refused("heartbeat snapshot sequence must precede holds_listed_seq")
            boundary_seq = snapshot.get("boundary_seq")
            if type(boundary_seq) is int and boundary_seq >= 0:
                boundary_seqs[lease_key] = boundary_seq
                for snap_seq in lease_snap_seqs.get(lease_key, ()):
                    if snap_seq > boundary_seq:
                        raise Refused("heartbeat snapshot sequence exceeds boundary_seq")
            gap_seq = snapshot.get("gap_seq")
            if type(gap_seq) is int and gap_seq >= 2:
                max_pre_gap = gap_seq - 2
                gap_limits[lease_key] = max_pre_gap
                for snap_seq in lease_snap_seqs.get(lease_key, ()):
                    if snap_seq > max_pre_gap:
                        raise Refused("heartbeat snapshot sequence reaches gap_seq")

    leases_to_check = set(owner_items_by_pack) | set(drain_versions) | set(pack_orders or {}) | set(lease_snapshots or {})

    for lease_key in leases_to_check:
        lease_snap = lease_snapshots.get(lease_key) if lease_snapshots is not None else None
        blocked_seqs = blocked.get(lease_key, set())
        seq_limit = owner_seq_limits.get(lease_key)
        boundary_limit = boundary_seqs.get(lease_key)
        gap_limit = gap_limits.get(lease_key)
        lease_max_owner = max_owner_ver.get(lease_key)
        lease_min_drain = min_drain_ver.get(lease_key)
        min_seq = 0
        # A commit with no winner stores no pack (commit.go; the releases before
        # stored an empty one), and took a number of the owner's all the same.
        occupied: set[int]
        if pack_orders is not None:
            ordered_by_version = {v: entries for v, entries in pack_orders.get(lease_key, {}).items() if entries}
            occupied = set(ordered_by_version)
        else:
            items_by_version = owner_items_by_pack.get(lease_key, {})
            lease_drains = drain_versions.get(lease_key, set())
            occupied = set(items_by_version) | lease_drains
        taken_before, trailing_empty = _empty_commits(
            occupied, lease_snap, max_owner=lease_max_owner, min_drain=lease_min_drain,
        )

        if pack_orders is not None:
            for version in sorted(ordered_by_version):
                min_seq += taken_before.get(version, 0)
                pack_start_seq = min_seq
                for ordered_auth, ordered_winner in ordered_by_version[version]:
                    id_kind, owner_seq = _classify_winner_record_id(ordered_winner, ordered_auth)
                    if id_kind == "drain":
                        continue
                    if owner_seq is not None:
                        if owner_seq <= pack_start_seq:
                            raise Refused("owner terminal sequences must strictly increase with commit_version")
                        if owner_seq <= min_seq:
                            raise Refused("owner terminal sequences must strictly increase within a pack")
                        if seq_limit is not None and owner_seq > seq_limit:
                            raise Refused("owner terminal sequence must precede holds_listed_seq")
                        if boundary_limit is not None and owner_seq > boundary_limit:
                            raise Refused("owner terminal sequence exceeds boundary_seq")
                        if gap_limit is not None and owner_seq > gap_limit:
                            raise Refused("owner terminal sequence reaches gap_seq")
                        min_seq = owner_seq
                    else:
                        cand = min_seq + 1
                        while cand in blocked_seqs:
                            cand += 1
                        if cand >= (1 << 63):
                            raise Refused("owner terminal sequences exceed INT64 range")
                        if seq_limit is not None and cand > seq_limit:
                            raise Refused("adopted owner sequence must precede holds_listed_seq")
                        if boundary_limit is not None and cand > boundary_limit:
                            raise Refused("adopted owner sequence exceeds boundary_seq")
                        if gap_limit is not None and cand > gap_limit:
                            raise Refused("adopted owner sequence reaches gap_seq")
                        min_seq = cand
        else:
            for version in sorted(occupied):
                min_seq += taken_before.get(version, 0)
                if version in lease_drains:
                    continue
                items = items_by_version[version]
                explicit = [x for x in items if x is not None]
                adopted_count = sum(1 for x in items if x is None)
                if explicit and min(explicit) <= min_seq:
                    raise Refused("owner terminal sequences must strictly increase with commit_version")
                if explicit and seq_limit is not None and max(explicit) > seq_limit:
                    raise Refused("owner terminal sequence must precede holds_listed_seq")
                if explicit and boundary_limit is not None and max(explicit) > boundary_limit:
                    raise Refused("owner terminal sequence exceeds boundary_seq")
                if explicit and gap_limit is not None and max(explicit) > gap_limit:
                    raise Refused("owner terminal sequence reaches gap_seq")
                used = blocked_seqs | set(explicit)
                last_placed = min_seq
                for _ in range(adopted_count):
                    cand = last_placed + 1
                    while cand in used:
                        cand += 1
                    if cand >= (1 << 63):
                        raise Refused("owner terminal sequences exceed INT64 range")
                    if seq_limit is not None and cand > seq_limit:
                        raise Refused("adopted owner sequence must precede holds_listed_seq")
                    if boundary_limit is not None and cand > boundary_limit:
                        raise Refused("adopted owner sequence exceeds boundary_seq")
                    if gap_limit is not None and cand > gap_limit:
                        raise Refused("adopted owner sequence reaches gap_seq")
                    last_placed = cand
                    used.add(cand)
                min_seq = max(max(explicit, default=0), last_placed)

        min_seq += sum(took for version, took in taken_before.items() if version not in occupied)
        if min_seq >= (1 << 63):
            raise Refused("owner terminal sequences exceed INT64 range")

        if lease_key in listed_seqs:
            # Without remaining holds at listing, a final checkpoint at
            # holds_listed_seq may be followed by at most one empty manifest
            # (owner/spanner.go:216-243, owner/handoff.go:148-155,204-230);
            # with drain evidence or remaining open holds, holds_listed_seq is
            # the nonempty handoff's manifest and no owner record follows.
            max_listed_seq = listed_seqs[lease_key] if lease_key in needs_chunk else listed_seqs[lease_key] + 1
            if min_seq + max(0, trailing_empty - 1) > max_listed_seq:
                raise Refused("empty owner packs exceed holds_listed_seq")
        if boundary_limit is not None and min_seq + max(0, trailing_empty - 1) > boundary_limit:
            raise Refused("empty owner packs exceed boundary_seq")
        if gap_limit is not None and min_seq > gap_limit:
            raise Refused("owner packs reach gap_seq")


def _earliest_expiry_at_or_after(
    win_lease: Mapping[str, Any],
    auth_rows: Sequence[Mapping[str, Any]],
    version: int,
) -> tuple[dt.datetime, int]:
    """Return the earliest lease expiry across all observed lease snapshots
    whose lease_commit_version already includes `version` (store/commit.go:
    639-641,805-814)."""
    expiries = [win_lease["expiry"]]
    for snap in auth_rows:
        if snap["lease_commit_version"] >= version:
            expiries.append(snap["expiry"])
    return min(expiries)


def _check_lease_packs_and_boundary(
    lease_snapshots: ApartLeaseSnapshots,
    winners: ApartWinners,
    drain_reaps: ApartDrainReaps,
    *,
    max_open_by_lease: Mapping[tuple[str, str], int] | None = None,
    auth_rows_by_lease: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]] | None = None,
) -> None:
    """Enforce listed-lease consistency, boundary/gap/drain completeness,
    completed-pack pending work, settle publish bounds, and feasible boundary
    commit existence (fastpath/internal/store/lease.go:308,393-394,
    auditor/member.go:838-883,907-910, store/commit.go:581-590,883-885,
    store/reap.go:87-90,147-149, store/close.go:47-54,82-86,163-189,
    auditor/pending.go:530-566, frontdoor/frontdoor.go:705-732,
    owner/requests.go:650,764)."""
    max_owner_ver: dict[tuple[str, str], int] = {}
    min_drain_ver: dict[tuple[str, str], int] = {}
    winner_done_by_lease: dict[tuple[str, str], dict[int, tuple[dt.datetime, int] | None]] = {}
    zero_drain_reap_leases: set[tuple[str, str]] = set()
    drain_reap_leases: set[tuple[str, str]] = set()

    for (ws, lease, auth, _rid), drain_row in drain_reaps.items():
        lease_key = (ws, lease)
        drain_reap_leases.add(lease_key)
        lease_snap = lease_snapshots.get(lease_key)
        if lease_snap is not None:
            drain_auths = lease_snap.get("drain_auths")
            if isinstance(drain_auths, (set, frozenset)) and auth not in drain_auths:
                raise Refused("drain_reap row authorization is missing from drain_auth rows")
        if drain_row.get("snapshot_owner_seq") == 0:
            zero_drain_reap_leases.add(lease_key)

    for (ws, lease, auth), packs in winners.items():
        lease_key = (ws, lease)
        lease_snap = lease_snapshots.get(lease_key)
        listed = lease_snap is not None and lease_snap.get("holds_listed_seq") is not None
        if lease_snap is not None:
            open_holds = lease_snap.get("open_holds")
            if isinstance(open_holds, (set, frozenset)) and auth in open_holds:
                raise Refused("stored winner still has a row in tr_lease_hold")
        for version, (w, done_at) in packs.items():
            id_kind, _owner_seq = _classify_winner_record_id(w, auth)
            if lease_snap is not None and (w["from_drain"] or id_kind == "adopted"):
                drain_auths = lease_snap.get("drain_auths")
                if isinstance(drain_auths, (set, frozenset)) and auth not in drain_auths:
                    raise Refused("drain or adopted winner authorization is missing from drain_auth rows")
            if done_at is not None:
                if not _valid_completed_winner_work(w, listed=listed):
                    raise Refused("completed pack winner lacks valid version-1 pending work")
                if w["kind"] == "settle":
                    work = _decode_work(w.get("work"))
                    if work is not None and work.acked is not None:
                        if _delta_ns(work.acked, done_at) > APART_SKEW_SECONDS * 1_000_000_000:
                            raise Refused("settle publish interval extends past work_done_at")
                        if (
                            lease_snap is not None
                            and lease_snap["state"] == "closed"
                            and lease_snap["close_kind"] == "auditor"
                            and _delta_ns(work.acked, lease_snap["closed_at"]) > APART_SKEW_SECONDS * 1_000_000_000
                        ):
                            raise Refused("settle publish interval extends past auditor lease closed_at")
                        if not w["from_drain"] and lease_snap is not None:
                            earliest_exp = _earliest_expiry_at_or_after(
                                lease_snap,
                                auth_rows_by_lease.get(lease_key, ()) if auth_rows_by_lease is not None else (),
                                version,
                            )
                            # frontdoor/frontdoor.go:705-732 awaits publication before
                            # submitting the terminal, and owner/requests.go:650,764
                            # checks owner_clock + Skew < expiry (so true time < expiry,
                            # and frontdoor_clock <= true time + Skew < expiry + Skew).
                            if _delta_ns(work.acked, earliest_exp) >= APART_SKEW_SECONDS * 1_000_000_000:
                                raise Refused("owner settle publish interval cannot reach or pass lease expiry plus Skew")
            lease_done = winner_done_by_lease.setdefault(lease_key, {})
            if version in lease_done and lease_done[version] != done_at:
                raise Refused("conflicting work_done_at values within one pack")
            lease_done[version] = done_at
            if w["from_drain"]:
                prev_min = min_drain_ver.get(lease_key)
                if prev_min is None or version < prev_min:
                    min_drain_ver[lease_key] = version
                if w["kind"] == "reap":
                    work = _decode_work(w.get("work"))
                    if work is not None and (work.snap is None or work.snap == 0):
                        zero_drain_reap_leases.add(lease_key)
            else:
                prev_max = max_owner_ver.get(lease_key)
                if prev_max is None or version > prev_max:
                    max_owner_ver[lease_key] = version

    for lease_key, snapshot in lease_snapshots.items():
        if "holds_listed_seq" not in snapshot:
            raise Refused("winners input lacks holds_listed_seq")
        listed_seq = snapshot["holds_listed_seq"]
        if listed_seq is not None and (type(listed_seq) is not int or listed_seq < 1):
            raise Refused("winners input has an invalid holds_listed_seq")
        if listed_seq is not None and snapshot["lease_commit_version"] < 1:
            raise Refused("a lease with holds_listed_seq must have lease_commit_version >= 1")
        if lease_key in zero_drain_reap_leases and listed_seq is None:
            raise Refused("a zero drain reap requires a listed lease with non-null holds_listed_seq")
        if "boundary_seq" not in snapshot:
            raise Refused("winners input lacks boundary_seq")
        boundary_seq = snapshot["boundary_seq"]
        if boundary_seq is not None and (type(boundary_seq) is not int or boundary_seq < 0):
            raise Refused("winners input has an invalid boundary_seq")
        if "gap_seq" not in snapshot:
            raise Refused("winners input lacks gap_seq")
        gap_seq = snapshot["gap_seq"]
        if gap_seq is not None and (type(gap_seq) is not int or gap_seq < 2):
            raise Refused("winners input has an invalid gap_seq")
        if "open_holds" not in snapshot:
            raise Refused("winners input lacks open_holds")
        open_holds = snapshot["open_holds"]
        if not isinstance(open_holds, (set, frozenset)):
            raise Refused("winners input has an invalid open_holds")
        if "drain_auths" not in snapshot:
            raise Refused("winners input lacks drain_auths")
        drain_auths = snapshot["drain_auths"]
        if not isinstance(drain_auths, (set, frozenset)):
            raise Refused("winners input has an invalid drain_auths")

        state = snapshot["state"]
        close_kind = snapshot["close_kind"]
        lease_ver = snapshot["lease_commit_version"]
        if state == "open" and boundary_seq is not None:
            raise Refused("an open lease cannot have a non-null boundary_seq")
        if boundary_seq is not None and lease_ver < 1:
            raise Refused("a lease with boundary_seq must have lease_commit_version >= 1")
        if boundary_seq is not None and gap_seq is not None:
            raise Refused("a lease cannot have both boundary_seq and gap_seq")
        if boundary_seq is not None and listed_seq is not None and listed_seq > boundary_seq:
            raise Refused("holds_listed_seq cannot exceed boundary_seq")
        if gap_seq is not None and listed_seq is not None and listed_seq >= gap_seq - 1:
            raise Refused("holds_listed_seq cannot reach gap_seq")
        if state == "closed" and close_kind == "auditor":
            if open_holds:
                raise Refused("auditor-closed lease still has rows in tr_lease_hold")
            for d_auth in drain_auths:
                if (lease_key[0], lease_key[1], d_auth) not in winners:
                    raise Refused("auditor-closed lease has an undecided authorization in tr_lease_drain")
        expiry = snapshot["expiry"]
        if state == "closed" and close_kind == "auditor":
            if lease_ver < 2:
                raise Refused("winners input shows auditor close below lease_commit_version 2")
            if _delta_ns(snapshot["closed_at"], expiry) < APART_FENCE_SECONDS * 1_000_000_000:
                raise Refused("winners input shows auditor close before expiry plus fence")
            # fastpath/internal/store/close.go:49-54 and auditor/runtime.go:844-861:
            # every unlisted lease must wait until expiry + MaxLife + Grace (2h21m)
            # before the auditor can close it, regardless of whether any authorization won.
            if listed_seq is None and _delta_ns(snapshot["closed_at"], expiry) < APART_CLOSED_MIN_SECONDS * 1_000_000_000:
                raise Refused("auditor-closed unlisted lease closed before expiry plus 2h21m")
        expected_packs = lease_ver - 1 if state == "closed" and close_kind == "auditor" else lease_ver
        drain_v = min_drain_ver.get(lease_key)
        has_drain_reap = lease_key in drain_reap_leases
        needs_boundary = (state == "closed" and close_kind == "auditor") or drain_v is not None or has_drain_reap
        if not needs_boundary:
            continue
        if state == "open":
            raise Refused("a lease with drain evidence or auditor close cannot be open")
        if gap_seq is not None:
            raise Refused("a lease with drain evidence or auditor close cannot have a non-null gap_seq")
        if boundary_seq is None:
            raise Refused("a lease with drain evidence or auditor close must have a non-null boundary_seq")
        max_open = max_open_by_lease.get(lease_key) if max_open_by_lease is not None else None
        if state == "closed" and close_kind == "auditor" and max_open is not None and lease_ver < max_open + 2:
            raise Refused("winners input shows auditor close without advancing lease_commit_version")
        lo = 1
        if max_open is not None:
            lo = max(lo, max_open + 1)
        owner_v = max_owner_ver.get(lease_key)
        if owner_v is not None:
            lo = max(lo, owner_v)
        hi = expected_packs
        if drain_v is not None:
            hi = min(hi, drain_v - 1)
        if lo > hi:
            raise Refused("a lease has no commit version that can hold the boundary commit")
        done_map: dict[int, tuple[dt.datetime, int] | None] = dict(snapshot.get("pack_done_at", {}))
        for version, done_at in winner_done_by_lease.get(lease_key, {}).items():
            if version in done_map and done_map[version] != done_at:
                raise Refused("conflicting work_done_at values for one pack")
            done_map[version] = done_at
        # Every pack at or after the boundary commit was committed after the
        # fence tick, so a feasible boundary commit exists in [lo, hi] iff
        # every pack in [hi, expected_packs] finished no earlier than expiry +
        # fence or is still pending.
        for version in range(hi, expected_packs + 1):
            done_at = done_map.get(version)
            if done_at is not None and _delta_ns(done_at, expiry) < APART_FENCE_SECONDS * 1_000_000_000:
                if version == hi:
                    raise Refused("boundary pack work_done_at cannot be before lease expiry plus fence")
                raise Refused("a from_drain winner work_done_at cannot be before lease expiry plus fence")


def read_apart_winners(
    files: Sequence[tuple[str, str]],
) -> tuple[ApartLeaseSnapshots, ApartWinners, ApartDrainReaps]:
    """Read batched lease, pack, and drain-reap answers for heartbeat-apart,
    binding pack enumeration to each lease's state and commit version and
    decoding every pack strictly as Go decodePackStrict does."""
    lease_snapshots: ApartLeaseSnapshots = {}
    zero_pack_leases: set[tuple[str, str]] = set()
    seen_packs: set[tuple[str, str, int]] = set()
    packs_by_lease: dict[tuple[str, str], set[int]] = {}
    holds_by_lease: dict[tuple[str, str], set[str]] = {}
    drain_auths_by_lease: dict[tuple[str, str], set[str]] = {}
    pack_done_by_lease: dict[tuple[str, str], dict[int, tuple[dt.datetime, int] | None]] = {}
    pack_orders: dict[tuple[str, str], dict[int, list[tuple[str, Mapping[str, Any]]]]] = {}
    winners: ApartWinners = {}
    drain_reaps: ApartDrainReaps = {}
    seen_drain_reap_auths: set[tuple[str, str, str]] = set()

    for what, text in files:
        rows = _read_result_set(
            text,
            what,
            APART_WINNER_COLUMNS,
            columns_error=f"{what}: not an answer of the heartbeat-apart winners read",
        )
        for row in rows:
            (
                row_kind,
                workspace,
                lease,
                state,
                close_kind,
                expiry,
                closed_at,
                lease_commit_version_raw,
                holds_listed_seq_raw,
                boundary_seq_raw,
                gap_seq_raw,
                pack_count_raw,
                hold_count_raw,
                drain_auth_count_raw,
                commit_version,
                winner_count_raw,
                pack_b64,
                work_done_at,
                drain_auth,
                drain_record_id,
                drain_charge_raw,
                drain_estimate_raw,
                drain_raise_raw,
                drain_digest_b64,
                drain_money_b64,
                drain_snap_seq_raw,
                drain_cause,
            ) = row
            if not (isinstance(workspace, str) and workspace and isinstance(lease, str) and lease):
                raise Refused(f"{what}: a winner row without its lease")
            lease_key = (workspace, lease)
            if row_kind == "hold":
                if any(
                    v is not None
                    for v in (
                        state,
                        close_kind,
                        expiry,
                        closed_at,
                        lease_commit_version_raw,
                        holds_listed_seq_raw,
                        boundary_seq_raw,
                        gap_seq_raw,
                        pack_count_raw,
                        hold_count_raw,
                        drain_auth_count_raw,
                        commit_version,
                        winner_count_raw,
                        pack_b64,
                        work_done_at,
                        drain_record_id,
                        drain_charge_raw,
                        drain_estimate_raw,
                        drain_raise_raw,
                        drain_digest_b64,
                        drain_money_b64,
                        drain_snap_seq_raw,
                        drain_cause,
                    )
                ):
                    raise Refused(f"{what}: non-hold fields present on a hold row")
                if not isinstance(drain_auth, str) or _lease_of_auth_id(drain_auth) != lease:
                    raise Refused(f"{what}: hold row authorization does not belong to its lease")
                lease_holds = holds_by_lease.setdefault(lease_key, set())
                if drain_auth in lease_holds:
                    raise Refused(f"{what}: duplicate hold row for one authorization")
                lease_holds.add(drain_auth)
                continue
            if row_kind == "drain_auth":
                if any(
                    v is not None
                    for v in (
                        state,
                        close_kind,
                        expiry,
                        closed_at,
                        lease_commit_version_raw,
                        holds_listed_seq_raw,
                        boundary_seq_raw,
                        gap_seq_raw,
                        pack_count_raw,
                        hold_count_raw,
                        drain_auth_count_raw,
                        commit_version,
                        winner_count_raw,
                        pack_b64,
                        work_done_at,
                        drain_record_id,
                        drain_charge_raw,
                        drain_estimate_raw,
                        drain_raise_raw,
                        drain_digest_b64,
                        drain_money_b64,
                        drain_snap_seq_raw,
                        drain_cause,
                    )
                ):
                    raise Refused(f"{what}: non-drain_auth fields present on a drain_auth row")
                if not isinstance(drain_auth, str) or _lease_of_auth_id(drain_auth) != lease:
                    raise Refused(f"{what}: drain_auth row authorization does not belong to its lease")
                lease_drain_auths = drain_auths_by_lease.setdefault(lease_key, set())
                if drain_auth in lease_drain_auths:
                    raise Refused(f"{what}: duplicate drain_auth row for one authorization")
                lease_drain_auths.add(drain_auth)
                continue
            if row_kind == "drain_reap":
                if any(
                    v is not None
                    for v in (
                        state,
                        close_kind,
                        expiry,
                        closed_at,
                        lease_commit_version_raw,
                        holds_listed_seq_raw,
                        boundary_seq_raw,
                        gap_seq_raw,
                        pack_count_raw,
                        hold_count_raw,
                        drain_auth_count_raw,
                        commit_version,
                        winner_count_raw,
                        pack_b64,
                        work_done_at,
                    )
                ):
                    raise Refused(f"{what}: pack fields present on a drain_reap row")
                if not isinstance(drain_auth, str) or _lease_of_auth_id(drain_auth) != lease:
                    raise Refused(f"{what}: drain_reap row authorization does not belong to its lease")
                if not isinstance(drain_record_id, str) or not drain_record_id:
                    raise Refused(f"{what}: drain_reap row missing record_id")
                d_charge = _canonical_int64(drain_charge_raw)
                d_estimate = _canonical_int64(drain_estimate_raw)
                d_raise = _canonical_int64(drain_raise_raw)
                d_snap_seq = _canonical_int64(drain_snap_seq_raw)
                if None in (d_charge, d_estimate, d_raise, d_snap_seq):
                    raise Refused(f"{what}: drain_reap row has non-canonical INT64 fields")
                d_digest: bytes | None = None
                if drain_digest_b64 is not None:
                    if not isinstance(drain_digest_b64, str):
                        raise Refused(f"{what}: drain_reap row record_digest is not base64")
                    d_digest = _decode_std_b64(drain_digest_b64)
                    if d_digest is None:
                        raise Refused(f"{what}: drain_reap row record_digest is invalid base64")
                if not isinstance(drain_money_b64, str):
                    raise Refused(f"{what}: drain_reap row money is missing or not base64")
                d_money = _decode_std_b64(drain_money_b64)
                if d_money is None:
                    raise Refused(f"{what}: drain_reap row money is invalid base64")
                if not isinstance(drain_cause, str) or not drain_cause:
                    raise Refused(f"{what}: drain_reap row missing cause")
                d_auth_key = (workspace, lease, drain_auth)
                d_key = (workspace, lease, drain_auth, drain_record_id)
                if d_key in drain_reaps or d_auth_key in seen_drain_reap_auths:
                    raise Refused(f"{what}: duplicate drain_reap row for one authorization")
                seen_drain_reap_auths.add(d_auth_key)
                drain_reaps[d_key] = {
                    "charge": d_charge,
                    "estimate": d_estimate,
                    "door_raise": d_raise,
                    "record_digest": d_digest,
                    "money": d_money,
                    "snapshot_owner_seq": d_snap_seq,
                    "cause": drain_cause,
                }
                continue
            if row_kind != "pack":
                raise Refused(f"{what}: unknown winners row_kind {row_kind!r}")
            if any(
                v is not None
                for v in (
                    drain_auth,
                    drain_record_id,
                    drain_charge_raw,
                    drain_estimate_raw,
                    drain_raise_raw,
                    drain_digest_b64,
                    drain_money_b64,
                    drain_snap_seq_raw,
                    drain_cause,
                )
            ):
                raise Refused(f"{what}: drain_reap fields present on a pack row")
            lease_info = _parse_lease_fields(
                what=what,
                lease=lease,
                state=state,
                close_kind=close_kind,
                expiry=expiry,
                closed_at=closed_at,
                lease_commit_version_raw=lease_commit_version_raw,
                required=True,
            )
            assert lease_info is not None
            holds_listed_seq: int | None = None
            if holds_listed_seq_raw is not None:
                holds_listed_seq = _canonical_int64(holds_listed_seq_raw)
                if holds_listed_seq is None or holds_listed_seq < 1:
                    raise Refused(f"{what}: a lease without a positive canonical INT64 holds_listed_seq")
                if lease_info["lease_commit_version"] < 1:
                    raise Refused(f"{what}: a lease with holds_listed_seq must have lease_commit_version >= 1")
            boundary_seq: int | None = None
            if boundary_seq_raw is not None:
                boundary_seq = _canonical_int64(boundary_seq_raw)
                if boundary_seq is None:
                    raise Refused(f"{what}: a lease without a canonical INT64 boundary_seq")
            gap_seq: int | None = None
            if gap_seq_raw is not None:
                gap_seq = _canonical_int64(gap_seq_raw)
                if gap_seq is None or gap_seq < 2:
                    raise Refused(f"{what}: a lease without a valid canonical INT64 gap_seq")
            pack_count = _canonical_int64(pack_count_raw)
            if pack_count is None:
                raise Refused(f"{what}: a lease without a canonical INT64 pack_count")
            hold_count = _canonical_int64(hold_count_raw)
            if hold_count is None:
                raise Refused(f"{what}: a lease without a canonical INT64 hold_count")
            drain_auth_count = _canonical_int64(drain_auth_count_raw)
            if drain_auth_count is None:
                raise Refused(f"{what}: a lease without a canonical INT64 drain_auth_count")
            snapshot = {
                **lease_info,
                "holds_listed_seq": holds_listed_seq,
                "boundary_seq": boundary_seq,
                "gap_seq": gap_seq,
                "pack_count": pack_count,
                "hold_count": hold_count,
                "drain_auth_count": drain_auth_count,
            }
            prior_snapshot = lease_snapshots.get(lease_key)
            if prior_snapshot is not None and prior_snapshot != snapshot:
                raise Refused(f"{what}: conflicting lease snapshot values for one lease")
            lease_snapshots[lease_key] = snapshot
            # A commit inserts one pack at most (commit.go), and auditor
            # closure advances commit_version by one without inserting a pack.
            expected_packs = _expected_pack_count(snapshot)
            if pack_count > expected_packs:
                raise Refused(f"{what}: pack_count exceeds lease_commit_version bound")
            if pack_count == 0:
                if any(v is not None for v in (commit_version, winner_count_raw, pack_b64, work_done_at)):
                    raise Refused(f"{what}: pack fields present for a zero-pack lease")
                if lease_key in zero_pack_leases:
                    raise Refused(f"{what}: duplicate zero-pack row for one lease")
                zero_pack_leases.add(lease_key)
                continue
            version = _canonical_int64(commit_version)
            if version is None or not (1 <= version <= expected_packs):
                raise Refused(f"{what}: a pack with commit_version outside its lease_commit_version bound")
            winner_count = _canonical_int64(winner_count_raw)
            if winner_count is None:
                raise Refused(f"{what}: a pack without a canonical INT64 winner_count")
            if not isinstance(pack_b64, str) or not pack_b64:
                raise Refused(f"{what}: a pack without base64 pack bytes")
            pack_bytes = _decode_std_b64(pack_b64)
            if pack_bytes is None:
                raise Refused(f"{what}: a pack with invalid base64 bytes")
            done = (
                _moment(work_done_at, error=f"{what}: invalid winner work_done_at timestamp")
                if work_done_at is not None
                else None
            )
            pack_key = (workspace, lease, version)
            if pack_key in seen_packs:
                raise Refused(f"{what}: duplicate pack row for one commit_version")
            seen_packs.add(pack_key)
            packs_by_lease.setdefault(lease_key, set()).add(version)
            pack_done_by_lease.setdefault(lease_key, {})[version] = done
            decoded_winners = _decode_pack_strict(pack_bytes, winner_count)
            if decoded_winners is None:
                raise Refused(f"{what}: malformed pack body rejected by strict pack decoder")
            pack_auths: set[str] = set()
            order_list = pack_orders.setdefault(lease_key, {}).setdefault(version, [])
            for w in decoded_winners:
                lease_auth = w["a"]
                if _lease_of_auth_id(lease_auth) != lease:
                    raise Refused(f"{what}: a winner whose authorization does not belong to its lease")
                if w["from_drain"]:
                    if lease_info["state"] == "open":
                        raise Refused(f"{what}: a from_drain winner on an open lease")
                    # fastpath/internal/store/commit.go:586-590,805-809: drain
                    # winners require a boundary stored by an earlier commit.
                    if version < 2:
                        raise Refused(f"{what}: a from_drain winner requires an earlier boundary commit")
                if lease_auth in pack_auths:
                    raise Refused(f"{what}: a pack decides one lease authorization twice")
                pack_auths.add(lease_auth)
                order_list.append((lease_auth, w))
                winners.setdefault((workspace, lease, lease_auth), {})[version] = (w, done)

    for ws, lease, auth, rid in drain_reaps:
        drain_lease = lease_snapshots.get((ws, lease))
        if drain_lease is None:
            raise Refused("drain_reap row names a lease missing from pack rows")
        # fastpath/internal/store/reap.go:87-90 requires a draining lease with
        # a stored boundary commit.
        if drain_lease["state"] == "open":
            raise Refused("drain_reap row names an open lease")
        if drain_lease["lease_commit_version"] < 1:
            raise Refused("drain_reap row names a lease with no boundary commit")
        auth_packs = winners.get((ws, lease, auth), {})
        if not auth_packs:
            # fastpath/internal/store/close.go forbids auditor close while any
            # drain row lacks a stored winner.
            if drain_lease["state"] == "closed" and drain_lease["close_kind"] == "auditor":
                raise Refused("auditor-closed lease has a drain_reap row with no stored winner")
            continue
        # A stored winner deletes the hold (commit.go:625-627), and Store.Reap
        # requires that hold and no earlier drain terminal (reap.go:95-135), so
        # a non-reap winner or mismatched drain winner cannot coexist with it.
        for w, _done in auth_packs.values():
            if w["kind"] != "reap":
                raise Refused("drain_reap row contradicts a non-reap stored winner")
            if w["from_drain"] and w["record_id"] != rid:
                raise Refused("drain_reap row does not match its drain reap winner")
        if (
            drain_lease["state"] == "closed"
            and drain_lease["close_kind"] == "auditor"
            and not any(
                w["from_drain"] and w["kind"] == "reap" and w["record_id"] == rid
                for w, _done in auth_packs.values()
            )
        ):
            raise Refused("auditor-closed lease has a drain_reap row without a matching drain reap winner")
    for lease_key in holds_by_lease:
        if lease_key not in lease_snapshots:
            raise Refused("hold row names a lease missing from pack rows")
    for lease_key in drain_auths_by_lease:
        if lease_key not in lease_snapshots:
            raise Refused("drain_auth row names a lease missing from pack rows")
    for lease_key, snapshot in lease_snapshots.items():
        if len(packs_by_lease.get(lease_key, set())) != snapshot["pack_count"]:
            raise Refused("winners input does not include every pack of a queried lease")
        lease_holds = holds_by_lease.get(lease_key, set())
        if len(lease_holds) != snapshot["hold_count"]:
            raise Refused("winners input does not include every hold row of a queried lease")
        lease_drain_auths = drain_auths_by_lease.get(lease_key, set())
        if len(lease_drain_auths) != snapshot["drain_auth_count"]:
            raise Refused("winners input does not include every drain authorization of a queried lease")
        snapshot["open_holds"] = frozenset(lease_holds)
        snapshot["drain_auths"] = frozenset(lease_drain_auths)
        snapshot["pack_done_at"] = pack_done_by_lease.get(lease_key, {})
    _check_lease_owner_sequences(
        winners,
        drain_reaps,
        lease_snapshots=lease_snapshots,
        pack_orders=pack_orders,
    )
    _check_lease_packs_and_boundary(lease_snapshots, winners, drain_reaps)
    return lease_snapshots, winners, drain_reaps


def _check_lease_binding(auth_row: Mapping[str, Any], win_lease: Mapping[str, Any]) -> None:
    """Bind the winners export's lease snapshot to the authorization export's
    lease state, closure, expiry, and commit version so an earlier winners read
    cannot stand for a closed lease."""
    a_state = auth_row["state"]
    w_state = win_lease["state"]
    a_ver = auth_row["lease_commit_version"]
    w_ver = win_lease["lease_commit_version"]
    if w_state == "closed" and win_lease["close_kind"] == "auditor":
        if w_ver < 2:
            raise Refused("winners input shows auditor close below lease_commit_version 2")
        if _delta_ns(win_lease["closed_at"], win_lease["expiry"]) < APART_FENCE_SECONDS * 1_000_000_000:
            raise Refused("winners input shows auditor close before expiry plus fence")
    if a_state == "closed":
        if (
            w_state != "closed"
            or win_lease["close_kind"] != auth_row["close_kind"]
            or win_lease["expiry"] != auth_row["expiry"]
            or win_lease["closed_at"] != auth_row["closed_at"]
            or w_ver != a_ver
        ):
            raise Refused("winners input does not match the closed lease snapshot in auths")
        return
    if _APART_STATE_ORDER[w_state] < _APART_STATE_ORDER[a_state]:
        raise Refused("winners input has an earlier lease state than auths")
    if w_ver < a_ver:
        raise Refused("winners input has an earlier lease_commit_version than auths")
    # fastpath/internal/store/lease.go:240-244: only open leases can renew.
    if a_state == "draining":
        if win_lease["expiry"] != auth_row["expiry"]:
            raise Refused("winners input changes expiry of a draining lease")
    elif win_lease["expiry"] < auth_row["expiry"]:
        raise Refused("winners input has an earlier lease expiry than auths")
    if w_state == "closed" and win_lease["close_kind"] == "auditor":
        min_ver = a_ver + 2 if a_state == "open" else a_ver + 1
        if w_ver < min_ver:
            raise Refused("winners input shows auditor close without advancing lease_commit_version")


def _check_auth_lease_snapshots(rows: Sequence[Mapping[str, Any]]) -> int | None:
    """Check cross-batch open-snapshot consistency across authorization rows
    for one lease (lease.go:240-244,307-311,362-365, commit.go:805) and return
    the highest open lease_commit_version observed, if any."""
    open_rows = [r for r in rows if r["state"] == "open"]
    if not open_rows:
        return None
    for r1 in open_rows:
        for r2 in open_rows:
            if r1["lease_commit_version"] < r2["lease_commit_version"] and r1["expiry"] > r2["expiry"]:
                raise Refused("open lease snapshots show expiry moving backward")
    max_open_ver = max(r["lease_commit_version"] for r in open_rows)
    non_open_vers = [r["lease_commit_version"] for r in rows if r["state"] != "open"]
    if non_open_vers and max_open_ver > min(non_open_vers):
        raise Refused("open lease snapshot has a higher lease_commit_version than a non-open snapshot")
    return max_open_ver


def close_heartbeat_apart(
    apart_ids: Sequence[str],
    auths: Mapping[str, Mapping[str, Any]],
    lease_snapshots: ApartLeaseSnapshots,
    winners_by_auth: ApartWinners,
    drain_reaps: ApartDrainReaps,
) -> dict[str, Any]:
    """Verify every stream in apart_ids ended in its lease's books in time."""
    _check_lease_owner_sequences(winners_by_auth, drain_reaps, lease_snapshots=lease_snapshots)
    auth_rows_by_lease: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for auth_row in auths.values():
        if auth_row["lease_id"] and auth_row["state"] is not None:
            auth_rows_by_lease.setdefault((auth_row["workspace_id"], auth_row["lease_id"]), []).append(auth_row)
    max_open_by_lease: dict[tuple[str, str], int] = {}
    for lease_key, lease_auth_rows in auth_rows_by_lease.items():
        max_open_ver = _check_auth_lease_snapshots(lease_auth_rows)
        if max_open_ver is not None:
            max_open_by_lease[lease_key] = max_open_ver
    for ws, lease, _auth, _rid in drain_reaps:
        lease_key = (ws, lease)
        max_open_ver = max_open_by_lease.get(lease_key)
        win_lease = lease_snapshots.get(lease_key)
        if max_open_ver is not None and (
            win_lease is None or win_lease["lease_commit_version"] <= max_open_ver
        ):
            raise Refused("drain_reap row requires a boundary commit after the open lease snapshot")
    for (ws, lease, _auth), packs in winners_by_auth.items():
        lease_key = (ws, lease)
        win_lease = lease_snapshots.get(lease_key)
        max_open_ver = max_open_by_lease.get(lease_key)
        min_drain_ver = max_open_ver + 2 if max_open_ver is not None else 2
        for version, (w, _done_at) in packs.items():
            if w["from_drain"]:
                if (win_lease is not None and win_lease["state"] == "open") or version < min_drain_ver:
                    raise Refused("a from_drain winner requires a non-open lease and an earlier boundary commit")
    _check_lease_packs_and_boundary(
        lease_snapshots,
        winners_by_auth,
        drain_reaps,
        max_open_by_lease=max_open_by_lease,
        auth_rows_by_lease=auth_rows_by_lease,
    )
    counts = {
        "apart": len(apart_ids),
        "winners": 0,
        "closed_released": 0,
        "missing_auth": 0,
        "bad_envelope": 0,
        "missing_lease": 0,
        "duplicate_winner": 0,
        "winner_pending": 0,
        "bad_reap": 0,
        "winner_late": 0,
        "still_open": 0,
        "operator_closed": 0,
        "closed_late": 0,
    }
    claimed_lease_auths: set[str] = set()
    for auth_id in apart_ids:
        row = auths.get(auth_id)
        if row is None:
            counts["missing_auth"] += 1
            continue
        envelope_raw = row["envelope"]
        eol_raw = row["end_of_life"]
        lease_id = row["lease_id"]
        if not (envelope_raw and eol_raw and lease_id):
            counts["bad_envelope"] += 1
            continue
        decoded = _decode_envelope(envelope_raw)
        if decoded is None:
            counts["bad_envelope"] += 1
            continue
        lease_auth, env_ws, env_lease, env_eol, env_estimate, env_admission = decoded
        if (
            env_ws != row["workspace_id"]
            or env_lease != lease_id
            or env_estimate > row["estimated_microdollars"]
            or not _ends_at(eol_raw, env_eol)
        ):
            counts["bad_envelope"] += 1
            continue
        if row["lease_mark"] != row["payload_lease_mark"]:
            counts["bad_envelope"] += 1
            continue
        # Match fastpath/internal/frontdoor/frontdoor.go open: a marked row
        # requires the envelope's admission digest to match the row's; an
        # unmarked row accepts an absent digest and holds a present one to it.
        marked = row["lease_mark"] is not None
        if marked or env_admission is not None:
            row_admission = _admission_digest(
                authorization_id=auth_id,
                reservation_id=row["reservation_id"] or "",
                workspace_id=row["workspace_id"],
                key_hash=row["key_hash"],
                idempotency_key=row["idempotency_key"] or "",
                fingerprint=row["idempotency_fingerprint"] or "",
                estimate=row["estimated_microdollars"],
            )
            if env_admission is None or env_admission != row_admission:
                counts["bad_envelope"] += 1
                continue
        if lease_auth in claimed_lease_auths:
            raise Refused("more than one apart authorization claims the same lease authorization")
        claimed_lease_auths.add(lease_auth)
        if row["state"] is None:
            counts["missing_lease"] += 1
            continue
        lease_key = (row["workspace_id"], lease_id)
        win_lease = lease_snapshots.get(lease_key)
        if win_lease is None:
            raise Refused("winners input does not cover every lease named by the apart authorizations")
        _check_lease_binding(row, win_lease)
        # fastpath/internal/owner/owner.go:605-607, requests.go:161,177, and
        # service/service.go:207-208,528-532: holds are admitted only while
        # now + Skew < expiry with end_of_life = now + MaxLife, and expiry
        # never decreases.
        if _delta_ns(env_eol, row["expiry"]) >= (APART_MAX_LIFE_SECONDS - APART_SKEW_SECONDS) * 1_000_000_000:
            raise Refused("envelope end_of_life is not before lease expiry plus MaxLife minus Skew")
        packs = winners_by_auth.get((row["workspace_id"], lease_id, lease_auth), {})
        if len(packs) > 1:
            counts["duplicate_winner"] += 1
        elif len(packs) == 1:
            win_version, (winner, done_at) = next(iter(packs.items()))
            earliest_expiry = _earliest_expiry_at_or_after(
                win_lease, auth_rows_by_lease.get(lease_key, ()), win_version
            )
            has_drain_reap = any(
                ws == row["workspace_id"] and lease == lease_id and d_auth == lease_auth
                for ws, lease, d_auth, _rid in drain_reaps
            )
            if has_drain_reap and winner["kind"] != "reap":
                raise Refused("drain_reap row contradicts a non-reap stored winner")
            if (
                has_drain_reap
                and win_lease["state"] == "closed"
                and win_lease["close_kind"] == "auditor"
                and not (
                    winner["from_drain"]
                    and (row["workspace_id"], lease_id, lease_auth, winner["record_id"]) in drain_reaps
                )
            ):
                raise Refused("auditor-closed lease has a drain_reap row without a matching drain reap winner")
            if done_at is None:
                if (
                    winner["kind"] == "reap"
                    and win_lease["state"] == "closed"
                    and win_lease["close_kind"] == "auditor"
                    and _decode_work(winner.get("work")) is not None
                ):
                    if (
                        _winner_reap_snap_seq(winner) is not None
                        and _delta_ns(win_lease["closed_at"], env_eol)
                        < -(APART_MAX_LIFE_SECONDS - APART_STREAM_REAP_AFTER_ADMISSION_SECONDS) * 1_000_000_000
                    ):
                        raise Refused("auditor-closed lease closed before a winning snapshot reap was due")
                    if (
                        winner["from_drain"]
                        and _winner_reap_snap_seq(winner) is None
                        and _delta_ns(win_lease["closed_at"], env_eol)
                        < (APART_GRACE_SECONDS - APART_SKEW_SECONDS) * 1_000_000_000
                    ):
                        raise Refused("auditor-closed lease closed before a winning drain zero reap was due")
                elif (
                    winner["kind"] == "release"
                    and win_lease["state"] == "closed"
                    and win_lease["close_kind"] == "auditor"
                    and _delta_ns(win_lease["closed_at"], env_eol)
                    < (APART_GRACE_SECONDS - APART_SKEW_SECONDS) * 1_000_000_000
                ):
                    raise Refused("auditor-closed lease closed before a winning release was due")
                counts["winner_pending"] += 1
            elif _delta_ns(done_at, env_eol) < -(APART_MAX_LIFE_SECONDS + APART_SKEW_SECONDS) * 1_000_000_000:
                # fastpath/internal/owner/requests.go:177 and
                # service/service.go:207-208,528-532: admission was at
                # env_eol - MaxLife on the owner clock, so work_done_at cannot
                # predate env_eol - MaxLife - Skew.
                raise Refused("winner work_done_at predates hold admission beyond clock tolerance")
            elif winner["kind"] == "reap" and not _valid_reap_winner(
                lease_key, lease_auth, env_estimate, row["estimated_microdollars"], winner, drain_reaps
            ):
                counts["bad_reap"] += 1
            elif winner["kind"] != "reap" and (
                (decoded_work := _decode_work(winner.get("work"))) is None or decoded_work.est != env_estimate
            ):
                # fastpath/internal/owner/requests.go:676, frontdoor/frontdoor.go:827,
                # and auditor/member.go:433,444: every winner's pending work records
                # the hold's envelope estimate.
                raise Refused("winner pending work estimate does not match envelope estimate")
            elif (
                winner["kind"] == "settle"
                and (settle_work := _decode_work(winner.get("work"))) is not None
                and settle_work.began is not None
                and _delta_ns(settle_work.began, env_eol)
                < -(APART_MAX_LIFE_SECONDS + 2 * APART_SKEW_SECONDS) * 1_000_000_000
            ):
                # Admission was at env_eol - MaxLife on the owner clock and
                # publish began on the frontdoor clock after admission, allowing
                # up to Skew on each clock against true time.
                raise Refused("settle publish interval predates hold admission beyond clock tolerance")
            elif (
                not winner["from_drain"]
                and winner["kind"] == "reap"
                and _delta_ns(earliest_expiry, env_eol)
                <= -(APART_MAX_LIFE_SECONDS - APART_STREAM_REAP_AFTER_ADMISSION_SECONDS - 2 * APART_SKEW_SECONDS)
                * 1_000_000_000
            ):
                # fastpath/internal/owner/owner.go:163-178,605-607,
                # owner/adopt.go:376-383, owner/requests.go:650,764, and
                # store/commit.go:639-641,805-814: an owner stream reap cannot
                # be issued before admission + AfterAdmission + Skew and must be
                # issued strictly before lease expiry - Skew at every snapshot
                # that already includes the winning commit version.
                raise Refused("an owner snapshot reap cannot be issued before lease expiry cutoff")
            elif (
                winner["kind"] == "reap"
                and _winner_reap_snap_seq(winner) is not None
                and _delta_ns(done_at, env_eol)
                < -(APART_MAX_LIFE_SECONDS - APART_STREAM_REAP_AFTER_ADMISSION_SECONDS) * 1_000_000_000
            ):
                # fastpath/internal/service/service.go:238-245, owner/owner.go:163-178,
                # auditor/member.go:722-725, and store/reap.go:137-139: stream
                # snapshot reaps wait for admission + AfterAdmission (2h) + Skew
                # on the owner or auditor clock, where admission = env_eol - MaxLife
                # (2h20m). Allowing Skew against Spanner work_done_at cancels
                # the floor's +Skew, leaving a minimum of env_eol - 20m.
                raise Refused("a snapshot reap cannot complete before hold admission plus 2h")
            elif (
                winner["kind"] == "reap"
                and _winner_reap_snap_seq(winner) is not None
                and win_lease["state"] == "closed"
                and win_lease["close_kind"] == "auditor"
                and _delta_ns(win_lease["closed_at"], env_eol)
                < -(APART_MAX_LIFE_SECONDS - APART_STREAM_REAP_AFTER_ADMISSION_SECONDS) * 1_000_000_000
            ):
                # fastpath/internal/store/close.go:73-86: auditor closure requires
                # every hold removed and every drain row decided, so it cannot
                # precede a winning snapshot reap's earliest possible time.
                raise Refused("auditor-closed lease closed before a winning snapshot reap was due")
            elif (
                winner["from_drain"]
                and winner["kind"] == "reap"
                and _winner_reap_snap_seq(winner) is None
                and _delta_ns(done_at, env_eol) < (APART_GRACE_SECONDS - APART_SKEW_SECONDS) * 1_000_000_000
            ):
                # fastpath/internal/owner/handoff.go:155, store/reap.go:137-139,
                # and service/service.go:207-208,528-532: a listed hold with no
                # snapshot has deadline = end_of_life and is reaped only at a
                # tick >= end_of_life + Grace, so Spanner work_done_at cannot
                # precede end_of_life + Grace - Skew.
                raise Refused("a drain zero reap cannot complete before hold end_of_life plus Grace minus Skew")
            elif (
                winner["from_drain"]
                and winner["kind"] == "reap"
                and _winner_reap_snap_seq(winner) is None
                and win_lease["state"] == "closed"
                and win_lease["close_kind"] == "auditor"
                and _delta_ns(win_lease["closed_at"], env_eol) < (APART_GRACE_SECONDS - APART_SKEW_SECONDS) * 1_000_000_000
            ):
                # fastpath/internal/owner/handoff.go:165-166, store/reap.go:133-139,
                # and store/close.go:73-86: auditor closure cannot precede a winning
                # drain zero reap's earliest time (end_of_life + Grace - Skew).
                raise Refused("auditor-closed lease closed before a winning drain zero reap was due")
            elif (
                winner["kind"] == "release"
                and _delta_ns(done_at, env_eol) < (APART_GRACE_SECONDS - APART_SKEW_SECONDS) * 1_000_000_000
            ):
                # Neither gateway admission writer sends OpenHeartbeat
                # (fastpath_frontdoor.py:465-474, edge/decide_path.go:613-614),
                # so owner/adopt.go:141-156 releases only at end_of_life + Grace,
                # or end_of_life + Grace - Skew against Spanner work_done_at.
                raise Refused("a release cannot complete before hold end_of_life plus Grace minus Skew")
            elif (
                winner["kind"] == "release"
                and _delta_ns(earliest_expiry, env_eol) <= (APART_GRACE_SECONDS + APART_SKEW_SECONDS) * 1_000_000_000
            ):
                # fastpath/internal/owner/adopt.go:141-156,247-248 and
                # owner/requests.go:650,764: an owner release is due at
                # end_of_life + Grace and must be issued strictly before lease
                # expiry - Skew at every snapshot including win_version.
                raise Refused("a release cannot be issued before lease expiry cutoff")
            elif _within(done_at, env_eol, APART_WINNER_ALLOWANCE_SECONDS):
                counts["winners"] += 1
            else:
                counts["winner_late"] += 1
        elif win_lease["state"] != "closed":
            counts["still_open"] += 1
        elif win_lease["close_kind"] != "auditor":
            counts["operator_closed"] += 1
        elif any(
            ws == row["workspace_id"] and lease == lease_id and d_auth == lease_auth
            for ws, lease, d_auth, _rid in drain_reaps
        ):
            raise Refused("auditor-closed lease has a drain_reap row with no stored winner")
        elif win_lease["holds_listed_seq"] is not None:
            # fastpath/internal/owner/handoff.go:141-166,
            # auditor/member.go:838-883, and store/close.go:73-77: a listed
            # lease enumerated every open hold under lock and closure requires
            # none remaining, so it cannot earn winnerless release credit.
            raise Refused("auditor-closed listed lease cannot earn winnerless release credit")
        elif _within(win_lease["closed_at"], win_lease["expiry"], APART_CLOSED_ALLOWANCE_SECONDS):
            counts["closed_released"] += 1
        else:
            counts["closed_late"] += 1

    fault_labels = (
        ("missing_auth", "apart authorizations were not found in tr_gateway_authorization"),
        ("bad_envelope", "apart authorizations lacked a matching envelope, admission digest, and end_of_life"),
        ("missing_lease", "apart authorizations named no row in tr_lease"),
        ("duplicate_winner", "apart authorizations had more than one winner pack in their lease"),
        ("winner_pending", "apart authorizations had a winner whose work_done_at is still null"),
        ("bad_reap", "apart authorizations had a reap winner without valid snapshot or zero-reap evidence"),
        ("winner_late", "apart authorizations had a winner done past end_of_life plus 15 minutes"),
        ("still_open", "apart authorizations had no winner and an unclosed lease"),
        ("operator_closed", "apart authorizations had no winner and an operator-closed lease"),
        ("closed_late", "apart authorizations had no winner and a lease closed past expiry plus 2h31m"),
    )
    faults = [f"{counts[key]} {label}" for key, label in fault_labels if counts[key]]
    return {**counts, "faults": faults}


def auditor_of(region: str) -> str:
    """The name of a region's auditor's subscription."""
    if not re.fullmatch(r"[a-z]+-[a-z]+[0-9]+", region):
        raise Refused(f"not a region: {region!r}")
    return "auditor" if region == AGE_REGION else f"auditor-{region}"


def close_age(
    data: Any, *, end: dt.datetime, project: str = AGE_PROJECT, region: str = AGE_REGION,
) -> dict[str, Any]:
    """The first sample after the end that is less than the time since it."""
    if not project:
        raise Refused("the project name is empty")
    subscription = auditor_of(region)
    if not isinstance(data, dict):
        raise Refused("the answer is not a JSON object")
    for name, empty in zip(NOT_WHOLE, NOT_WHOLE_EMPTY, strict=True):
        # Empty and of its kind, or not there: a 0 or a null in its place is no answer of the query's.
        if name in data and (type(data[name]) is not type(empty) or data[name] != empty):
            raise Refused(f"the answer is not whole: it has {name}")
    extra = sorted(set(data) - {"timeSeries", "unit", *NOT_WHOLE})
    if extra:
        raise Refused(f"the answer has {extra[0]}, which a whole answer of the query has not")
    # An age is compared with a time in seconds, so the answer has to say that
    # its values are seconds: two of another unit are not two seconds.
    if data.get("unit") != AGE_UNIT:
        raise Refused(f"the answer does not say that its ages are seconds: its unit is not {AGE_UNIT!r}")
    series = data.get("timeSeries")
    if not isinstance(series, list) or len(series) != 1 or not isinstance(series[0], dict):
        raise Refused("the answer is not one time series")
    metric, resource = series[0].get("metric"), series[0].get("resource")
    if not isinstance(metric, dict) or metric.get("type") != AGE_METRIC:
        raise Refused("the time series is not of the oldest message's age")
    labels = resource.get("labels") if isinstance(resource, dict) else None
    if (
        not isinstance(resource, dict)
        or not isinstance(labels, dict)
        or resource.get("type") != "pubsub_subscription"
        or labels.get("subscription_id") != subscription
    ):
        raise Refused(f"the time series is not of the auditor's subscription, {subscription!r}")
    if labels.get("project_id") != project:
        raise Refused(f"the time series is not of project {project!r}")
    # The query names one subscription and sums nothing, so its series has
    # these members, a metric with no label, and the resource's two.
    if (
        set(series[0]) != SERIES_MEMBERS
        or set(metric) != {"type"}
        or set(resource) != {"type", "labels"}
        or set(labels) != {"project_id", "subscription_id"}
    ):
        raise Refused("the time series is not as the runbook's query gives it: it answers another question")
    # Cloud Monitoring declares metricKind "GAUGE" and valueType "INT64" for
    # pubsub.googleapis.com/subscription/oldest_unacked_message_age, and each
    # gauge point has startTime equal to endTime.
    if series[0].get("metricKind") != "GAUGE":
        raise Refused("the time series is not a gauge")
    if series[0].get("valueType") != "INT64":
        raise Refused("the time series is not of INT64 values")
    points = series[0].get("points")
    if not isinstance(points, list) or not points:
        raise Refused("the time series has no points")
    by_moment: dict[tuple[dt.datetime, int], int] = {}
    for point in points:
        interval = point.get("interval") if isinstance(point, dict) else None
        value = point.get("value") if isinstance(point, dict) else None
        if not isinstance(interval, dict) or not isinstance(value, dict):
            raise Refused("a point without its time or its age in whole seconds")
        # A point of this query is an interval and a value, and its interval a
        # start and an end. A member more is of an answer to another question.
        if set(point) != {"interval", "value"} or set(interval) != {"startTime", "endTime"}:
            raise Refused("a point that is not as the runbook's query gives it: it answers another question")
        started = _moment(interval.get("startTime"))
        ended = _moment(interval.get("endTime"))
        if started != ended:
            raise Refused("a gauge point whose start time is not its end time")
        age_text = value.get("int64Value")
        if (
            set(value) != {"int64Value"}
            or not isinstance(age_text, str)
            or not re.fullmatch(r"0|[1-9][0-9]{0,11}", age_text)
        ):
            raise Refused("a point without its time or its age in whole seconds")
        age = int(age_text)
        if ended in by_moment and by_moment[ended] != age:
            raise Refused("two points of one time with different ages")
        by_moment[ended] = age
    samples = [(second, nanos, age) for (second, nanos), age in by_moment.items()]
    end_utc = end.astimezone(dt.UTC)
    end_moment = (end_utc.replace(microsecond=0), end_utc.microsecond * 1000)
    # One taken at the end or before it cannot pass: no age is less than nothing.
    passing: list[tuple[dt.datetime, int, int, int]] = []
    for second, nanos, age in samples:
        since_ns = _delta_ns((second, nanos), end_moment)
        if age * 1_000_000_000 < since_ns:
            passing.append((second, nanos, age, since_ns))
    passing.sort()
    result: dict[str, Any] = {"end": _moment_str(end_moment), "samples": len(samples)}
    if passing:
        second, nanos, age, since_ns = passing[0]
        fraction = f".{f'{nanos:09d}'.rstrip('0')}" if nanos else ""
        since: int | float = since_ns // 1_000_000_000 if since_ns % 1_000_000_000 == 0 else since_ns / 1_000_000_000
        result |= {
            "at": f"{second:%Y-%m-%dT%H:%M:%S}{fraction}Z",
            "age_seconds": age,
            "since_end_seconds": since,
        }
    result["faults"] = [] if passing else ["no sample after the end is less than the time since it"]
    return result


def _count(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,12}", text):
        raise argparse.ArgumentTypeError(f"not a count: {text!r}")
    return int(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    age = commands.add_parser("age")
    age.add_argument("--end", required=True)
    age.add_argument("--project", default=AGE_PROJECT)
    age.add_argument("--region", default=AGE_REGION)
    age.add_argument("file")
    waiting = commands.add_parser("waiting")
    waiting.add_argument("first")
    waiting.add_argument("last")
    windows = commands.add_parser("windows")
    windows.add_argument("--from", dest="start", required=True)
    windows.add_argument("--through", required=True)
    windows.add_argument("--day-end")
    windows.add_argument("--of", type=_count)
    windows.add_argument("--size-end")
    windows.add_argument("--may-be-empty", action="store_true")
    windows.add_argument("--too-large", type=_count, default=0)
    windows.add_argument("file")
    held = commands.add_parser("held-back")
    held.add_argument("--from", dest="start", required=True)
    held.add_argument("--to", required=True)
    held.add_argument("--short", type=_count, default=0)
    held.add_argument("--need", type=_count, default=HELD_BACK_NEED)
    held.add_argument("--not-streaming", action="store_true")
    held.add_argument("--messages", action="store_true")
    held.add_argument("file")
    hb_apart = commands.add_parser("heartbeat-apart")
    hb_apart.add_argument("--start", required=True)
    hb_apart.add_argument("--end", required=True)
    hb_apart.add_argument("--comparison", required=True)
    hb_apart.add_argument("--apart", required=True)
    hb_apart.add_argument("--auths", action="append", default=[])
    hb_apart.add_argument("--winners", action="append", default=[])
    args = parser.parse_args(argv)

    def text(path: str) -> str:
        with open(path, encoding="utf-8", errors="strict") as fh:
            return fh.read()

    try:
        if args.command == "age":
            result = close_age(
                _json(text(args.file), "the answer"),
                end=_boundary_datetime(args.end, error=f"not a time: {args.end!r}"),
                project=args.project,
                region=args.region,
            )
        elif args.command == "waiting":
            result = close_waiting(
                read_store(text(args.first), "the first read"), read_store(text(args.last), "the last read")
            )
        elif args.command == "windows":
            result = close_windows(
                read_windows(text(args.file).split("\n")),
                start=_boundary_datetime(args.start, error=f"not a time: {args.start!r}"),
                through=_boundary_datetime(args.through, error=f"not a time: {args.through!r}"),
                day_end=_boundary_datetime(args.day_end, error=f"not a time: {args.day_end!r}") if args.day_end else None,
                of=args.of,
                size_end=(
                    _boundary_datetime(args.size_end, error=f"not a time: {args.size_end!r}")
                    if args.size_end
                    else None
                ),
                may_be_empty=args.may_be_empty,
                too_large=args.too_large,
            )
        elif args.command == "held-back":
            result = close_held_back(
                read_held_back(text(args.file).split("\n")),
                start=_boundary_datetime(args.start, error=f"not a time: {args.start!r}"),
                end=_boundary_datetime(args.to, error=f"not a time: {args.to!r}"),
                short=args.short,
                need=args.need,
                not_streaming=args.not_streaming,
                messages=args.messages,
            )
        else:
            want_start = _boundary_moment(args.start, error="invalid --start timestamp")
            want_end = _boundary_moment(args.end, error="invalid --end timestamp")
            if want_end <= want_start:
                raise Refused("--end is not after --start")
            expected_apart, expected_sha256, comp_start, comp_end = read_heartbeat_comparison(
                text(args.comparison), "comparison"
            )
            if comp_start != want_start or comp_end != want_end:
                raise Refused("comparison window does not match --start and --end")
            apart_ids = read_apart_ids(text(args.apart).splitlines())
            if len(apart_ids) != expected_apart:
                raise Refused(
                    f"apart file has {len(apart_ids)} authorizations, but comparison reported {expected_apart}"
                )
            actual_sha256 = hashlib.sha256("".join(f"{one}\n" for one in apart_ids).encode("utf-8")).hexdigest()
            if actual_sha256 != expected_sha256:
                raise Refused("apart file does not match comparison apart_sha256")
            if apart_ids and (not args.auths or not args.winners):
                raise Refused("apart is not empty: --auths and --winners are needed")
            auths = read_apart_auths([(f"auths file {i}", text(p)) for i, p in enumerate(args.auths, 1)])
            lease_snapshots, winners_by_auth, drain_reaps = read_apart_winners(
                [(f"winners file {i}", text(p)) for i, p in enumerate(args.winners, 1)]
            )
            result = close_heartbeat_apart(apart_ids, auths, lease_snapshots, winners_by_auth, drain_reaps)
            result["start"] = _moment_str(comp_start)
            result["end"] = _moment_str(comp_end)
            result["apart_sha256"] = expected_sha256
    except (Refused, OSError, UnicodeDecodeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return 1 if result["faults"] else 0


if __name__ == "__main__":
    sys.exit(main())
