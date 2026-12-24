#!/usr/bin/env python3
"""Say whether a comparison left nothing out of a day, and what it found
(docs/design/fast-admission-terminals.md, section 8.1, "A day that counts").

Each process that compares counts every request in the comparison's scope as it
arrives, and by one word as it ends, and writes its totals since it started, whole,
once a minute, and with last=1 once its last request has ended:

    <instance> ... metric=<what> process=<hex> last=<0|1> at_ms=<epoch> totals={"arrived":<n>,"<word>":<n>,...}

The edge's totals line and Python's heartbeat_rules totals line may carry a
second member after totals={...}, written " held_back={...}". For --of settle
without --size it is read and ignored. For --of settle --size it is required on
every edge_settles totals line, validated strictly (valid JSON with no duplicate
keys, whole numbers of zero or more, valid held-back settle outcome words, never
exceeding totals for any word cumulatively or in any step between lines, and
monotonic across lines), and used to check step 11's reference hundredth. For
--of heartbeat it is validated strictly (valid JSON with no duplicate keys,
whole numbers of zero or more, keys of the form <same|differs>@YYYY-MM-DDTHH
naming a valid UTC admission hour, at most 28 distinct hours, never exceeding
totals for any word cumulatively or in any step between lines, and monotonic
across lines with eviction only of strictly older hours when full) and used by
--size to check step 12's hundredth from streams admitted in UTC hours starting
at least HELD_BACK_CLOCK_SKEW_MS after --start.

Those counted apart, by a reason that leaves the request to be looked up, have a line
of their own, numbered among their process's of that word:

    <instance> ... fastpath.heartbeat_rules_apart process=<hex> end=<word> number=<n> authorization_id=<id> ...
    <instance> ... fastpath.settle_apart process=<hex> end=<word> number=<n> authorization_id=<id>

Each request that differs also has a line of its own:

    <instance> ... fastpath.heartbeat_rules_differ authorization_id=<id> ...
    <instance> ... fastpath.settle_differs authorization_id=<id> ...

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
  every count a whole number of zero or more, and no more ended than arrived.
  A line that fails is a fault and counts for nothing.
- For every served request at time t on an instance within the day, some process
  on that instance must have a valid totals line (including one with last=1) at
  or after t and no later than ten minutes after t. The --served file must name
  at least one request within [start, end); an empty or out-of-window --served
  file is a fault. Missing coverage is reported
  once per instance and ten minutes. An instance that served within the day with
  no process at all is reported as such and counts among the five ended by force;
  it may be explained by its instance word. An instance with totals lines that is
  absent from --served is not a fault (the served log is sampled), and its counts
  count.
- A process's day is the difference between its last line from before the day and
  the first from after it by which everything that arrived had ended, or its line
  with last=1. Only what ended between two of its lines within the day counts
  towards the required minimum. Totals that go down, any totals line after a
  process's line with last=1 (for every process read, wherever its lines fall),
  gaps over ten minutes between a process's lines in the day, or requests still
  open at a process's close are faults.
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
  check for lost differs lines both strictly within [start, end) and across the
  closing span [had, close]. Explaining a stop never clears any of these.
- For --of heartbeat, every key in totals must belong to the closed heartbeat
  vocabulary; an unknown word is a fault and discards the line. For --of settle
  --size, every key in totals and held_back and every end in settle_apart must
  belong to the settle vocabulary written by the edge; an unknown or disallowed
  word is a fault.
- Wrong ends in a comparison day are differs, answered, any asked or
  asked.<reason>, any failed or failed.<reason>, and for --of settle,
  passed.no_rules. For --of settle --size, answered and asked.<reason> are
  normal step 11 outcomes while differs, passed.no_rules, and failed.<reason>
  remain wrong ends.
- The day must compare at least the larger of 1,000 and half the mean of any
  --earlier days (reported as "least" in the output).
- For --size (with optional --end, defaulting to 24 hours after --start), the
  window [start, end) may be any positive length, --earlier is not accepted,
  and the size or day counts when it is whole with no wrong ends, at least
  1,000 requests were served by the new path strictly within the window
  (heartbeat_marked for --of heartbeat; answered for --of settle), and at least
  10 held-back requests were compared strictly within the window (from streams
  admitted in UTC hours starting at least HELD_BACK_CLOCK_SKEW_MS after start
  and before end for --of heartbeat; held_back same and differs for --of
  settle).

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
SETTLE_SERVED = ("answered",)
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
SETTLE_PLAIN_WORDS = frozenset({
    "arrived",
    "same",
    "differs",
    "answered",
    "lost",
    "undecided",
    "unanswered",
    "expired",
    "no_verdict",
})
SETTLE_REASON_HEADS = frozenset({"passed", "gap", "failed", "asked"})
SETTLE_HELD_BACK_PLAIN_WORDS = frozenset({
    "same",
    "differs",
    "lost",
    "undecided",
    "unanswered",
    "expired",
    "no_verdict",
})
SETTLE_HELD_BACK_REASON_HEADS = frozenset({"passed", "gap", "failed"})
SETTLE_REASON_TOKEN = re.compile(r"^[a-z0-9_-]+$")
HEARTBEAT_HELD_BACK_KEY = re.compile(r"^(same|differs)@([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2})$")
METRIC = {"heartbeat": "heartbeat_rules", "settle": "edge_settles"}
APART_LINE = {"heartbeat": "fastpath.heartbeat_rules_apart", "settle": "fastpath.settle_apart"}
DIFF_LINE = {"heartbeat": "fastpath.heartbeat_rules_differ", "settle": "fastpath.settle_differs"}
WRONG_WORDS = {
    "heartbeat": frozenset({"differs", "answered"}),
    "settle": frozenset({"differs", "passed.no_rules", "answered"}),
}
WRONG_PREFIXES = frozenset({"failed", "asked"})
SIZE_WRONG_WORDS = {
    "heartbeat": WRONG_WORDS["heartbeat"],
    "settle": frozenset({"differs", "passed.no_rules"}),
}
SIZE_WRONG_PREFIXES = {
    "heartbeat": WRONG_PREFIXES,
    "settle": frozenset({"failed"}),
}
# The words that have a line each. Of a word with a reason after a dot, what is before it.
APART = {
    "heartbeat": ("no_verdict", "decided", "other_sequence", "not_asked"),
    "settle": ("undecided", "unanswered", "lost", "expired", "no_verdict", "gap", "failed"),
}
TOTALS = re.compile(
    r"\bmetric=(\w+) process=([0-9a-f]+) last=([01]) at_ms=(\d+) "
    r"totals=(\{[^{}]*\})(?: held_back=(\{[^{}]*\}))?\s*$"
)
ONE_APART = re.compile(
    r"\b(fastpath\.\w+_apart) process=([0-9a-f]+) end=(\S+) number=(\d+) authorization_id=(\S+)"
)
ONE_DIFF = re.compile(
    r"\b(fastpath\.(?:heartbeat_rules_differ|settle_differs)) authorization_id=(\S+)"
)
METRIC_TAG = {of: re.compile(rf"\bmetric={re.escape(name)}\b") for of, name in METRIC.items()}
APART_TAG = {of: re.compile(rf"\b{re.escape(name)}\b") for of, name in APART_LINE.items()}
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


def _is_settle_word(word: str, *, held_back: bool = False) -> bool:
    """Return True when word belongs to the edge's settle totals or held_back vocabulary."""
    if "." not in word:
        return word in (SETTLE_HELD_BACK_PLAIN_WORDS if held_back else SETTLE_PLAIN_WORDS)
    head, _, reason = word.partition(".")
    heads = SETTLE_HELD_BACK_REASON_HEADS if held_back else SETTLE_REASON_HEADS
    return head in heads and SETTLE_REASON_TOKEN.fullmatch(reason) is not None


