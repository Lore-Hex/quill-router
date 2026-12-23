#!/usr/bin/env python3
"""Say whether a comparison left nothing out of a day, and what it found
(docs/design/fast-admission-terminals.md, section 8.1, "A day that counts").

Each process that compares counts every request in the comparison's scope as it
arrives, and by one word as it ends, and writes its totals since it started, whole,
once a minute, and with last=1 once its last request has ended:

    <instance> ... metric=<what> process=<hex> last=<0|1> at_ms=<epoch> totals={"arrived":<n>,"<word>":<n>,...}

The edge's totals line and Python's heartbeat_rules totals line may carry a
second member after totals={...}, written " held_back={...}". For --of
edge_heartbeat process must be 16 lowercase hex characters, held_back={} is
mandatory, and fastpath.heartbeat_differs must carry its sequence and verdict
fields as emitted by the pinned Go writer. For --of settle held_back is
optional; when present it must be a valid JSON object of known settle words
with whole-number counts and is otherwise ignored. For --of heartbeat it is
optional; when present it is validated strictly (valid JSON
with no duplicate keys, whole numbers of zero or more, keys of the form
<same|differs>@YYYY-MM-DDTHH naming a valid non-future UTC admission hour, at
most 28 distinct hours, never exceeding totals for any word cumulatively or in
any step between lines, and monotonic across lines with eviction only of
strictly older hours when full) and used by --size to check step 12's hundredth
from streams admitted in UTC hours starting at least HELD_BACK_CLOCK_SKEW_MS
after --start. Every word in totals must belong to the chosen comparison's
vocabulary.

Those counted apart, by a reason that leaves the request to be looked up, have a line
of their own, numbered among their process's of that word:

    <instance> ... fastpath.heartbeat_rules_apart process=<hex> end=<word> number=<n> authorization_id=<id> ...
    <instance> ... fastpath.settle_apart process=<hex> end=<word> number=<n> authorization_id=<id>

Each request that differs also has a line of its own:

    <instance> ... fastpath.heartbeat_rules_differ authorization_id=<id> ...
    <instance> ... fastpath.settle_differs authorization_id=<id> ...
    <instance> ... fastpath.heartbeat_differs authorization_id=<id> ...

For --of edge_heartbeat, the edge writes no per-heartbeat apart lines: owner
refusals (owner_refused), retries (owner_retry, retry), reconciled row races
(row_changed), unanswered responses, and pass-throughs are counted on the
totals line alone.

What the operator must bring:

1. The comparison's logs from ten minutes before the day to ten minutes after it,
   covering totals, apart, and differs lines, with the instance label as the first
   word and the log entry's RFC 3339 timestamp as the second word of every line
   (for example, --format='value(labels.instanceId,timestamp,textPayload)').
2. A --served FILE from the platform's request log, where each non-blank line is
   "<instance> <time>" (RFC 3339 with a zone) recording that this instance served
   a request of the compared kind at that time.
3. Optional --earlier N flags (repeatable, at most seven) giving how many requests
   each earlier day compared, once the comparison has run a day.

Example:

    python3 scripts/fastpath/comparison_day.py --of heartbeat \\
        --start 2026-12-28T10:30:00Z --served served.txt LOG...

What is checked:

- A day is always 24 consecutive hours from --start, half-open [start, end):
  a time t is within the day iff start <= t < end (after millisecond flooring).
- Every totals, apart, and differs line of the chosen comparison must carry its
  instance as the first word, and every differs line must carry its RFC 3339 log
  timestamp as the second word. A line missing these is a fault.
- Every totals line is validated on its own: valid JSON with no duplicate keys,
  every key in the comparison's defined vocabulary, every count a whole number
  of zero or more, no more ended than arrived, and any held_back field valid for
  the comparison (empty {} for edge_heartbeat, valid settle counts for settle,
  valid <same|differs>@YYYY-MM-DDTHH counts for heartbeat). A line that fails is
  a fault and counts for nothing.
- For every served request at time t on an instance within the day, some process
  on that instance that counted arrivals in the day must have a valid totals
  line (including one with last=1) at or after t and no later than ten minutes
  after t, and either already have reported before t or carry positive arrived
  on that line (skipping a same-millisecond flush with zero arrived). An idle or
  replacement process reporting totals={} does not cover an earlier served
  request. The --served file must name at least one request within [start, end); an empty or
  out-of-window --served file is a fault. Missing coverage is reported once per
  instance and ten minutes. An instance with served requests not covered by any
  process's totals or by a known forced stop counts as a forced stop under its
  instance word among the five ended by force; it may be explained by its
  instance word. An instance with totals lines that is absent from --served is
  not a fault (the served log is sampled), and its counts count.
- A process's day is the difference between its last line from strictly before
  the day (or zero for a process first seen within the day) and the first line
  from at or after the day's end by which everything that arrived had ended, or
  its line with last=1. Only what ended between two of its lines within the day
  counts towards the required minimum. Totals that go down, any totals line
  after a process's line with last=1 (for every process read, wherever its lines
  fall), gaps over ten minutes between a process's lines in the day, or requests
  still open at a process's close are faults.
- A process whose lines stop before the day's end without last=1, or whose last
  line is before the day's start without last=1 while its instance served within
  the day or it had requests open at that line, was ended by force. At most five
  may be ended by force (processes and no-process instances together), and each
  must be named with --explained after checking the platform's log.
- Numbered apart lines are checked both ways: every increase in a process's totals
  must have its line, and every apart line whose number is past the process's last
  totals counts as an end of that word in the day (and adds its authorization to
  --apart). A difference counts against the day whether it ended strictly inside
  the window or between the lines on either side of a boundary (section 8.1):
  per instance, the day's differs is the untimestamped differs lines plus the
  larger of its differs lines timestamped within [start, end) and the sum over
  its active processes of close.totals["differs"] - had["differs"]. Totals also
  check for lost differs lines both strictly within [start, end) (from zero for
  a process first seen within the day, or from its first in-day line otherwise)
  and across the closing span [had, close]. Explaining a stop never clears any
  of these.
- Every key in totals must belong to the chosen comparison's closed vocabulary;
  an unknown word is a fault and discards the line.
- Wrong ends are differs, answered, any asked or asked.<reason>, any failed or
  failed.<reason>, for --of settle and --of edge_heartbeat passed.no_rules,
  and for --of edge_heartbeat any gap or gap.<reason>.
- The day must compare at least the larger of 1,000 and half the mean of any
  --earlier days (reported as "least" in the output).
- For --of heartbeat --size (with optional --end, defaulting to 24 hours after
  --start), the window [start, end) may be any positive length, --earlier is
  not accepted, and the size counts when it is whole with no wrong ends, at
  least 1,000 second-marked heartbeats received an owner verdict
  (heartbeat_marked) strictly within the window, and at least 10 step-12
  held-back heartbeats from streams admitted in UTC hours starting at least
  HELD_BACK_CLOCK_SKEW_MS after start and before end were compared strictly
  within the window.

It prints what it found as JSON, writes the authorizations of those counted apart to
the --apart file one per line, and exits 1 unless the day counts.
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import fileinput
import hashlib
import json
import re
import sys
import types
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

LEAST = 1000
SIZE_SERVED_LEAST = 1000
SIZE_HELD_BACK_LEAST = 10
EARLIER_MAX = 7
FORCED = 5
DAY_MS = 24 * 3_600_000
# Every ten minutes of the day, each process that serves reports (section 8.1).
SILENT = 600_000
# Permitted clock skew between an admitting process's created_at hour and a
# heartbeat router's snapshot time (design sections 4.1 and 4.5).
HELD_BACK_CLOCK_SKEW_MS = 60_000
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
BOUNDARY_PRECISION_ERROR = "window boundary cannot be finer than whole milliseconds"
COMPARED = ("same", "differs")
HEARTBEAT_SERVED = ("heartbeat_marked",)
HEARTBEAT_HELD_BACK_HOURS = 28
HEARTBEAT_TOTAL_WORDS = frozenset({
    "arrived",
    "same",
    "differs",
    "no_verdict",
    "decided",
    "other_sequence",
    "not_leased",
    "not_taken",
    "not_asked",
    "heartbeat_marked",
    "failed",
    "answered",
})
HEARTBEAT_HELD_BACK_KEY = re.compile(r"^(same|differs)@([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2})$")
METRIC = {
    "heartbeat": "heartbeat_rules",
    "settle": "edge_settles",
    "edge_heartbeat": "edge_heartbeats",
}
APART_LINE: dict[str, str | None] = {
    "heartbeat": "fastpath.heartbeat_rules_apart",
    "settle": "fastpath.settle_apart",
    "edge_heartbeat": None,
}
DIFF_LINE = {
    "heartbeat": "fastpath.heartbeat_rules_differ",
    "settle": "fastpath.settle_differs",
    "edge_heartbeat": "fastpath.heartbeat_differs",
}
WRONG_WORDS = {
    "heartbeat": frozenset({"differs", "answered"}),
    "settle": frozenset({"differs", "passed.no_rules", "answered"}),
    "edge_heartbeat": frozenset({"differs", "passed.no_rules", "answered"}),
}
WRONG_PREFIXES = {
    "heartbeat": frozenset({"failed", "asked"}),
    "settle": frozenset({"failed", "asked"}),
    "edge_heartbeat": frozenset({"failed", "asked", "gap"}),
}
# The words that have a line each. Of a word with a reason after a dot, what is before it.
APART = {
    "heartbeat": ("no_verdict", "decided", "other_sequence", "not_asked"),
    "settle": ("undecided", "unanswered", "lost", "expired", "no_verdict", "gap", "failed"),
    "edge_heartbeat": (),
}
# Exact vocabularies emitted by each comparison writer.
EDGE_HEARTBEAT_WORDS = frozenset({
    "arrived",
    "same",
    "differs",
    "owner_refused",
    "owner_retry",
    "retry",
    "row_changed",
    "unanswered",
    "gap.body",
    "failed.panic",
    "failed.body",
    "failed.busy",
    "passed.no_rules",
    "passed.content_type",
    "passed.body",
    "passed.row_canceled",
    "passed.row_unread",
    "passed.not_marked",
    "passed.row_unreadable",
    "passed.no_snapshot",
    "passed.boot_unread",
    "passed.boot_unchecked",
    "passed.usage_overflow",
    "passed.other",
})
SETTLE_PLAIN_WORDS = frozenset({
    "arrived",
    "same",
    "differs",
    "answered",
    "asked",
    "undecided",
    "unanswered",
    "lost",
    "expired",
    "no_verdict",
})
SETTLE_PASS_REASONS = frozenset({
    "body",
    "ticket_form",
    "ticket_signature",
    "ticket_claims",
    "ticket_audience",
    "refund",
    "ticket_binding",
    "snapshot_hash",
    "excluded",
    "decide_off",
    "price",
    "usage",
    "ticket_expired",
    "ticket_epoch",
    "journal_region",
    "not_marked",
    "settled",
    "not_as_written",
    "not_the_tickets",
    "not_let_in",
    "no_provider_name",
    "unrecordable",
    "record_too_large",
    "no_rules",
    "not_taken",
    "no_row",
    "other",
})
SETTLE_FAILED_REASONS = frozenset({
    "panic",
    "busy",
    "body",
    "row_unread",
    "no_snapshot",
    "no_admitter",
    "other",
})
_REASON_TOKEN = re.compile(r"^[a-z0-9_-]+$")
EDGE_HEARTBEAT_PROCESS = re.compile(r"^[0-9a-f]{16}$")
EDGE_HEARTBEAT_DIFF_WHATS = frozenset({
    "accept_vs_refuse",
    "refuse_vs_accept",
    "refusal_status",
    "refusal_reason",
    "seq",
    "cap_micro",
    "running_micro",
    "clamped_running",
    "answer_body",
})
TOTALS = re.compile(
    r"\bmetric=(\w+) process=([0-9a-f]+) last=([01]) at_ms=(\d+) "
    r"totals=(\{[^{}]*\})(?: held_back=(\{[^{}]*\}))?\s*$"
)
ONE_APART = re.compile(
    r"\b(fastpath\.\w+_apart) process=([0-9a-f]+) end=(\S+) number=(\d+) authorization_id=(\S+)"
)
ONE_DIFF = re.compile(
    r"\b(" + "|".join(re.escape(name) for name in DIFF_LINE.values()) + r") authorization_id=(\S+)"
)
EDGE_HEARTBEAT_DIFF = re.compile(
    r"\b(fastpath\.heartbeat_differs) authorization_id=(\S+) seq=(-?\d+) what=("
    + "|".join(sorted(EDGE_HEARTBEAT_DIFF_WHATS))
    + r") edge_status=([1-5]\d{2}) edge_reason=(\S+) python_status=([1-5]\d{2}) "
    r"python_reason=(\S+) trace=(?:[0-9a-f]{32}|-)(?: reread=failed)?\s*$"
)
METRIC_TAG = {of: re.compile(rf"\bmetric={re.escape(name)}\b") for of, name in METRIC.items()}
APART_TAG = {
    of: re.compile(rf"\b{re.escape(name)}\b")
    for of, name in APART_LINE.items()
    if name is not None
}
DIFF_TAG = {of: re.compile(rf"\b{re.escape(name)}\b") for of, name in DIFF_LINE.items()}


_EMPTY_COUNTS: Mapping[str, int] = types.MappingProxyType({})


class Line(NamedTuple):
    """A process's totals as it wrote them."""

    at: int
    last: bool
    totals: dict[str, int]
    instance: str = ""
    held_back: Mapping[str, int] = _EMPTY_COUNTS

    @property
    def open(self) -> int:
        """How many had arrived and not ended."""
        return 2 * self.totals.get("arrived", 0) - sum(self.totals.values())


