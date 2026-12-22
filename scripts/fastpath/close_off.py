"""Reads what closes off a counted day, or a size of a step, out of lines taken
from the logs and answers taken from the store and the monitor
(docs/design/fast-admission-terminals.md, section 8, step 7 and section 8.1;
docs/runbooks/fastpath-deploy.md, "Closing off a day, or a size").

    close_off.py age --end E [--project P] FILE
    close_off.py waiting FIRST LAST
    close_off.py windows --from S --through R (--day-end E | --of N) [--too-large N] FILE
    close_off.py held-back --from S --to E [--short N] [--need N] FILE
    close_off.py heartbeat-apart --comparison FILE --apart FILE [--auths FILE ...] [--winners FILE ...]

`age` reads Cloud Monitoring's answer for the `auditor` subscription's
`oldest_unacked_message_age` in the given project (production by default), and
passes when a sample taken at some time T after E is less than the time from E
to T, to the fraction: the auditor has by then taken everything that the settle
log had at E.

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
service named as too large: `--too-large` says how many were.

`held-back` reads the lines of the routers' `settle_held_back` totals. A
process writes its totals whole each minute, by the hour in which each settle's
request was admitted. Of each process the last line before E is taken, and of
that the hours that began ten minutes or more after S: the lease let such a
settle win after it admitted the request, so it is in a window of the size's,
though a router's clock be minutes off. With every line there the sum is no
more than were held back in the size. A record that Python sent short was not
compared, and no line says whose it was, a held-back settle's or another's:
`--short` is how many Python sent short (the `python_short` that `windows`
prints), each is taken off, and what is left is the least that were held back
and compared, and no count of them. Left at 0, it takes none off. A read
that lost
a line can have lost the one that shows a process's total to have fallen,
which refuses the read: the runbook runs this only after a read that is whole.

An input that is not whole, or says what cannot be, refuses the read (exit 2):
nothing is summed around it. Exit 1 is a read that was made and does not pass;
0 is one that does.

`heartbeat-apart` checks step 12's gate for streams counted apart by
`comparison_day.py --of heartbeat --apart` (no_verdict, decided, other_sequence,
not_asked): each authorization must end in its lease's books within 15 minutes
of its hold's end of life (a finished winner in `tr_lease_winners`), or with no
winner as released from an auditor-closed lease within 2 hours 31 minutes of
its lease's expiry (`MaxLife + Grace + DrainOverdue`). It reads batched gcloud
`--format=json` answers for the authorizations and their leases' winners,
refuses incomplete or contradictory answers (exit 2), and prints counts with no
ids.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import re
import sys
from bisect import bisect_left
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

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
#   tr_lease_record has no deletion policy (fastpath.sql).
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
# src/trusted_router/services/leased_wire.py, settled: the hour of admission.
HELD_BACK_NAME = re.compile(r"step=8 admitted=([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2})")
# src/trusted_router/services/shape_counts.py, HELD_BACK (keep=HELD_BACK_HOURS).
HELD_BACK_KEEP = 48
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
# winner within hold end_of_life + 15 minutes; closed-lease release within
# expiry + MaxLife (2h20m) + Grace (1m) + DrainOverdue (10m) = 2h31m
# (fastpath/internal/service/service.go).
APART_WINNER_ALLOWANCE_SECONDS = 900
APART_CLOSED_ALLOWANCE_SECONDS = 2 * 3600 + 20 * 60 + 60 + 10 * 60
APART_WINNER_KINDS = frozenset({"settle", "refund", "reap", "release"})
APART_LEASE_STATES = frozenset({"open", "draining", "closed"})
APART_CLOSE_KINDS = frozenset({"auditor", "operator"})
APART_AUTH_COLUMNS = (
    ("authorization_id", "STRING"),
    ("workspace_id", "STRING"),
    ("lease_id", "STRING"),
    ("fastpath_envelope", "STRING"),
    ("fastpath_end_of_life", "STRING"),
    ("state", "STRING"),
    ("close_kind", "STRING"),
    ("expiry", "TIMESTAMP"),
    ("closed_at", "TIMESTAMP"),
)
APART_WINNER_COLUMNS = (
    ("workspace_id", "STRING"),
    ("lease_id", "STRING"),
    ("pack_count", "INT64"),
    ("commit_version", "INT64"),
    ("winner_count", "INT64"),
    ("pack_winner_count", "INT64"),
    ("work_done_at", "TIMESTAMP"),
    ("w_pos", "INT64"),
    ("lease_auth", "STRING"),
    ("kind", "STRING"),
)
_ENVELOPE_REQUIRED = frozenset({"a", "w", "l", "o", "e", "s", "eol"})
_ENVELOPE_ALLOWED = _ENVELOPE_REQUIRED | {"r"}
_ADMISSION_HEX = re.compile(r"[0-9a-f]{64}")
_ROW_EOL = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{6}))?(Z|([+-])(\d{2}):(\d{2})(?::(\d{2}))?)$"
)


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
    seconds = int(when.timestamp())
    return dt.datetime.fromtimestamp(seconds - seconds % WINDOW_SECONDS, tz=dt.UTC)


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
    too_large: int = 0,
) -> dict[str, Any]:
    if (day_end is None) == (of is None):
        raise Refused("one of --day-end, for a day, and --of, for a size, is needed")
    if window_of(start) != start:
        raise Refused("--from is not the start of a window: a tenth minute, and no seconds")
    if through < start:
        raise Refused("--through is before --from")
    if day_end is not None:
        # A day's own windows are whole ones, and a day is no shorter, so that
        # nothing from outside it is counted as of it.
        if (day_end - start).total_seconds() != 86_400:
            raise Refused("--day-end is not 24 hours after --from")
        if through < day_end:
            raise Refused("--through is before --day-end")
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
            if day_end is None or at < day_end:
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
    if whole <= 0:
        faults.append("nothing to take a hundredth of")
    elif late * 100 > whole:
        faults.append(f"late is {late} over the windows: a hundredth of {whole} allows {whole // 100}")
    if of is None and in_day["compared"] < DAY_NEED:
        faults.append(f"{in_day['compared']} were compared in the day, of {DAY_NEED} needed")
    if of is not None and sums["compared"] < of + HELD_BACK_NEED:
        faults.append(
            f"{sums['compared']} were compared, fewer than the {of} written and the {HELD_BACK_NEED} of the hundredth"
        )
    return {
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


def _held_back_hour(name: str, where: str = "") -> dt.datetime:
    hour = HELD_BACK_NAME.fullmatch(name)
    if not hour:
        prefix = f"{where}: " if where else ""
        raise Refused(f"{prefix}a name that is not a step's hour of admission: {name!r}")
    return instant(hour[1] + ":00:00Z")


def read_held_back(lines: Iterable[str]) -> dict[str, list[tuple[int, dict[str, int]]]]:
    """Each process's lines, as (its time, its totals by the hour of admission), by time."""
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
        # entry starts at 1 and entries past keep=HELD_BACK_KEEP are evicted.
        if not isinstance(totals, dict) or not all(
            type(count) is int and count > 0 for count in totals.values()
        ):
            raise Refused(f"line {number}: totals that are not positive counts by name")
        if len(totals) > HELD_BACK_KEEP:
            raise Refused(f"line {number}: more than {HELD_BACK_KEEP} hours in totals")
        for name in totals:
            _held_back_hour(name, f"line {number}")
        # As text, so that the same line read twice is one.
        processes.setdefault(found["process"], set()).add(
            (int(found["at_ms"]), found["last"] == "1", json.dumps(totals, sort_keys=True))
        )
    out: dict[str, list[tuple[int, dict[str, int]]]] = {}
    for process, seen in processes.items():
        # RunningTotals(keep=HELD_BACK_KEEP) only grows each kept count and
        # evicts strictly older names once full at HELD_BACK_KEEP. last_lines
        # sets last=True only once after the server drains and never resets it
        # (shape_counts.py, last_lines; serve.py, _drain_completed). For any
        # valid transition between distinct snapshots, (last, len, sorted keys,
        # sum) strictly increases, so sorting by it places same-millisecond
        # lines in their unique valid order when one exists.
        ordered = sorted(
            ((at, is_last, json.loads(text)) for at, is_last, text in seen),
            key=lambda line: (line[0], line[1], len(line[2]), sorted(line[2]), sum(line[2].values())),
        )
        for (_, before_last, before), (_, after_last, after) in zip(ordered, ordered[1:], strict=False):
            if before_last:
                if not after_last:
                    raise Refused(f"process {process}: a line with last=0 after last=1")
                if after != before:
                    raise Refused(f"process {process}: totals change after last=1")
            # A process keeps HELD_BACK_KEEP latest hours (shape_counts.HELD_BACK):
            # an hour may leave only when after has all HELD_BACK_KEEP hours and
            # every one of them is later than it; once gone it cannot return.
            first = min(after, default="")
            for name, count in before.items():
                if name in after:
                    if after[name] < count:
                        raise Refused(f"process {process}: totals that fall")
                elif len(after) != HELD_BACK_KEEP or not name < first:
                    raise Refused(
                        f"process {process}: totals that fall or drop an hour before {HELD_BACK_KEEP} later ones"
                    )
        out[process] = [(at, totals) for at, _, totals in ordered]
    return out