def read(lines: Iterable[str], of: str, *, size: bool = False) -> Parsed:
    """Read each process's valid totals in order, its instance, its apart lines,
    each instance's differs lines, and any line-level faults."""
    said_raw: dict[str, set[tuple[str, int, bool, str, str | None]]] = defaultdict(set)
    proc_instances: dict[str, set[str]] = defaultdict(set)
    apart: dict[tuple[str, str], dict[int, str]] = defaultdict(dict)
    diffs: dict[str, set[tuple[int | None, str]]] = defaultdict(set)
    faults: set[str] = set()
    want_metric = METRIC[of]
    want_apart = APART_LINE[of]
    want_diff = DIFF_LINE[of]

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
                    or first in {want_apart, want_diff}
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
            said_raw[process].add((instance, int(at_str), last == "1", raw_totals, raw_held_back))
        elif METRIC_TAG[of].search(text):
            m_any = TOTALS.search(text)
            if m_any and m_any.group(1) == want_metric:
                faults.add(f"totals line for process {m_any.group(2)} at {m_any.group(4)} has no instance")
            elif instance and not instance.startswith("metric="):
                faults.add(f"malformed {want_metric} totals line on {instance}")
            else:
                faults.add(f"malformed {want_metric} totals line")

        m_apart = ONE_APART.search(rest) if instance else None
        if m_apart and m_apart.group(1) == want_apart:
            _, process, word, num_str, authorization = m_apart.groups()
            proc_instances[process].add(instance)
            num = int(num_str)
            if of == "heartbeat" and word not in APART["heartbeat"]:
                faults.add(f"process {process} has unknown heartbeat apart end {word!r}")
            elif of == "settle" and size and (not _is_settle_word(word) or word.split(".")[0] not in APART["settle"]):
                faults.add(f"process {process} has unknown settle apart end {word!r}")
            elif num <= 0:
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
                elif of == "settle" and size and (
                    not _is_settle_word(word) or word.split(".")[0] not in APART["settle"]
                ):
                    faults.add(f"process {process} has unknown settle apart end {word!r}")
                elif num > 0:
                    existing = apart[process, word].get(num)
                    if existing is not None and existing != authorization:
                        faults.add(f"process {process} has conflicting authorizations for {word} number {num}")
                    else:
                        apart[process, word][num] = authorization
            else:
                faults.add(f"malformed {want_apart} line")

        m_diff = ONE_DIFF.search(rest) if instance else None
        if m_diff and m_diff.group(1) == want_diff:
            if log_ts is None:
                faults.add(f"line of {want_diff} on {instance} has no timestamp")
                diffs[instance].add((None, text))
            else:
                diffs[instance].add((log_ts, text))
        elif DIFF_TAG[of].search(text):
            m_any = ONE_DIFF.search(text)
            if m_any and m_any.group(1) == want_diff:
                faults.add(f"line of {want_diff} has no instance")
                diffs[""].add((None, text))
            else:
                faults.add(f"malformed {want_diff} line")
                diffs["" if not instance or instance == want_diff else instance].add((None, text))

    valid_totals: dict[str, list[Line]] = {}
    for process, found in sorted(said_raw.items()):
        parsed_lines: list[Line] = []
        for instance, at, last, raw_totals, raw_held_back in sorted(
            found, key=lambda item: (item[0], item[1], item[2], item[3], item[4] or ""),
        ):
            cleaned = _parse_counts(raw_totals, process=process, at=at, what="totals", faults=faults)
            if cleaned is None:
                continue
            if of == "heartbeat":
                unknown = next((k for k in cleaned if k not in HEARTBEAT_TOTAL_WORDS), None)
                if unknown is not None:
                    faults.add(f"process {process} has unknown heartbeat word {unknown!r} in totals at {at}")
                    continue
            elif of == "settle" and size:
                unknown = next((k for k in cleaned if not _is_settle_word(k)), None)
                if unknown is not None:
                    faults.add(f"process {process} has unknown settle word {unknown!r} in totals at {at}")
                    continue
            arrived_count = cleaned.get("arrived", 0)
            ended_count = sum(v for k, v in cleaned.items() if k != "arrived")
            if ended_count > arrived_count:
                faults.add(
                    f"process {process} has impossible totals at {at}: "
                    f"{ended_count} ended is more than {arrived_count} arrived"
                )
                continue
            cleaned_held: dict[str, int] = {}
            if of == "settle" and size:
                if raw_held_back is None:
                    faults.add(f"process {process} has no held_back at {at}")
                    continue
                parsed_held = _parse_counts(raw_held_back, process=process, at=at, what="held_back", faults=faults)
                if parsed_held is None:
                    continue
                bad_word = next((k for k in parsed_held if not _is_settle_word(k, held_back=True)), None)
                if bad_word is not None:
                    faults.add(
                        f"process {process} has invalid held_back at {at}: "
                        f"word {bad_word!r} is not a held-back settle outcome"
                    )
                    continue
                over = next((word for word, count in parsed_held.items() if count > cleaned.get(word, 0)), None)
                if over is not None:
                    faults.add(
                        f"process {process} has impossible held_back at {at}: "
                        f"{over} exceeds totals"
                    )
                    continue
                cleaned_held = parsed_held
            elif of == "heartbeat" and raw_held_back:
                parsed_held = _parse_counts(raw_held_back, process=process, at=at, what="held_back", faults=faults)
                if parsed_held is None:
                    continue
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
                    continue
                if len(held_hours) > HEARTBEAT_HELD_BACK_HOURS:
                    faults.add(
                        f"process {process} has invalid held_back at {at}: "
                        f"more than {HEARTBEAT_HELD_BACK_HOURS} admission hours"
                    )
                    continue
                over = next((word for word, count in held_by_word.items() if count > cleaned.get(word, 0)), None)
                if over is not None:
                    faults.add(
                        f"process {process} has impossible held_back at {at}: "
                        f"{over} exceeds totals"
                    )
                    continue
                cleaned_held = parsed_held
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
    of: str = "heartbeat",
    words: Sequence[str] = COMPARED,
) -> int:
    """How many held-back ends of `words` ended between the first and the last
    of the process's lines within [start, end), less those in flight at the
    first line. For heartbeat, only streams admitted in UTC hours starting at
    least HELD_BACK_CLOCK_SKEW_MS after start and before end are counted."""
    within = [line for line in lines if start <= line.at < end]
    if not within:
        return 0
    first, last = within[0], within[-1]
    if of == "settle":
        delta = sum(
            max(0, last.held_back.get(word, 0) - first.held_back.get(word, 0))
            for word in words
        )
        return max(0, delta - first.open)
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