class Parsed(NamedTuple):
    """Everything read from the comparison's log lines."""

    totals: dict[str, list[Line]]
    instances: dict[str, str]
    apart: dict[tuple[str, str], dict[int, str]]
    diffs: dict[str, set[tuple[int | None, str]]]
    faults: list[str]


def _parse_timestamp_token(token: str) -> int | None:
    if "T" not in token and "t" not in token:
        return None
    try:
        return milliseconds(token)
    except argparse.ArgumentTypeError:
        return None


def milliseconds(text: str) -> int:
    try:
        at = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an RFC 3339 time: {text!r}") from exc
    if at.tzinfo is None:
        raise argparse.ArgumentTypeError("a time needs its zone")
    return (at - EPOCH) // dt.timedelta(milliseconds=1)


_RFC3339_TIME = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]{1,9}))?(Z|([+-])([0-9]{2}):([0-9]{2}))"
)


def parse_rfc3339(text: str) -> tuple[dt.datetime, int] | None:
    """Parse an ASCII RFC 3339 timestamp with Z or [+-]HH:MM into UTC
    (whole second, nanoseconds)."""
    match = _RFC3339_TIME.fullmatch(text)
    if match is None:
        return None
    year, month, day, hour, minute, second, frac, zone, sign, tz_h, tz_m = match.groups()
    try:
        local = dt.datetime(int(year), int(month), int(day), int(hour), int(minute), int(second))
    except ValueError:
        return None
    if zone == "Z":
        offset_seconds = 0
    else:
        hh, mm = int(tz_h), int(tz_m)
        if hh > 23 or mm > 59:
            return None
        offset_seconds = (hh * 60 + mm) * 60
        if sign == "-":
            offset_seconds = -offset_seconds
    try:
        utc_second = (local - dt.timedelta(seconds=offset_seconds)).replace(tzinfo=dt.UTC)
    except OverflowError:
        return None
    return utc_second, int(f"{frac or '':0<9}")