def close_held_back(
    processes: dict[str, list[tuple[int, dict[str, int]]]],
    *,
    start: dt.datetime,
    end: dt.datetime,
    short: int = 0,
    need: int = HELD_BACK_NEED,
) -> dict[str, Any]:
    if window_of(start) != start:
        raise Refused("--from is not the start of a window: a tenth minute, and no seconds")
    if end <= start:
        raise Refused("--to is not after --from")
    if short < 0 or need < 0:
        raise Refused("--short and --need are counts")
    # The first hour that began a clock's error or more after the size did.
    guarded = int((start + dt.timedelta(seconds=CLOCK_SECONDS)).timestamp())
    first = dt.datetime.fromtimestamp(guarded + -guarded % 3600, tz=dt.UTC)
    last_ms = int(end.timestamp() * 1000)
    held = counted = 0
    for lines in processes.values():
        # A line's time is cut to the millisecond, so one of the end's own
        # millisecond may be of after it.
        before = [totals for at, totals in lines if at < last_ms]
        if before:
            counted += 1
            # Compare parsed admission hours as instants: no request was
            # admitted in an hour that began at the end or after it.
            held += sum(
                count for name, count in before[-1].items()
                if first <= _held_back_hour(name) < end
            )
    compared = held - short
    faults = [] if compared >= need else [f"{compared} held back and compared at least, of {need} needed"]
    return {
        "from": _stamp(start),
        "to": _stamp(end),
        "hours_from": _stamp(first),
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
    width = len(columns)
    for row in rows:
        if not isinstance(row, list) or len(row) != width:
            raise Refused(f"{what}: a row that is not one of the read's")
    return rows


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


def _within(
    done: tuple[dt.datetime, int],
    base: tuple[dt.datetime, int],
    allowance_seconds: int,
) -> bool:
    """Whether `done` is no later than `base` plus `allowance_seconds`, to the nanosecond."""
    delta_ns = ((done[0] - base[0]) // dt.timedelta(seconds=1)) * 1_000_000_000 + (done[1] - base[1])
    return delta_ns <= allowance_seconds * 1_000_000_000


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


def _decode_envelope(raw: str) -> tuple[str, str, str, tuple[dt.datetime, int]] | None:
    """Decode the v1 stream envelope's unsealed middle JSON and validate all
    required fields and invariants (fastpath/internal/frontdoor/envelope.go)."""
    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return None
    payload_bytes = _b64url_canonical(parts[1])
    if payload_bytes is None or _b64url_canonical(parts[2], 32) is None:
        return None
    try:
        body = _json(payload_bytes.decode("utf-8"), "envelope")
    except (Refused, UnicodeDecodeError):
        return None
    if not isinstance(body, dict):
        return None
    keys = set(body)
    if not (_ENVELOPE_REQUIRED <= keys <= _ENVELOPE_ALLOWED):
        return None
    lease_auth = body["a"]
    workspace = body["w"]
    lease = body["l"]
    owner = body["o"]
    estimate = body["e"]
    stream = body["s"]
    eol_raw = body["eol"]
    if not all(isinstance(v, str) and v for v in (lease_auth, workspace, lease, owner, eol_raw)):
        return None
    if type(estimate) is not int or not (0 <= estimate < (1 << 63)):
        return None
    if stream is not True:
        return None
    if "r" in body:
        admission = body["r"]
        if not isinstance(admission, str) or _ADMISSION_HEX.fullmatch(admission) is None:
            return None
    assert isinstance(lease_auth, str) and isinstance(workspace, str) and isinstance(lease, str)
    if _lease_of_auth_id(lease_auth) != lease:
        return None
    try:
        eol = _moment(eol_raw, error="envelope eol")
    except Refused:
        return None
    if eol[0].year < 1970:
        return None
    return lease_auth, workspace, lease, eol


def read_heartbeat_comparison(text: str, what: str = "comparison") -> int:
    """Read the successful comparison_day.py --of heartbeat JSON output and
    return its reported count of apart authorizations."""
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
    return apart_count


def read_apart_ids(lines: Iterable[str]) -> list[str]:
    """Read one authorization id per line from comparison_day.py --apart."""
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
        seen.add(text)
        ids.append(text)
    return ids


def read_apart_auths(files: Sequence[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    """Read batched authorization + lease answers for heartbeat-apart."""
    out: dict[str, dict[str, Any]] = {}
    for what, text in files:
        rows = _read_result_set(
            text,
            what,
            APART_AUTH_COLUMNS,
            columns_error=f"{what}: not an answer of the heartbeat-apart authorizations read",
        )
        for row in rows:
            auth_id, workspace, lease, envelope, end_of_life, state, close_kind, expiry, closed_at = row
            if not (isinstance(auth_id, str) and auth_id and isinstance(workspace, str) and workspace):
                raise Refused(f"{what}: a row without its authorization or workspace")
            for optional in (lease, envelope, end_of_life, state, close_kind, expiry, closed_at):
                if optional is not None and not isinstance(optional, str):
                    raise Refused(f"{what}: a column value of the wrong type")
            if state is None:
                if any(v is not None for v in (close_kind, expiry, closed_at)):
                    raise Refused(f"{what}: lease fields present with no lease state")
                parsed_expiry = None
                parsed_closed = None
            else:
                if state not in APART_LEASE_STATES or not lease:
                    raise Refused(f"{what}: invalid lease state or missing lease id")
                if expiry is None:
                    raise Refused(f"{what}: a lease row without its expiry")
                parsed_expiry = _moment(expiry, error=f"{what}: invalid lease expiry timestamp")
                if state == "closed":
                    if closed_at is None or close_kind not in APART_CLOSE_KINDS:
                        raise Refused(f"{what}: a closed lease without its closed_at or valid close_kind")
                    parsed_closed = _moment(closed_at, error=f"{what}: invalid lease closed_at timestamp")
                else:
                    if closed_at is not None or close_kind is not None:
                        raise Refused(f"{what}: an unclosed lease carrying closed_at or close_kind")
                    parsed_closed = None
            entry = {
                "workspace_id": workspace,
                "lease_id": lease,
                "envelope": envelope,
                "end_of_life": end_of_life,
                "state": state,
                "close_kind": close_kind,
                "expiry": parsed_expiry,
                "closed_at": parsed_closed,
            }
            if auth_id in out:
                raise Refused(f"{what}: duplicate or conflicting rows for one authorization")
            out[auth_id] = entry
    return out


ApartWinners = dict[tuple[str, str, str], dict[int, tuple[str, tuple[dt.datetime, int] | None]]]


def read_apart_winners(
    files: Sequence[tuple[str, str]],
) -> tuple[set[tuple[str, str]], ApartWinners]:
    """Read batched lease + pack + winner answers for heartbeat-apart,
    verifying complete pack coverage per lease and complete winner coverage per
    pack while distinguishing verified empty packs from malformed ones."""
    lease_pack_counts: dict[tuple[str, str], int] = {}
    zero_pack_leases: set[tuple[str, str]] = set()
    pack_meta: dict[tuple[str, str, int], tuple[int, tuple[dt.datetime, int] | None]] = {}
    pack_positions: dict[tuple[str, str, int], dict[int, tuple[str, str]]] = {}
    pack_auths: dict[tuple[str, str, int], set[str]] = {}
    empty_packs: set[tuple[str, str, int]] = set()
    winners: ApartWinners = {}
    for what, text in files:
        rows = _read_result_set(
            text,
            what,
            APART_WINNER_COLUMNS,
            columns_error=f"{what}: not an answer of the heartbeat-apart winners read",
        )
        for row in rows:
            (
                workspace,
                lease,
                pack_count_raw,
                commit_version,
                winner_count_raw,
                pack_winner_count_raw,
                work_done_at,
                w_pos_raw,
                lease_auth,
                kind,
            ) = row
            if not (isinstance(workspace, str) and workspace and isinstance(lease, str) and lease):
                raise Refused(f"{what}: a winner row without its lease")
            pack_count = _canonical_int64(pack_count_raw)
            if pack_count is None:
                raise Refused(f"{what}: a lease without a canonical INT64 pack_count")
            lease_key = (workspace, lease)
            prior_pack_count = lease_pack_counts.get(lease_key)
            if prior_pack_count is not None and prior_pack_count != pack_count:
                raise Refused(f"{what}: conflicting pack_count values for one lease")
            lease_pack_counts[lease_key] = pack_count
            if pack_count == 0:
                if any(
                    v is not None
                    for v in (
                        commit_version,
                        winner_count_raw,
                        pack_winner_count_raw,
                        work_done_at,
                        w_pos_raw,
                        lease_auth,
                        kind,
                    )
                ):
                    raise Refused(f"{what}: pack or winner fields present for a zero-pack lease")
                if lease_key in zero_pack_leases:
                    raise Refused(f"{what}: duplicate zero-pack row for one lease")
                zero_pack_leases.add(lease_key)
                continue
            version = _canonical_int64(commit_version)
            if version is None:
                raise Refused(f"{what}: a pack without a canonical INT64 commit_version")
            winner_count = _canonical_int64(winner_count_raw)
            if winner_count is None:
                raise Refused(f"{what}: a pack without a canonical INT64 winner_count")
            pack_winner_count = _canonical_int64(pack_winner_count_raw)
            if pack_winner_count is None or pack_winner_count != winner_count:
                raise Refused(f"{what}: malformed pack or pack winner count mismatch")
            done = (
                _moment(work_done_at, error=f"{what}: invalid winner work_done_at timestamp")
                if work_done_at is not None
                else None
            )
            pack_key = (workspace, lease, version)
            meta = (winner_count, done)
            prior_meta = pack_meta.get(pack_key)
            if prior_meta is not None and prior_meta != meta:
                raise Refused(f"{what}: conflicting pack metadata for one pack")
            pack_meta[pack_key] = meta
            if winner_count == 0:
                if any(v is not None for v in (w_pos_raw, lease_auth, kind)):
                    raise Refused(f"{what}: winner fields present in an empty pack")
                if pack_key in empty_packs:
                    raise Refused(f"{what}: duplicate empty pack row")
                empty_packs.add(pack_key)
                continue
            pos = _canonical_int64(w_pos_raw)
            if pos is None or pos >= winner_count:
                raise Refused(f"{what}: a winner without a valid w_pos within winner_count")
            if not isinstance(lease_auth, str) or _lease_of_auth_id(lease_auth) != lease:
                raise Refused(f"{what}: a winner whose lease_auth does not belong to its lease")
            if kind not in APART_WINNER_KINDS:
                raise Refused(f"{what}: a winner with an unknown kind")
            positions = pack_positions.setdefault(pack_key, {})
            if pos in positions:
                raise Refused(f"{what}: duplicate or conflicting winner rows for one pack position")
            seen_auths = pack_auths.setdefault(pack_key, set())
            if lease_auth in seen_auths:
                raise Refused(f"{what}: a pack decides one lease authorization twice")
            positions[pos] = (lease_auth, kind)
            seen_auths.add(lease_auth)
            winners.setdefault((workspace, lease, lease_auth), {})[version] = (kind, done)

    packs_by_lease: dict[tuple[str, str], set[int]] = {}
    for ws, lease, version in pack_meta:
        packs_by_lease.setdefault((ws, lease), set()).add(version)
    for lease_key, expected_packs in lease_pack_counts.items():
        seen_versions = packs_by_lease.get(lease_key, set())
        if len(seen_versions) != expected_packs:
            raise Refused("winners input does not include every pack of a queried lease")
        for version in seen_versions:
            pack_key = (lease_key[0], lease_key[1], version)
            expected_winners, _done = pack_meta[pack_key]
            if expected_winners > 0:
                positions = pack_positions.get(pack_key, {})
                if len(positions) != expected_winners or set(positions) != set(range(expected_winners)):
                    raise Refused("winners input does not include every winner of a pack")
    return set(lease_pack_counts), winners


def close_heartbeat_apart(
    apart_ids: Sequence[str],
    auths: Mapping[str, Mapping[str, Any]],
    queried_leases: set[tuple[str, str]],
    winners_by_auth: Mapping[tuple[str, str, str], Mapping[int, tuple[str, tuple[dt.datetime, int] | None]]],
) -> dict[str, Any]:
    """Verify every stream in apart_ids ended in its lease's books in time."""
    counts = {
        "apart": len(apart_ids),
        "winners": 0,
        "closed_released": 0,
        "missing_auth": 0,
        "bad_envelope": 0,
        "missing_lease": 0,
        "duplicate_winner": 0,
        "winner_pending": 0,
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
        lease_auth, env_ws, env_lease, env_eol = decoded
        if env_ws != row["workspace_id"] or env_lease != lease_id or not _ends_at(eol_raw, env_eol):
            counts["bad_envelope"] += 1
            continue
        if lease_auth in claimed_lease_auths:
            raise Refused("more than one apart authorization claims the same lease authorization")
        claimed_lease_auths.add(lease_auth)
        if row["state"] is None:
            counts["missing_lease"] += 1
            continue
        lease_key = (row["workspace_id"], lease_id)
        if lease_key not in queried_leases:
            raise Refused("winners input does not cover every lease named by the apart authorizations")
        packs = winners_by_auth.get((row["workspace_id"], lease_id, lease_auth), {})
        if len(packs) > 1:
            counts["duplicate_winner"] += 1
        elif len(packs) == 1:
            _kind, done_at = next(iter(packs.values()))
            if done_at is None:
                counts["winner_pending"] += 1
            elif _within(done_at, env_eol, APART_WINNER_ALLOWANCE_SECONDS):
                counts["winners"] += 1
            else:
                counts["winner_late"] += 1
        elif row["state"] != "closed":
            counts["still_open"] += 1
        elif row["close_kind"] != "auditor":
            counts["operator_closed"] += 1
        elif _within(row["closed_at"], row["expiry"], APART_CLOSED_ALLOWANCE_SECONDS):
            counts["closed_released"] += 1
        else:
            counts["closed_late"] += 1

    fault_labels = (
        ("missing_auth", "apart authorizations were not found in tr_gateway_authorization"),
        ("bad_envelope", "apart authorizations lacked a matching envelope and end_of_life"),
        ("missing_lease", "apart authorizations named no row in tr_lease"),
        ("duplicate_winner", "apart authorizations had more than one winner pack in their lease"),
        ("winner_pending", "apart authorizations had a winner whose work_done_at is still null"),
        ("winner_late", "apart authorizations had a winner done past end_of_life plus 15 minutes"),
        ("still_open", "apart authorizations had no winner and an unclosed lease"),
        ("operator_closed", "apart authorizations had no winner and an operator-closed lease"),
        ("closed_late", "apart authorizations had no winner and a lease closed past expiry plus 2h31m"),
    )
    faults = [f"{counts[key]} {label}" for key, label in fault_labels if counts[key]]
    return {**counts, "faults": faults}


def close_age(data: Any, *, end: dt.datetime, project: str = AGE_PROJECT) -> dict[str, Any]:
    """The first sample after the end that is less than the time since it."""
    if not project:
        raise Refused("the project name is empty")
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
        or labels.get("subscription_id") != "auditor"
    ):
        raise Refused("the time series is not of the auditor's subscription")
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
    # One taken at the end or before it cannot pass: no age is less than nothing.
    passing: list[tuple[dt.datetime, int, int, int]] = []
    for second, nanos, age in samples:
        since_ns = ((second - end) // dt.timedelta(seconds=1)) * 1_000_000_000 + nanos
        if age * 1_000_000_000 < since_ns:
            passing.append((second, nanos, age, since_ns))
    passing.sort()
    result: dict[str, Any] = {"end": _stamp(end), "samples": len(samples)}
    if passing:
        second, nanos, age, since_ns = passing[0]
        fraction = f".{f'{nanos:09d}'.rstrip('0')}" if nanos else ""
        since: int | float = since_ns // 1_000_000_000 if not nanos else since_ns / 1_000_000_000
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
    age.add_argument("file")
    waiting = commands.add_parser("waiting")
    waiting.add_argument("first")
    waiting.add_argument("last")
    windows = commands.add_parser("windows")
    windows.add_argument("--from", dest="start", required=True)
    windows.add_argument("--through", required=True)
    windows.add_argument("--day-end")
    windows.add_argument("--of", type=_count)
    windows.add_argument("--too-large", type=_count, default=0)
    windows.add_argument("file")
    held = commands.add_parser("held-back")
    held.add_argument("--from", dest="start", required=True)
    held.add_argument("--to", required=True)
    held.add_argument("--short", type=_count, default=0)
    held.add_argument("--need", type=_count, default=HELD_BACK_NEED)
    held.add_argument("file")
    hb_apart = commands.add_parser("heartbeat-apart")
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
            result = close_age(_json(text(args.file), "the answer"), end=instant(args.end), project=args.project)
        elif args.command == "waiting":
            result = close_waiting(
                read_store(text(args.first), "the first read"), read_store(text(args.last), "the last read")
            )
        elif args.command == "windows":
            result = close_windows(
                read_windows(text(args.file).split("\n")),
                start=instant(args.start),
                through=instant(args.through),
                day_end=instant(args.day_end) if args.day_end else None,
                of=args.of,
                too_large=args.too_large,
            )
        elif args.command == "held-back":
            result = close_held_back(
                read_held_back(text(args.file).split("\n")),
                start=instant(args.start),
                end=instant(args.to),
                short=args.short,
                need=args.need,
            )
        else:
            expected_apart = read_heartbeat_comparison(text(args.comparison), "comparison")
            apart_ids = read_apart_ids(text(args.apart).splitlines())
            if len(apart_ids) != expected_apart:
                raise Refused(
                    f"apart file has {len(apart_ids)} authorizations, but comparison reported {expected_apart}"
                )
            if apart_ids and (not args.auths or not args.winners):
                raise Refused("apart is not empty: --auths and --winners are needed")
            auths = read_apart_auths([(f"auths file {i}", text(p)) for i, p in enumerate(args.auths, 1)])
            queried_leases, winners_by_auth = read_apart_winners(
                [(f"winners file {i}", text(p)) for i, p in enumerate(args.winners, 1)]
            )
            result = close_heartbeat_apart(apart_ids, auths, queried_leases, winners_by_auth)
    except (Refused, OSError, UnicodeDecodeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return 1 if result["faults"] else 0


if __name__ == "__main__":
    sys.exit(main())