def faults_of(
    process: str,
    lines: list[Line],
    start: int,
    end: int,
    *,
    of: str = "heartbeat",
    size: bool = False,
) -> list[str]:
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
        elif of == "settle" and size:
            if any(after.held_back.get(word, 0) < n for word, n in one.held_back.items()):
                found.append(f"process {process} counts less held_back at {after.at} than at {one.at}")
            for word, count in sorted(after.held_back.items()):
                hb_inc = count - one.held_back.get(word, 0)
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
        if of not in {"heartbeat", "settle"}:
            raise ValueError(f"--size is not supported for --of {of}")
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
    parsed = read(lines, of, size=size)
    totals, instances, numbered, diffs = parsed.totals, parsed.instances, parsed.apart, parsed.diffs
    faults: list[str] = list(parsed.faults)
    apart: set[str] = set()
    forced: dict[str, int] = {}
    explained_set = set(explained)
    processes = arrived = compared = 0
    size_served = size_held_back_compared = 0
    served_words = HEARTBEAT_SERVED if of == "heartbeat" else SETTLE_SERVED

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
            faults += faults_of(process, said, start, end, of=of, size=size)
            continue

        within = [line for line in said if start <= line.at < end]
        if within:
            diff_increase = within[-1].totals.get("differs", 0) - within[0].totals.get("differs", 0)
            if diff_increase > 0:
                within_differs_by_instance[inst] += diff_increase

        if close.open:
            faults.append(f"process {process} has {close.open} at {close.at} that arrived and did not end")
        if not whole and close.at < end:
            forced[process] = close.at
            forced_by_instance[inst].append((process, close.at))
        faults += faults_of(process, said, start, end, of=of, size=size)
        compared += surely_within(said, start, end)
        if size:
            size_served += surely_within(said, start, end, words=served_words)
            size_held_back_compared += surely_within_held_back(said, start, end, of=of, words=COMPARED)
            had_held = before_line.held_back if before_line is not None else {}
            if of == "settle":
                for word, n in close.held_back.items():
                    delta = n - had_held.get(word, 0)
                    if delta > 0:
                        held_back_ends[word] += delta
            else:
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
        arrived += came.pop("arrived", 0)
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
        inst_lines = lines_by_instance.get(inst, [])
        no_process = not any(line.at >= start for line in inst_lines) and not forced_by_instance.get(inst)
        if no_process:
            forced[inst] = times[-1]
        if no_process and inst in explained_set:
            continue
        report_times = sorted(line.at for line in inst_lines)
        explained_stops = [at for process, at in forced_by_instance.get(inst, ()) if process in explained_set]
        uncovered: dict[int, int] = {}
        for t in times:
            idx = bisect.bisect_left(report_times, t)
            if idx < len(report_times) and report_times[idx] <= t + SILENT:
                continue
            # An explained forced stop may have served requests after its last line
            # within the ten-minute reporting window before it died.
            if any(at < t <= at + SILENT for at in explained_stops):
                continue
            bucket = (t - start) // SILENT
            if bucket not in uncovered:
                uncovered[bucket] = t
        for bucket in sorted(uncovered):
            faults.append(f"instance {inst} served at {uncovered[bucket]} with no totals line")

    if len(forced) > FORCED:
        faults.append(f"{len(forced)} processes were ended by force, more than {FORCED}")
    unexplained = {who: at for who, at in forced.items() if who not in explained_set}
    wrong_words = SIZE_WRONG_WORDS[of] if size else WRONG_WORDS[of]
    wrong_prefixes = SIZE_WRONG_PREFIXES[of] if size else WRONG_PREFIXES
    wrong = {
        word: n
        for word, n in sorted(ends.items())
        if word in wrong_words or word.split(".")[0] in wrong_prefixes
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
    parser.add_argument("--of", choices=sorted(APART), required=True)
    parser.add_argument("--start", type=boundary_milliseconds, required=True)
    parser.add_argument("--end", type=boundary_milliseconds)
    parser.add_argument("--size", action="store_true")
    parser.add_argument("--served", type=Path, required=True, metavar="FILE")
    parser.add_argument("--apart", type=Path)
    parser.add_argument("--explained", action="append", default=[], metavar="PROCESS")
    parser.add_argument("--earlier", action="append", type=non_negative_int, default=[], metavar="N")
    parser.add_argument("logs", nargs="*")
    args = parser.parse_args(argv)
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