def parse_boundary_utc(text: str) -> tuple[dt.datetime, int]:
    """Parse a window boundary timestamp into UTC (whole second, nanoseconds),
    refusing precision finer than whole milliseconds."""
    parsed = parse_rfc3339(text)
    if parsed is None:
        raise ValueError(f"not an RFC 3339 time: {text!r}")
    if parsed[1] % 1_000_000 != 0:
        raise ValueError(BOUNDARY_PRECISION_ERROR)
    return parsed


def boundary_milliseconds(text: str) -> int:
    """Parse a window boundary timestamp, refusing precision finer than whole milliseconds."""
    try:
        sec, nanos = parse_boundary_utc(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return ((sec - EPOCH) // dt.timedelta(seconds=1)) * 1000 + nanos // 1_000_000


def non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a whole number") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return value


def _is_known_word(of: str, word: str) -> bool:
    """Whether word is emitted by the comparison writer for `of`."""
    if of == "edge_heartbeat":
        return word in EDGE_HEARTBEAT_WORDS
    if of == "heartbeat":
        return word in HEARTBEAT_TOTAL_WORDS
    if of == "settle":
        if word in SETTLE_PLAIN_WORDS:
            return True
        head, sep, reason = word.partition(".")
        if not sep:
            return False
        if head in ("passed", "gap"):
            return reason in SETTLE_PASS_REASONS
        if head == "failed":
            return reason in SETTLE_FAILED_REASONS
        if head == "asked":
            return bool(_REASON_TOKEN.fullmatch(reason))
        return False
    return False


def _held_back_hour_ms(hour: str) -> int | None:
    try:
        return milliseconds(hour + ":00:00Z")
    except argparse.ArgumentTypeError:
        return None


def _iso_ms(ms: int) -> str:
    when = EPOCH + dt.timedelta(milliseconds=ms)
    base = when.strftime("%Y-%m-%dT%H:%M:%S")
    rem_ms = when.microsecond // 1000
    return f"{base}.{rem_ms:03d}Z" if rem_ms else f"{base}Z"


def read_served(lines: Iterable[str]) -> dict[str, list[int]]:
    """Read '<instance> <time>' lines from a --served file."""
    served: dict[str, list[int]] = defaultdict(list)
    for number, raw in enumerate(lines, 1):
        text = raw.rstrip("\r\n")
        if not text.strip():
            continue
        if text[0].isspace():
            raise ValueError(f"served line {number}: missing instance")
        parts = text.split()
        if len(parts) != 2:
            raise ValueError(f"served line {number}: expected '<instance> <time>'")
        instance, when = parts
        try:
            at = milliseconds(when)
        except argparse.ArgumentTypeError as exc:
            raise ValueError(f"served line {number}: {exc}") from exc
        served[instance].append(at)
    return dict(served)


def _parse_counts(
    raw: str, *, process: str, at: int, what: str, faults: set[str],
) -> dict[str, int] | None:
    """Parse one totals or held_back JSON object, rejecting duplicate keys and
    non-whole or negative counts."""
    duplicate = False

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal duplicate
        out: dict[str, Any] = {}
        for key, value in items:
            if key in out:
                duplicate = True
            out[key] = value
        return out

    try:
        loaded = json.loads(raw, object_pairs_hook=pairs)
    except json.JSONDecodeError:
        faults.add(f"process {process} has invalid {what} at {at}: not valid JSON")
        return None
    if duplicate or not isinstance(loaded, dict):
        faults.add(f"process {process} has invalid {what} at {at}: duplicate keys")
        return None
    cleaned: dict[str, int] = {}
    for key, value in loaded.items():
        if type(key) is not str or not key or type(value) is not int or value < 0:
            faults.add(
                f"process {process} has invalid {what} at {at}: "
                f"count for {key!r} is not a whole number of zero or more"
            )
            return None
        cleaned[key] = value
    return cleaned


def read(lines: Iterable[str], of: str) -> Parsed:
    """Read each process's valid totals in order, its instance, its apart lines,
    each instance's differs lines, and any line-level faults."""
    said_raw: dict[str, set[tuple[str, int, bool, str, str]]] = defaultdict(set)
    proc_instances: dict[str, set[str]] = defaultdict(set)
    apart: dict[tuple[str, str], dict[int, str]] = defaultdict(dict)
    diffs: dict[str, set[tuple[int | None, str]]] = defaultdict(set)
    faults: set[str] = set()
    want_metric = METRIC[of]
    want_apart = APART_LINE[of]
    want_diff = DIFF_LINE[of]
    diff_re = EDGE_HEARTBEAT_DIFF if of == "edge_heartbeat" else ONE_DIFF

    for raw in lines:
        text = raw.rstrip("\r\n")
        if not text:
            continue
        if text[0].isspace():
            instance, log_ts, rest = "", None, ""
        else:
            parts = text.split(None, 1)
            if len(parts) == 2:
                first, after_first = parts
                if (
                    _parse_timestamp_token(first) is not None
                    or first.startswith("metric=")
                    or first == want_diff
                    or (want_apart is not None and first == want_apart)
                ):
                    instance, log_ts, rest = "", None, ""
                else:
                    instance = first
                    second_parts = after_first.split(None, 1)
                    if len(second_parts) == 2:
                        ts = _parse_timestamp_token(second_parts[0])
                        if ts is not None:
                            log_ts, rest = ts, second_parts[1]
                        else:
                            log_ts, rest = None, after_first
                    else:
                        log_ts, rest = None, after_first
            else:
                instance, log_ts, rest = "", None, ""

        m_tot = TOTALS.search(rest) if instance else None
        if m_tot and m_tot.group(1) == want_metric:
            _, process, last, at_str, raw_totals, raw_held_back = m_tot.groups()
            said_raw[process].add((instance, int(at_str), last == "1", raw_totals, raw_held_back or ""))
        elif METRIC_TAG[of].search(text):
            m_any = TOTALS.search(text)
            if m_any and m_any.group(1) == want_metric:
                faults.add(f"totals line for process {m_any.group(2)} at {m_any.group(4)} has no instance")
            elif instance and not instance.startswith("metric="):
                faults.add(f"malformed {want_metric} totals line on {instance}")
            else:
                faults.add(f"malformed {want_metric} totals line")

        if want_apart is not None:
            m_apart = ONE_APART.search(rest) if instance else None
            if m_apart and m_apart.group(1) == want_apart:
                _, process, word, num_str, authorization = m_apart.groups()
                proc_instances[process].add(instance)
                num = int(num_str)
                if of == "heartbeat" and word not in APART["heartbeat"]:
                    faults.add(f"process {process} has unknown heartbeat apart end {word!r}")
                else:
                    if of != "heartbeat" and (word == "arrived" or not _is_known_word(of, word)):
                        faults.add(f"process {process} has unknown apart word {word!r} in {want_apart}")
                    if num <= 0:
                        faults.add(f"process {process} has invalid {word} number {num}")
                    else:
                        existing = apart[process, word].get(num)
                        if existing is not None and existing != authorization:
                            faults.add(f"process {process} has conflicting authorizations for {word} number {num}")
                        else:
                            apart[process, word][num] = authorization
            elif APART_TAG[of].search(text):
                m_any = ONE_APART.search(text)
                if m_any and m_any.group(1) == want_apart:
                    _, process, word, num_str, authorization = m_any.groups()
                    faults.add(f"line of {want_apart} for process {process} {word} number {num_str} has no instance")
                    num = int(num_str)
                    if of == "heartbeat" and word not in APART["heartbeat"]:
                        faults.add(f"process {process} has unknown heartbeat apart end {word!r}")
                    else:
                        if of != "heartbeat" and (word == "arrived" or not _is_known_word(of, word)):
                            faults.add(f"process {process} has unknown apart word {word!r} in {want_apart}")
                        if num > 0:
                            existing = apart[process, word].get(num)
                            if existing is not None and existing != authorization:
                                faults.add(f"process {process} has conflicting authorizations for {word} number {num}")
                            else:
                                apart[process, word][num] = authorization
                else:
                    faults.add(f"malformed {want_apart} line")

        m_diff = diff_re.search(rest) if instance else None
        if m_diff and m_diff.group(1) == want_diff:
            if log_ts is None:
                faults.add(f"line of {want_diff} on {instance} has no timestamp")
                diffs[instance].add((None, text))
            else:
                diffs[instance].add((log_ts, text))
        elif DIFF_TAG[of].search(text):
            m_any = diff_re.search(text)
            if m_any and m_any.group(1) == want_diff:
                faults.add(f"line of {want_diff} has no instance")
                diffs[""].add((None, text))
            else:
                faults.add(f"malformed {want_diff} line")
                diffs["" if not instance or instance == want_diff else instance].add((None, text))

    valid_totals: dict[str, list[Line]] = {}
    for process, found in sorted(said_raw.items()):
        parsed_lines: list[Line] = []
        for instance, at, last, raw_totals, raw_held_back in sorted(found):
            bad = False
            if of == "edge_heartbeat" and not EDGE_HEARTBEAT_PROCESS.fullmatch(process):
                faults.add(
                    f"process {process} has invalid edge_heartbeats process id at {at}: "
                    "expected 16 lowercase hex characters"
                )
                bad = True
            cleaned = _parse_counts(raw_totals, process=process, at=at, what="totals", faults=faults)
            if cleaned is None:
                bad = True
            else:
                if of == "heartbeat":
                    unknown = next((k for k in cleaned if k not in HEARTBEAT_TOTAL_WORDS), None)
                    if unknown is not None:
                        faults.add(f"process {process} has unknown heartbeat word {unknown!r} in totals at {at}")
                        bad = True
                else:
                    unknown = next((k for k in cleaned if not _is_known_word(of, k)), None)
                    if unknown is not None:
                        faults.add(f"process {process} has invalid totals at {at}: unknown word {unknown!r} for {of}")
                        bad = True
                if not bad:
                    arrived_count = cleaned.get("arrived", 0)
                    ended_count = sum(v for k, v in cleaned.items() if k != "arrived")
                    if ended_count > arrived_count:
                        faults.add(
                            f"process {process} has impossible totals at {at}: "
                            f"{ended_count} ended is more than {arrived_count} arrived"
                        )
                        bad = True
            cleaned_held: dict[str, int] = {}
            if raw_held_back:
                parsed_held = _parse_counts(raw_held_back, process=process, at=at, what="held_back", faults=faults)
                if parsed_held is None:
                    bad = True
                elif of == "heartbeat":
                    held_bad = False
                    held_by_word: Counter[str] = Counter()
                    held_hours: set[str] = set()
                    for key, value in parsed_held.items():
                        matched_key = HEARTBEAT_HELD_BACK_KEY.fullmatch(key)
                        hour_ms = _held_back_hour_ms(matched_key.group(2)) if matched_key is not None else None
                        if matched_key is None or hour_ms is None:
                            faults.add(
                                f"process {process} has invalid held_back at {at}: "
                                f"key {key!r} is not <same|differs>@YYYY-MM-DDTHH"
                            )
                            held_bad = True
                            break
                        if hour_ms > at + HELD_BACK_CLOCK_SKEW_MS:
                            faults.add(
                                f"process {process} has future held_back admission hour "
                                f"{matched_key.group(2)!r} at {at}"
                            )
                            held_bad = True
                            break
                        held_by_word[matched_key.group(1)] += value
                        held_hours.add(matched_key.group(2))
                    if held_bad:
                        bad = True
                    elif len(held_hours) > HEARTBEAT_HELD_BACK_HOURS:
                        faults.add(
                            f"process {process} has invalid held_back at {at}: "
                            f"more than {HEARTBEAT_HELD_BACK_HOURS} admission hours"
                        )
                        bad = True
                    elif cleaned is not None:
                        over = next((word for word, count in held_by_word.items() if count > cleaned.get(word, 0)), None)
                        if over is not None:
                            faults.add(
                                f"process {process} has impossible held_back at {at}: "
                                f"{over} exceeds totals"
                            )
                            bad = True
                        else:
                            cleaned_held = parsed_held
                else:
                    unknown_held = next((k for k in parsed_held if not _is_known_word(of, k)), None)
                    if unknown_held is not None:
                        faults.add(
                            f"process {process} has invalid held_back at {at}: "
                            f"unknown word {unknown_held!r} for {of}"
                        )
                        bad = True
                    elif of == "edge_heartbeat" and parsed_held:
                        faults.add(f"process {process} has non-empty held_back at {at}: expected empty object")
                        bad = True
                    elif of == "edge_heartbeat" and raw_held_back != "{}":
                        faults.add(f"process {process} has invalid held_back at {at}: expected empty object {{}}")
                        bad = True
            elif of == "edge_heartbeat":
                faults.add(f"process {process} is missing held_back={{}} at {at}")
                bad = True
            if bad or cleaned is None:
                continue
            proc_instances[process].add(instance)
            parsed_lines.append(Line(at, last, cleaned, instance, cleaned_held))
        if parsed_lines:
            deduped: list[Line] = []
            seen_parsed: set[
                tuple[int, bool, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...], str]
            ] = set()
            for one in parsed_lines:
                sig = (
                    one.at,
                    one.last,
                    tuple(sorted(one.totals.items())),
                    tuple(sorted(one.held_back.items())),
                    one.instance,
                )
                if sig not in seen_parsed:
                    seen_parsed.add(sig)
                    deduped.append(one)
            deduped.sort(
                key=lambda one: (
                    one.at,
                    one.last,
                    one.totals.get("arrived", 0),
                    sum(one.totals.values()),
                    sorted(one.totals.items()),
                    sum(one.held_back.values()),
                    sorted(one.held_back.items()),
                    one.instance,
                )
            )
            valid_totals[process] = deduped

    instances: dict[str, str] = {}
    for process, insts in sorted(proc_instances.items()):
        if len(insts) > 1:
            faults.add(f"process {process} appears on more than one instance: {', '.join(sorted(insts))}")
        instances[process] = min(insts)

    return Parsed(valid_totals, instances, dict(apart), dict(diffs), sorted(faults))


def of_the_day(lines: list[Line], start: int, end: int) -> tuple[Line | None, Line, bool]:
    """What a process had strictly before its day, the line that its day ends
    with, and whether that one has everything. RunningTotals.flush floors
    timestamps to milliseconds, so a line at exactly start can include events
    after start and cannot serve as the pre-window baseline."""
    before = [line for line in lines if line.at < start]
    for line in lines:
        if not line.open and (line.last or line.at >= end):
            return (before[-1] if before else None), line, True
    return (before[-1] if before else None), lines[-1], False


def surely_within(
    lines: list[Line],
    start: int,
    end: int,
    *,
    words: Sequence[str] = COMPARED,
) -> int:
    """How many ends of `words` from the window's own requests ended between
    the first and the last of its lines within [start, end): those in flight by
    the first are left out, since they may have arrived before."""
    within = [line for line in lines if start <= line.at < end]
    if not within:
        return 0
    first, last = within[0], within[-1]
    return max(0, sum(last.totals.get(word, 0) - first.totals.get(word, 0) for word in words) - first.open)


def surely_within_held_back(
    lines: list[Line],
    start: int,
    end: int,
    *,
    words: Sequence[str] = COMPARED,
) -> int:
    """How many held-back ends of `words` from streams admitted in UTC hours
    beginning at least HELD_BACK_CLOCK_SKEW_MS after start and before end ended
    between the first and the last of the process's lines within [start, end),
    less those in flight at the first line."""
    within = [line for line in lines if start <= line.at < end]
    if not within:
        return 0
    first, last = within[0], within[-1]
    min_hour_ms = start + HELD_BACK_CLOCK_SKEW_MS
    delta = 0
    for key, count in last.held_back.items():
        word, _, hour = key.partition("@")
        if word not in words:
            continue
        hour_ms = _held_back_hour_ms(hour)
        if hour_ms is None or not (min_hour_ms <= hour_ms < end) or hour_ms > last.at + HELD_BACK_CLOCK_SKEW_MS:
            continue
        delta += max(0, count - first.held_back.get(key, 0))
    return max(0, delta - first.open)


def last_line_faults(process: str, lines: list[Line]) -> list[str]:
    """Any totals line after a process's last=1 line, wherever its lines fall."""
    return [
        f"process {process} has a totals line at {after.at} after its last=1 line at {one.at}"
        for one, after in zip(lines, lines[1:], strict=False)
        if one.last
    ]


def faults_of(process: str, lines: list[Line], start: int, end: int, *, of: str = "heartbeat") -> list[str]:
    """What its lines leave unsaid between the day's start and its end."""
    found = []
    for one, after in zip(lines, lines[1:], strict=False):
        if any(after.totals.get(word, 0) < n for word, n in one.totals.items()):
            found.append(f"process {process} counts less at {after.at} than at {one.at}")
        if of == "heartbeat":
            after_hours = {key.partition("@")[2] for key in after.held_back}
            min_after = min(after_hours) if after_hours else None
            for key, n in one.held_back.items():
                if key in after.held_back:
                    if after.held_back[key] < n:
                        found.append(f"process {process} counts less held_back at {after.at} than at {one.at}")
                        break
                else:
                    hour = key.partition("@")[2]
                    if (
                        len(after_hours) != HEARTBEAT_HELD_BACK_HOURS
                        or min_after is None
                        or not hour < min_after
                    ):
                        found.append(f"process {process} counts less held_back at {after.at} than at {one.at}")
                        break
            for word in COMPARED:
                hb_inc = sum(
                    max(0, count - one.held_back.get(key, 0))
                    for key, count in after.held_back.items()
                    if key.partition("@")[0] == word
                )
                tot_inc = after.totals.get(word, 0) - one.totals.get(word, 0)
                if hb_inc > tot_inc:
                    found.append(
                        f"process {process} held_back increment for {word} at {after.at} "
                        f"exceeds totals increment since {one.at}"
                    )
        if after.at - one.at > SILENT and after.at > start and one.at < end:
            found.append(f"process {process} says nothing from {one.at} to {after.at}")
    return found


def day(
    lines: Iterable[str],
    of: str,
    start: int,
    end: int,
    served: Mapping[str, Sequence[int]],
    explained: Sequence[str] = (),
    earlier: Sequence[int] = (),
    *,
    size: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """What the day (or size, when `size=True`) from `start` to `end`, in
    milliseconds, came to, and the authorizations of the requests counted
    apart."""
    if size:
        if of != "heartbeat":
            raise ValueError("--size is only for --of heartbeat")
        if end <= start:
            raise ValueError("a size end must be after its start")
        if earlier:
            raise ValueError("--earlier does not apply to a size")
        least = LEAST
    else:
        if end - start != DAY_MS:
            raise ValueError("a day is 24 hours")
        if len(earlier) > EARLIER_MAX:
            raise ValueError(f"at most {EARLIER_MAX} earlier days")
        if any(type(n) is not int or n < 0 for n in earlier):
            raise ValueError("earlier day counts must be whole numbers of zero or more")
        if earlier:
            denom = 2 * len(earlier)
            least = max(LEAST, (sum(earlier) + denom - 1) // denom)
        else:
            least = LEAST

    ends: Counter[str] = Counter()
    held_back_ends: Counter[str] = Counter()
    parsed = read(lines, of)
    totals, instances, numbered, diffs = parsed.totals, parsed.instances, parsed.apart, parsed.diffs
    faults: list[str] = list(parsed.faults)
    apart: set[str] = set()
    forced: dict[str, int] = {}
    explained_set = set(explained)
    processes = arrived = compared = 0
    size_served = size_held_back_compared = 0

    served_in_day: dict[str, list[int]] = {}
    for inst, times in served.items():
        in_day = sorted(t for t in times if start <= t < end)
        if in_day:
            served_in_day[inst] = in_day
    if not served_in_day:
        faults.append("served file has no requests within the window")

    lines_by_instance: dict[str, list[Line]] = defaultdict(list)
    for said in totals.values():
        for line in said:
            lines_by_instance[line.instance].append(line)

    active_procs_by_instance: dict[str, list[list[Line]]] = defaultdict(list)
    within_differs_by_instance: Counter[str] = Counter()
    totals_differs_by_instance: Counter[str] = Counter()
    span_lo: dict[str, int] = {}
    span_hi: dict[str, int] = {}
    forced_by_instance: dict[str, list[tuple[str, int]]] = defaultdict(list)

    for process, said in sorted(totals.items()):
        inst = instances[process]
        faults += last_line_faults(process, said)

        before_line, close, whole = of_the_day(said, start, end)
        had = before_line.totals if before_line is not None else {}

        if close.at < start:
            if whole:
                continue
            if not (inst in served_in_day or close.open):
                continue
            if close.open:
                faults.append(f"process {process} has {close.open} at {close.at} that arrived and did not end")
            if not close.last:
                forced[process] = close.at
                forced_by_instance[inst].append((process, close.at))
            faults += faults_of(process, said, start, end, of=of)
            continue

        within = [line for line in said if start <= line.at < end]
        if within:
            within_base = within[0].totals.get("differs", 0) if before_line is not None else 0
            diff_increase = within[-1].totals.get("differs", 0) - within_base
            if diff_increase > 0:
                within_differs_by_instance[inst] += diff_increase

        if close.open:
            faults.append(f"process {process} has {close.open} at {close.at} that arrived and did not end")
        if not whole and close.at < end:
            forced[process] = close.at
            forced_by_instance[inst].append((process, close.at))
        faults += faults_of(process, said, start, end, of=of)
        compared += surely_within(said, start, end)
        if size:
            size_served += surely_within(said, start, end, words=HEARTBEAT_SERVED)
            size_held_back_compared += surely_within_held_back(said, start, end, words=COMPARED)
            had_held = before_line.held_back if before_line is not None else {}
            min_hour_ms = start + HELD_BACK_CLOCK_SKEW_MS
            for key, n in close.held_back.items():
                word, _, hour = key.partition("@")
                hour_ms = _held_back_hour_ms(hour)
                if hour_ms is None or not (min_hour_ms <= hour_ms < end) or hour_ms > close.at + HELD_BACK_CLOCK_SKEW_MS:
                    continue
                delta = n - had_held.get(key, 0)
                if delta > 0:
                    held_back_ends[word] += delta
        came = {word: n - had.get(word, 0) for word, n in close.totals.items() if n > had.get(word, 0)}
        day_arrived = came.pop("arrived", 0)
        arrived += day_arrived
        if day_arrived > 0:
            by_inst: dict[str, list[Line]] = defaultdict(list)
            for line in said:
                by_inst[line.instance].append(line)
            for line_inst, proc_lines in by_inst.items():
                active_procs_by_instance[line_inst].append(proc_lines)
        came_differs = came.pop("differs", 0)
        processes += bool(came) or bool(came_differs)
        if came_differs > 0:
            totals_differs_by_instance[inst] += came_differs
        lo = before_line.at if before_line is not None else start
        span_lo[inst] = min(span_lo[inst], lo) if inst in span_lo else lo
        span_hi[inst] = max(span_hi[inst], close.at) if inst in span_hi else close.at
        ends.update(came)
        for word, n in came.items():
            if word.split(".")[0] not in APART[of]:
                continue
            told = numbered.get((process, word), {})
            for number in range(had.get(word, 0) + 1, had.get(word, 0) + n + 1):
                if number in told:
                    apart.add(told[number])
                else:
                    faults.append(f"process {process} has no line of its {word} number {number}")

    for (process, word), told in sorted(numbered.items()):
        if process in totals:
            last_count = totals[process][-1].totals.get(word, 0)
        else:
            faults.append(f"process {process} has a line of {word} and no totals")
            last_count = 0
        past = [number for number in told if number > last_count]
        if past:
            highest = max(past)
            ends[word] += highest - last_count
            for number in range(last_count + 1, highest + 1):
                if number in told:
                    apart.add(told[number])
                else:
                    faults.append(f"process {process} has no line of its {word} number {number}")

    for inst in sorted(set(diffs) | set(totals_differs_by_instance) | set(within_differs_by_instance)):
        diff_entries = diffs.get(inst, set())
        untimestamped = [text for ts, text in diff_entries if ts is None]
        in_day_diffs = [text for ts, text in diff_entries if ts is not None and start <= ts < end]
        if not inst:
            if untimestamped or in_day_diffs:
                ends["differs"] += len(untimestamped) + len(in_day_diffs)
            continue
        reported_span = totals_differs_by_instance.get(inst, 0)
        reported_within = within_differs_by_instance.get(inst, 0)
        if (untimestamped or in_day_diffs) and inst not in lines_by_instance:
            faults.append(f"instance {inst} has a line of {DIFF_LINE[of]} and no totals")
        diff_total = len(untimestamped) + max(len(in_day_diffs), reported_span)
        if diff_total:
            ends["differs"] += diff_total
        if reported_within > len(in_day_diffs):
            faults.append(
                f"instance {inst} totals report {reported_within} differs within the day "
                f"but only {len(in_day_diffs)} {DIFF_LINE[of]} lines were timestamped within the day"
            )
        elif reported_span > 0:
            lo = span_lo.get(inst, start)
            hi = span_hi.get(inst, end)
            span_diffs = [text for ts, text in diff_entries if ts is not None and lo <= ts <= hi]
            if reported_span > len(span_diffs):
                faults.append(
                    f"instance {inst} totals report {reported_span} differs across the day boundary "
                    f"but only {len(span_diffs)} {DIFF_LINE[of]} lines were logged in that span"
                )

    for inst, times in sorted(served_in_day.items()):
        inst_procs = [
            ([line.at for line in proc_lines], proc_lines)
            for proc_lines in active_procs_by_instance.get(inst, ())
        ]
        known_stops = forced_by_instance.get(inst, ())
        explained_stops = [at for process, at in known_stops if process in explained_set]
        uncovered: dict[int, int] = {}
        missing_process_times: list[int] = []
        for t in times:
            covered = False
            for p_times, proc_lines in inst_procs:
                idx = bisect.bisect_left(p_times, t)
                # A flush and a request in the same millisecond floor to the
                # same timestamp, so skip same-millisecond zero-arrived lines.
                while (
                    idx < len(proc_lines)
                    and proc_lines[idx].at == t
                    and proc_lines[idx].totals.get("arrived", 0) == 0
                ):
                    idx += 1
                if (
                    idx < len(proc_lines)
                    and proc_lines[idx].at <= t + SILENT
                    and (
                        proc_lines[idx].totals.get("arrived", 0) > 0
                        # A process already reporting before t is not a
                        # post-crash replacement and has positive day_arrived.
                        or p_times[0] < t
                    )
                ):
                    covered = True
                    break
            if covered:
                continue
            # An explained forced stop may have served requests after its last line
            # within the ten-minute reporting window before it died.
            if any(at < t <= at + SILENT for at in explained_stops):
                continue
            if not any(at < t <= at + SILENT for _process, at in known_stops):
                missing_process_times.append(t)
                if inst in explained_set:
                    continue
            bucket = (t - start) // SILENT
            if bucket not in uncovered:
                uncovered[bucket] = t
        if missing_process_times:
            forced[inst] = missing_process_times[-1]
        for bucket in sorted(uncovered):
            faults.append(f"instance {inst} served at {uncovered[bucket]} with no totals line")

    for word in sorted(ends):
        if word == "arrived" or not _is_known_word(of, word):
            faults.append(f"unknown end word {word!r} for {of}")
    if len(forced) > FORCED:
        faults.append(f"{len(forced)} processes were ended by force, more than {FORCED}")
    unexplained = {who: at for who, at in forced.items() if who not in explained_set}
    wrong = {
        word: n
        for word, n in sorted(ends.items())
        if word in WRONG_WORDS[of]
        or word.split(".")[0] in WRONG_PREFIXES[of]
        or word == "arrived"
        or not _is_known_word(of, word)
    }
    whole = not faults and not unexplained
    sorted_apart = sorted(apart)
    apart_sha256 = hashlib.sha256("".join(f"{one}\n" for one in sorted_apart).encode("utf-8")).hexdigest()
    result: dict[str, Any] = {
        "of": of,
        "start": _iso_ms(start),
        "end": _iso_ms(end),
        "processes": processes,
        "arrived": arrived,
        "compared": compared,
        "ends": dict(sorted(ends.items())),
        "faults": len(faults),
        "first_of_them": faults[:20],
        "ended_by_force": dict(sorted(forced.items())),
        "unexplained": sorted(unexplained),
        "wrong": wrong,
        "apart": len(sorted_apart),
        "apart_sha256": apart_sha256,
        "whole": whole,
    }
    if size:
        result.update({
            "size": True,
            "served": size_served,
            "served_least": SIZE_SERVED_LEAST,
            "held_back_compared": size_held_back_compared,
            "held_back_least": SIZE_HELD_BACK_LEAST,
            "held_back_ends": dict(sorted(held_back_ends.items())),
            "counts": (
                whole
                and not wrong
                and size_served >= SIZE_SERVED_LEAST
                and size_held_back_compared >= SIZE_HELD_BACK_LEAST
            ),
        })
    else:
        result["least"] = least
        result["counts"] = whole and not wrong and compared >= least
    return result, sorted_apart


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--of", choices=sorted(METRIC), required=True)
    parser.add_argument("--start", type=boundary_milliseconds, required=True)
    parser.add_argument("--end", type=boundary_milliseconds)
    parser.add_argument("--size", action="store_true")
    parser.add_argument("--served", type=Path, required=True, metavar="FILE")
    parser.add_argument("--apart", type=Path)
    parser.add_argument("--explained", action="append", default=[], metavar="PROCESS")
    parser.add_argument("--earlier", action="append", type=non_negative_int, default=[], metavar="N")
    parser.add_argument("logs", nargs="*")
    args = parser.parse_args(argv)
    if args.size and args.of != "heartbeat":
        parser.error("--size is only for --of heartbeat")
    if args.end is not None and not args.size:
        parser.error("--end requires --size")
    if args.size and args.earlier:
        parser.error("--earlier cannot be used with --size")
    if len(args.earlier) > EARLIER_MAX:
        parser.error(f"--earlier takes at most {EARLIER_MAX} days")
    end = args.end if args.end is not None else args.start + DAY_MS
    if args.size and end <= args.start:
        parser.error("--end must be after --start")
    try:
        with args.served.open(encoding="utf-8") as handle:
            served = read_served(handle)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    with fileinput.input(args.logs, encoding="utf-8") as lines:
        found, apart = day(
            lines,
            args.of,
            args.start,
            end,
            served,
            args.explained,
            args.earlier,
            size=args.size,
        )
    if args.apart:
        args.apart.write_text("".join(f"{one}\n" for one in apart), encoding="utf-8")
    print(json.dumps(found, indent=2))
    return 0 if found["counts"] else 1


if __name__ == "__main__":
    sys.exit(main())
