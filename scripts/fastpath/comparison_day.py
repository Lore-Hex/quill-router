#!/usr/bin/env python3
"""Say whether a comparison left nothing out of a day, and what it found
(docs/design/fast-admission-terminals.md, section 8.1, "A day that counts").

Each process that compares counts every request in the comparison's scope as it
arrives, and by one word as it ends, and writes its totals since it started, whole,
once a minute, and with last=1 once its last request has ended:

    <instance> ... metric=<what> process=<hex> last=<0|1> at_ms=<epoch> totals={"arrived":<n>,"<word>":<n>,...}

For --of edge_heartbeat, and for --of settle when its file carries systemd
invocation ids, each log entry is five tab-separated columns from
fastpath_journal:

    <node>\t<timestamp>\t<jsonPayload._SYSTEMD_INVOCATION_ID>\t<jsonPayload.INVOCATION_ID>\t<jsonPayload.MESSAGE>

A process is known by systemd's invocation id (32 lowercase hex characters) and
by nothing else. Process lines carry it in column 3; systemd's "Started
fastpath.service ..." start lines carry it in column 4. A missing or malformed
id, one id on two nodes, or one id with two start lines is a fault.

A life is one invocation id on one node. It begins at its systemd start line,
or before the read for the first life of a node. It ends at its comparison
totals last=1 line, or else at the next systemd start on that node, or else it
is still running. Every life overlapping [start, end) is judged, including one
that wrote no totals line at all and one whose last totals line was before
start while its end is inside the day. One that ended without last=1 is a
forced stop, counted in the five and named with --explained as NODE/ID. A life
that began in the day counts from zero with its first report included; one that
began before counts from its last line before start; one that began at or after
end counts for nothing, faults and failures included.

Each sampled request in --served belongs to the life covering its time on its
node. At each totals line of a life from start onward, the life's sampled
requests up to one second before the line cannot exceed what arrived since; at
last=1 none is left out. When a life has both comparison and pass totals with
last=1, comparison arrivals must agree with pass totals as far as both count
the same requests.

For --of heartbeat (Python's Cloud Run instances, no systemd) and for --of
settle without invocation ids, each line names its instance first and its RFC
3339 timestamp second, and processes are read by process=<hex>.

It prints what it found as JSON, writes the authorizations of those counted
apart to the --apart file one per line, and exits 1 unless the day counts.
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
# Margin between a sampled request's balancer timestamp and a node's periodic
# totals clock; not applied at last=1, which is written after all requests end.
SAMPLE_SKEW_MS = 1_000
# Permitted clock skew between an admitting process's created_at hour and a
# heartbeat router's snapshot time (design sections 4.1 and 4.5).
HELD_BACK_CLOCK_SKEW_MS = 60_000
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
INT64_MAX = (1 << 63) - 1
INT64_MIN = -(1 << 63)
GO_WRITERS = frozenset({"settle", "edge_heartbeat"})
PASS_TOTAL_KEYS = frozenset({"passes", "aborted", "cut", "added", "status"})
PASS_ADDED_BUCKETS = frozenset({
    "le_5ms", "le_10ms", "le_25ms", "le_50ms", "le_100ms", "le_250ms", "le_1s", "gt_1s",
})
PASS_STATUS_KEY = re.compile(r"^(?:none|[1-9][0-9]{2})$")
INVOCATION_ID = re.compile(r"^[0-9a-f]{32}$")
STARTED_SERVICE = re.compile(r"^Started fastpath\.service(?:\s|\.|$)")
BOUNDARY_PRECISION_ERROR = "window boundary cannot be finer than whole milliseconds"
COMPARED = ("same", "differs")
HEARTBEAT_SERVED = ("heartbeat_marked",)
HEARTBEAT_HELD_BACK_HOURS = 28
HEARTBEAT_TOTAL_WORDS = frozenset({
    "arrived", "same", "differs", "no_verdict", "decided", "other_sequence",
    "not_leased", "not_taken", "not_asked", "heartbeat_marked", "failed", "answered",
})
HEARTBEAT_HELD_BACK_KEY = re.compile(r"^(same|differs)@([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2})$")
METRIC = {"heartbeat": "heartbeat_rules", "settle": "edge_settles", "edge_heartbeat": "edge_heartbeats"}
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
    "arrived", "same", "differs", "owner_refused", "owner_retry", "retry", "row_changed",
    "unanswered", "gap.body", "failed.panic", "failed.body", "failed.busy",
    "passed.no_rules", "passed.content_type", "passed.body", "passed.row_canceled",
    "passed.row_unread", "passed.not_marked", "passed.row_unreadable", "passed.no_snapshot",
    "passed.boot_unread", "passed.boot_unchecked", "passed.usage_overflow", "passed.other",
})
SETTLE_PLAIN_WORDS = frozenset({
    "arrived", "same", "differs", "answered", "asked",
    "undecided", "unanswered", "lost", "expired", "no_verdict",
})
SETTLE_PASS_REASONS = frozenset({
    "body", "ticket_form", "ticket_signature", "ticket_claims", "ticket_audience", "refund",
    "ticket_binding", "snapshot_hash", "excluded", "decide_off", "price", "usage",
    "ticket_expired", "ticket_epoch", "journal_region", "not_marked", "settled",
    "not_as_written", "not_the_tickets", "not_let_in", "no_provider_name", "unrecordable",
    "record_too_large", "no_rules", "not_taken", "no_row", "other",
})
SETTLE_FAILED_REASONS = frozenset({
    "panic", "busy", "body", "row_unread", "no_snapshot", "no_admitter", "other",
})
_REASON_TOKEN = re.compile(r"^[a-z0-9_-]+$")
EDGE_HEARTBEAT_PROCESS = re.compile(r"^[0-9a-f]{16}$")
EDGE_HEARTBEAT_DIFF_WHATS = frozenset({
    "accept_vs_refuse", "refuse_vs_accept", "refusal_status", "refusal_reason",
    "seq", "cap_micro", "running_micro", "clamped_running", "answer_body",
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
APART_TAG = {of: re.compile(rf"\b{re.escape(name)}\b") for of, name in APART_LINE.items() if name is not None}
DIFF_TAG = {of: re.compile(rf"\b{re.escape(name)}\b") for of, name in DIFF_LINE.items()}
PASS_TOTAL_PREFIX = {
    "settle": "fastpath edge settle pass total: ",
    "edge_heartbeat": "fastpath edge heartbeat pass total: ",
}
PASS_TOTAL_RE = {
    of: re.compile(
        rf"\b{re.escape(prefix)}process=([0-9a-f]+) started_ms=(\d+) last=([01]) at_ms=(\d+) totals=(\{{.*\}})\s*$"
    )
    for of, prefix in PASS_TOTAL_PREFIX.items()
}
PASS_TOTAL_TAG = {of: re.compile(rf"\b{re.escape(prefix)}") for of, prefix in PASS_TOTAL_PREFIX.items()}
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


class PassLine(NamedTuple):
    """One validated pass totals snapshot from fastpath/internal/edge/pass_timing.go."""

    at: int
    started_ms: int
    last: bool
    process: str
    passes: int
    aborted: int
    cut: int
    added: Mapping[str, int]
    status: Mapping[str, int]


class Life(NamedTuple):
    """One systemd invocation id on one node, with all its lines and per-life faults."""

    instance: str
    invocation: str
    started_at: int | None
    totals: list[Line]
    pass_totals: list[PassLine]
    diffs: set[tuple[int | None, str]]
    apart: dict[str, dict[int, str]]
    faults: list[str]


class Parsed(NamedTuple):
    """Everything read from the comparison's log lines."""

    totals: dict[str, list[Line]]
    instances: dict[str, str]
    apart: dict[tuple[str, str], dict[int, str]]
    diffs: dict[str, set[tuple[int | None, str]]]
    faults: list[str]
    lives: tuple[Life, ...] = ()
    use_invocations: bool = False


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
    """Parse an ASCII RFC 3339 timestamp with Z or [+-]HH:MM into UTC (whole second, nanoseconds)."""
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
        offset_seconds = (hh * 60 + mm) * 60 * (-1 if sign == "-" else 1)
    try:
        utc_second = (local - dt.timedelta(seconds=offset_seconds)).replace(tzinfo=dt.UTC)
    except OverflowError:
        return None
    return utc_second, int(f"{frac or '':0<9}")


def parse_boundary_utc(text: str) -> tuple[dt.datetime, int]:
    """Parse a window boundary timestamp into UTC, refusing sub-millisecond precision."""
    parsed = parse_rfc3339(text)
    if parsed is None:
        raise ValueError(f"not an RFC 3339 time: {text!r}")
    if parsed[1] % 1_000_000 != 0:
        raise ValueError(BOUNDARY_PRECISION_ERROR)
    return parsed


def boundary_milliseconds(text: str) -> int:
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
        try:
            at = milliseconds(parts[1])
        except argparse.ArgumentTypeError as exc:
            raise ValueError(f"served line {number}: {exc}") from exc
        served[parts[0]].append(at)
    return dict(served)


def _json_object(raw: str) -> tuple[dict[str, Any] | None, str | None]:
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
        return None, "not valid JSON"
    if duplicate or not isinstance(loaded, dict):
        return None, "duplicate keys"
    return loaded, None


def _parse_counts(
    raw: str, *, process: str, at: int, what: str, faults: set[str], max_value: int | None = None,
) -> dict[str, int] | None:
    loaded, err = _json_object(raw)
    if loaded is None:
        faults.add(f"process {process} has invalid {what} at {at}: {err}")
        return None
    cleaned: dict[str, int] = {}
    for key, value in loaded.items():
        if type(key) is not str or not key or type(value) is not int or value < 0:
            faults.add(
                f"process {process} has invalid {what} at {at}: "
                f"count for {key!r} is not a whole number of zero or more"
            )
            return None
        if max_value is not None and value > max_value:
            faults.add(f"process {process} has invalid {what} at {at}: count for {key!r} exceeds int64 range")
            return None
        cleaned[key] = value
    return cleaned


def _validate_totals_entry(
    of: str, who: str, proc_tag: str, instance: str, at: int, last: bool,
    raw_totals: str, raw_held_back: str, faults: set[str],
) -> Line | None:
    max_count = INT64_MAX if of in GO_WRITERS else None
    bad = False
    if of == "edge_heartbeat" and not EDGE_HEARTBEAT_PROCESS.fullmatch(proc_tag):
        faults.add(f"process {who} has invalid edge_heartbeats process id at {at}: expected 16 lowercase hex characters")
        bad = True
    if of in GO_WRITERS and at > INT64_MAX:
        faults.add(f"process {who} has invalid totals at {at}: at_ms exceeds int64 range")
        bad = True
    cleaned = _parse_counts(raw_totals, process=who, at=at, what="totals", faults=faults, max_value=max_count)
    if cleaned is None:
        bad = True
    else:
        unknown = next((k for k in cleaned if not _is_known_word(of, k)), None)
        if unknown is not None:
            if of == "heartbeat":
                faults.add(f"process {who} has unknown heartbeat word {unknown!r} in totals at {at}")
            else:
                faults.add(f"process {who} has invalid totals at {at}: unknown word {unknown!r} for {of}")
            bad = True
        else:
            arrived_count = cleaned.get("arrived", 0)
            ended_count = sum(v for k, v in cleaned.items() if k != "arrived")
            if ended_count > arrived_count:
                faults.add(
                    f"process {who} has impossible totals at {at}: {ended_count} ended is more than {arrived_count} arrived"
                )
                bad = True
    cleaned_held: dict[str, int] = {}
    if raw_held_back:
        parsed_held = _parse_counts(raw_held_back, process=who, at=at, what="held_back", faults=faults, max_value=max_count)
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
                    faults.add(f"process {who} has invalid held_back at {at}: key {key!r} is not <same|differs>@YYYY-MM-DDTHH")
                    held_bad = True
                    break
                if hour_ms > at + HELD_BACK_CLOCK_SKEW_MS:
                    faults.add(f"process {who} has future held_back admission hour {matched_key.group(2)!r} at {at}")
                    held_bad = True
                    break
                held_by_word[matched_key.group(1)] += value
                held_hours.add(matched_key.group(2))
            if held_bad:
                bad = True
            elif len(held_hours) > HEARTBEAT_HELD_BACK_HOURS:
                faults.add(f"process {who} has invalid held_back at {at}: more than {HEARTBEAT_HELD_BACK_HOURS} admission hours")
                bad = True
            elif cleaned is not None:
                over = next((w for w, c in held_by_word.items() if c > cleaned.get(w, 0)), None)
                if over is not None:
                    faults.add(f"process {who} has impossible held_back at {at}: {over} exceeds totals")
                    bad = True
                else:
                    cleaned_held = parsed_held
        else:
            unknown_held = next((k for k in parsed_held if not _is_known_word(of, k)), None)
            if unknown_held is not None:
                faults.add(f"process {who} has invalid held_back at {at}: unknown word {unknown_held!r} for {of}")
                bad = True
            elif of == "edge_heartbeat" and parsed_held:
                faults.add(f"process {who} has non-empty held_back at {at}: expected empty object")
                bad = True
            elif of == "edge_heartbeat" and raw_held_back != "{}":
                faults.add(f"process {who} has invalid held_back at {at}: expected empty object {{}}")
                bad = True
    elif of == "edge_heartbeat":
        faults.add(f"process {who} is missing held_back={{}} at {at}")
        bad = True
    return None if (bad or cleaned is None) else Line(at, last, cleaned, instance, cleaned_held)


def _dedup_and_sort_lines(parsed_lines: list[Line]) -> list[Line]:
    deduped: list[Line] = []
    seen: set[tuple[int, bool, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...], str]] = set()
    for one in parsed_lines:
        sig = (one.at, one.last, tuple(sorted(one.totals.items())), tuple(sorted(one.held_back.items())), one.instance)
        if sig not in seen:
            seen.add(sig)
            deduped.append(one)
    deduped.sort(
        key=lambda one: (
            one.at, one.last, one.totals.get("arrived", 0), sum(one.totals.values()),
            sorted(one.totals.items()), sum(one.held_back.values()), sorted(one.held_back.items()), one.instance,
        )
    )
    return deduped


def _parse_pass_totals(
    raw: str, *, who: str, at: int, started_ms: int, last: bool, proc_tag: str, faults: set[str],
) -> PassLine | None:
    """Validate one pass totals JSON object as written by pass_timing.go."""
    loaded, err = _json_object(raw)
    if loaded is None:
        faults.add(f"process {who} has invalid pass totals at {at}: {err}")
        return None
    if set(loaded) != PASS_TOTAL_KEYS:
        faults.add(f"process {who} has invalid pass totals at {at}: unexpected keys")
        return None
    counts: dict[str, int] = {}
    for field in ("passes", "aborted", "cut"):
        val = loaded[field]
        if type(val) is not int or val < 0 or val > INT64_MAX:
            faults.add(f"process {who} has invalid pass totals at {at}: bad {field} count")
            return None
        counts[field] = val
    raw_added = loaded["added"]
    if not isinstance(raw_added, dict) or set(raw_added) != PASS_ADDED_BUCKETS:
        faults.add(f"process {who} has invalid pass totals at {at}: bad added buckets")
        return None
    added: dict[str, int] = {}
    for bucket, val in raw_added.items():
        if type(val) is not int or val < 0 or val > INT64_MAX:
            faults.add(f"process {who} has invalid pass totals at {at}: bad added count")
            return None
        added[bucket] = val
    raw_status = loaded["status"]
    if not isinstance(raw_status, dict):
        faults.add(f"process {who} has invalid pass totals at {at}: bad status map")
        return None
    status: dict[str, int] = {}
    for code, val in raw_status.items():
        if type(code) is not str or not PASS_STATUS_KEY.fullmatch(code) or type(val) is not int or val <= 0 or val > INT64_MAX:
            faults.add(f"process {who} has invalid pass totals at {at}: bad status entry")
            return None
        status[code] = val
    passes, aborted, cut = counts["passes"], counts["aborted"], counts["cut"]
    if sum(added.values()) != passes:
        faults.add(f"process {who} has impossible pass totals at {at}: added buckets do not sum to passes")
        return None
    if sum(status.values()) != passes:
        faults.add(f"process {who} has impossible pass totals at {at}: status counts do not sum to passes")
        return None
    none_count = status.get("none", 0)
    # In pass_timing.go, aborted requires a received HTTP status (> 0), and cut
    # requires either aborted or status == "none" (disjoint sets).
    if aborted > passes - none_count:
        faults.add(f"process {who} has impossible pass totals at {at}: aborted exceeds answered passes")
        return None
    if cut > aborted + none_count:
        faults.add(f"process {who} has impossible pass totals at {at}: cut exceeds aborted plus status none")
        return None
    return PassLine(at, started_ms, last, proc_tag, passes, aborted, cut, added, status)


def _record_apart(
    of: str, who: str, word: str, num: int, authorization: str,
    store: dict[str, dict[int, str]], faults: set[str],
) -> None:
    if of == "heartbeat" and word not in APART["heartbeat"]:
        faults.add(f"process {who} has unknown heartbeat apart end {word!r}")
        return
    if of != "heartbeat" and (word == "arrived" or not _is_known_word(of, word)):
        faults.add(f"process {who} has unknown apart word {word!r} in {APART_LINE[of]}")
        return
    if num <= 0:
        faults.add(f"process {who} has invalid {word} number {num}")
        return
    existing = store.setdefault(word, {}).get(num)
    if existing is not None and existing != authorization:
        faults.add(f"process {who} has conflicting authorizations for {word} number {num}")
    else:
        store[word][num] = authorization


def _has_invocation_format(raw_lines: Sequence[str], of: str) -> bool:
    pass_tag, apart_tag = PASS_TOTAL_TAG.get(of), APART_TAG.get(of)
    for raw in raw_lines:
        text = raw.rstrip("\r\n")
        if not text:
            continue
        if STARTED_SERVICE.search(text) or (pass_tag is not None and pass_tag.search(text)):
            return True
        parts = text.split("\t", 4)
        if len(parts) == 5:
            msg = parts[4]
            if (
                STARTED_SERVICE.match(msg)
                or METRIC_TAG[of].search(msg)
                or DIFF_TAG[of].search(msg)
                or (pass_tag is not None and pass_tag.search(msg))
                or (apart_tag is not None and apart_tag.search(msg))
            ):
                return True
    return False


def _read_invocations(lines: Iterable[str], of: str) -> Parsed:
    """Read fastpath_journal entries keyed by systemd invocation id."""
    want_metric, want_apart, want_diff = METRIC[of], APART_LINE[of], DIFF_LINE[of]
    diff_re = EDGE_HEARTBEAT_DIFF if of == "edge_heartbeat" else ONE_DIFF
    pass_re, pass_tag, apart_tag = PASS_TOTAL_RE[of], PASS_TOTAL_TAG[of], APART_TAG.get(of)

    inv_nodes: dict[str, set[str]] = defaultdict(set)
    inv_starts: dict[str, set[tuple[str, int, str]]] = defaultdict(set)
    inv_totals_raw: dict[str, set[tuple[str, int, bool, str, str, str]]] = defaultdict(set)
    inv_pass_raw: dict[str, set[tuple[str, str, int, bool, int, str]]] = defaultdict(set)
    inv_apart: dict[str, dict[str, dict[int, str]]] = defaultdict(dict)
    inv_diffs: dict[str, set[tuple[int | None, str]]] = defaultdict(set)
    inv_faults: dict[str, set[str]] = defaultdict(set)
    global_faults: set[str] = set()
    orphan_diffs: set[tuple[int | None, str]] = set()

    for raw in lines:
        text = raw.rstrip("\r\n")
        if not text:
            continue
        parts = text.split("\t", 4)
        if len(parts) != 5:
            if (
                METRIC_TAG[of].search(text) or pass_tag.search(text) or DIFF_TAG[of].search(text)
                or (apart_tag is not None and apart_tag.search(text)) or STARTED_SERVICE.search(text)
            ):
                global_faults.add(f"line for {of} is missing its invocation id column")
                if DIFF_TAG[of].search(text):
                    orphan_diffs.add((None, text))
            continue

        node, ts_str, proc_inv, sys_inv, msg = parts
        is_tot = bool(METRIC_TAG[of].search(msg))
        is_pass = bool(pass_tag.search(msg))
        is_apart = apart_tag is not None and bool(apart_tag.search(msg))
        is_diff = bool(DIFF_TAG[of].search(msg))
        is_start = bool(STARTED_SERVICE.match(msg))
        if not (is_tot or is_pass or is_apart or is_diff or is_start):
            continue

        node_ok = bool(node) and not any(ch.isspace() for ch in node)
        log_ts = _parse_timestamp_token(ts_str)
        if proc_inv and sys_inv:
            global_faults.add(f"line on {node or '<missing>'} carries both invocation id columns")
            if is_diff:
                orphan_diffs.add((log_ts, text))
            continue

        if is_start:
            if not node_ok:
                global_faults.add("systemd start line has no node")
            elif proc_inv or not sys_inv:
                global_faults.add(f"systemd start line on {node} is missing INVOCATION_ID")
            elif not INVOCATION_ID.fullmatch(sys_inv):
                global_faults.add(f"systemd start line on {node} has malformed invocation id {sys_inv!r}")
            elif log_ts is None:
                global_faults.add(f"systemd start line for {node}/{sys_inv} has invalid timestamp {ts_str!r}")
            else:
                inv_nodes[sys_inv].add(node)
                inv_starts[sys_inv].add((node, log_ts, msg))
            continue

        if sys_inv or not proc_inv:
            global_faults.add(f"line on {node or '<missing>'} is missing _SYSTEMD_INVOCATION_ID")
            if is_diff:
                orphan_diffs.add((log_ts, text))
            continue
        if not INVOCATION_ID.fullmatch(proc_inv):
            global_faults.add(f"line on {node or '<missing>'} has malformed invocation id {proc_inv!r}")
            if is_diff:
                orphan_diffs.add((log_ts, text))
            continue
        if not node_ok:
            global_faults.add(f"line for invocation {proc_inv} has no node")
            if is_diff:
                orphan_diffs.add((log_ts, text))
            continue

        inv_nodes[proc_inv].add(node)
        who = f"{node}/{proc_inv}"
        if is_tot:
            m_tot = TOTALS.search(msg)
            if m_tot and m_tot.group(1) == want_metric:
                _, proc_tag, last, at_str, raw_totals, raw_held_back = m_tot.groups()
                inv_totals_raw[proc_inv].add((node, int(at_str), last == "1", proc_tag, raw_totals, raw_held_back or ""))
            else:
                inv_faults[proc_inv].add(f"malformed {want_metric} totals line on {who}")
        if is_pass:
            m_pass = pass_re.search(msg)
            if m_pass:
                p_proc, p_started_str, p_last, p_at_str, p_raw = m_pass.groups()
                inv_pass_raw[proc_inv].add((node, p_proc, int(p_started_str), p_last == "1", int(p_at_str), p_raw))
            else:
                inv_faults[proc_inv].add(f"malformed pass totals line on {who}")
        if is_apart and want_apart is not None:
            m_apart = ONE_APART.search(msg)
            if m_apart and m_apart.group(1) == want_apart:
                _, _proc_tag, word, num_str, authorization = m_apart.groups()
                _record_apart(of, who, word, int(num_str), authorization, inv_apart[proc_inv], inv_faults[proc_inv])
            else:
                inv_faults[proc_inv].add(f"malformed {want_apart} line on {who}")
        if is_diff:
            m_diff = diff_re.search(msg)
            if m_diff and m_diff.group(1) == want_diff:
                if of == "edge_heartbeat" and not (INT64_MIN <= int(m_diff.group(3)) <= INT64_MAX):
                    inv_faults[proc_inv].add(f"malformed {want_diff} line")
                    inv_diffs[proc_inv].add((None, text))
                elif log_ts is None:
                    inv_faults[proc_inv].add(f"line of {want_diff} on {who} has no timestamp")
                    inv_diffs[proc_inv].add((None, text))
                else:
                    inv_diffs[proc_inv].add((log_ts, text))
            else:
                inv_faults[proc_inv].add(f"malformed {want_diff} line")
                inv_diffs[proc_inv].add((None, text))

    lives_list: list[Life] = []
    valid_totals: dict[str, list[Line]] = {}
    instances: dict[str, str] = {}
    all_apart: dict[tuple[str, str], dict[int, str]] = {}
    all_diffs: dict[str, set[tuple[int | None, str]]] = defaultdict(set)
    if orphan_diffs:
        all_diffs[""].update(orphan_diffs)

    for inv_id in sorted(inv_nodes):
        nodes = inv_nodes[inv_id]
        node = min(nodes)
        who = f"{node}/{inv_id}"
        if len(nodes) > 1:
            global_faults.add(f"invocation {inv_id} appears on more than one node: {', '.join(sorted(nodes))}")
        starts = inv_starts.get(inv_id, set())
        if len(starts) > 1:
            global_faults.add(f"invocation {inv_id} has more than one start line")
        started_at = min(item[1] for item in starts) if starts else None

        lf = inv_faults[inv_id]
        parsed_lines: list[Line] = []
        tot_proc_tags: set[str] = set()
        for inst, at, last, proc_tag, raw_totals, raw_held_back in sorted(inv_totals_raw.get(inv_id, set())):
            line = _validate_totals_entry(of, who, proc_tag, inst, at, last, raw_totals, raw_held_back, lf)
            if line is not None:
                tot_proc_tags.add(proc_tag)
                parsed_lines.append(line)
        if len(tot_proc_tags) > 1:
            lf.add(f"process {who} reports conflicting process tags in totals")
        dedup_totals = _dedup_and_sort_lines(parsed_lines)

        parsed_passes: list[PassLine] = []
        for _inst, p_proc, p_started, p_last, p_at, p_raw in sorted(inv_pass_raw.get(inv_id, set())):
            bad = False
            if not EDGE_HEARTBEAT_PROCESS.fullmatch(p_proc):
                lf.add(f"process {who} has invalid pass totals process id at {p_at}: expected 16 lowercase hex characters")
                bad = True
            if p_started > INT64_MAX or p_at > INT64_MAX:
                lf.add(f"process {who} has pass totals timestamp exceeding int64 range at {p_at}")
                bad = True
            elif p_at < p_started:
                lf.add(f"process {who} has pass totals at {p_at} before started_ms {p_started}")
                bad = True
            pl = _parse_pass_totals(p_raw, who=who, at=p_at, started_ms=p_started, last=p_last, proc_tag=p_proc, faults=lf)
            if not bad and pl is not None:
                parsed_passes.append(pl)

        dedup_passes: list[PassLine] = []
        seen_pass_sigs: set[tuple[Any, ...]] = set()
        for pl in parsed_passes:
            sig = (
                pl.at, pl.started_ms, pl.last, pl.process, pl.passes, pl.aborted, pl.cut,
                tuple(sorted(pl.added.items())), tuple(sorted(pl.status.items())),
            )
            if sig not in seen_pass_sigs:
                seen_pass_sigs.add(sig)
                dedup_passes.append(pl)
        dedup_passes.sort(
            key=lambda p: (p.at, p.last, p.passes, p.aborted, p.cut, sorted(p.added.items()), sorted(p.status.items()))
        )
        if len({p.process for p in dedup_passes}) > 1:
            lf.add(f"process {who} reports conflicting process tags in pass totals")
        if len({p.started_ms for p in dedup_passes}) > 1:
            lf.add(f"process {who} reports conflicting started_ms values in pass totals")
        for one_p, after_p in zip(dedup_passes, dedup_passes[1:], strict=False):
            if one_p.last:
                lf.add(f"process {who} has a pass totals line at {after_p.at} after its last=1 line at {one_p.at}")
            dp, da, dc = after_p.passes - one_p.passes, after_p.aborted - one_p.aborted, after_p.cut - one_p.cut
            dn = after_p.status.get("none", 0) - one_p.status.get("none", 0)
            if (
                dp < 0 or da < 0 or dc < 0
                or any(after_p.added[k] < one_p.added[k] for k in PASS_ADDED_BUCKETS)
                or any(after_p.status.get(k, 0) < v for k, v in one_p.status.items())
            ):
                lf.add(f"process {who} pass totals count less at {after_p.at} than at {one_p.at}")
            elif da > dp - dn or dc > da + dn:
                lf.add(f"process {who} has impossible pass totals step from {one_p.at} to {after_p.at}")

        life = Life(node, inv_id, started_at, dedup_totals, dedup_passes, set(inv_diffs.get(inv_id, set())), dict(inv_apart.get(inv_id, {})), sorted(lf))
        lives_list.append(life)
        instances[inv_id] = node
        if dedup_totals:
            valid_totals[inv_id] = dedup_totals
        for word, nums in life.apart.items():
            all_apart[(inv_id, word)] = nums
        if life.diffs:
            all_diffs[node].update(life.diffs)

    return Parsed(valid_totals, instances, all_apart, dict(all_diffs), sorted(global_faults), tuple(lives_list), True)


def _read_legacy(lines: Iterable[str], of: str) -> Parsed:
    """Read totals, apart, and differs lines keyed by process=<hex> (heartbeat
    and settle logs without systemd invocation ids)."""
    said_raw: dict[str, set[tuple[str, int, bool, str, str]]] = defaultdict(set)
    proc_instances: dict[str, set[str]] = defaultdict(set)
    apart_by_proc: dict[str, dict[str, dict[int, str]]] = defaultdict(dict)
    diffs: dict[str, set[tuple[int | None, str]]] = defaultdict(set)
    faults: set[str] = set()
    want_metric, want_apart, want_diff = METRIC[of], APART_LINE[of], DIFF_LINE[of]

    for raw in lines:
        text = raw.rstrip("\r\n")
        if not text:
            continue
        instance, log_ts, rest = "", None, ""
        if not text[0].isspace():
            parts = text.split(None, 1)
            if len(parts) == 2:
                first, after_first = parts
                if not (
                    _parse_timestamp_token(first) is not None
                    or first.startswith("metric=")
                    or first == want_diff
                    or (want_apart is not None and first == want_apart)
                ):
                    instance = first
                    second_parts = after_first.split(None, 1)
                    ts = _parse_timestamp_token(second_parts[0]) if len(second_parts) == 2 else None
                    log_ts, rest = (ts, second_parts[1]) if ts is not None else (None, after_first)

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
                _record_apart(of, process, word, int(num_str), authorization, apart_by_proc[process], faults)
            elif APART_TAG[of].search(text):
                m_any = ONE_APART.search(text)
                if m_any and m_any.group(1) == want_apart:
                    _, process, word, num_str, authorization = m_any.groups()
                    faults.add(f"line of {want_apart} for process {process} {word} number {num_str} has no instance")
                    _record_apart(of, process, word, int(num_str), authorization, apart_by_proc[process], faults)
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
        for instance, at, last, raw_totals, raw_held_back in sorted(found):
            line = _validate_totals_entry(of, process, process, instance, at, last, raw_totals, raw_held_back, faults)
            if line is not None:
                proc_instances[process].add(instance)
                parsed_lines.append(line)
        if parsed_lines:
            valid_totals[process] = _dedup_and_sort_lines(parsed_lines)

    instances: dict[str, str] = {}
    for process, insts in sorted(proc_instances.items()):
        if len(insts) > 1:
            faults.add(f"process {process} appears on more than one instance: {', '.join(sorted(insts))}")
        instances[process] = min(insts)

    apart = {(proc, word): nums for proc, by_word in apart_by_proc.items() for word, nums in by_word.items()}
    return Parsed(valid_totals, instances, apart, dict(diffs), sorted(faults))


def read(lines: Iterable[str], of: str) -> Parsed:
    if of == "edge_heartbeat":
        return _read_invocations(lines, of)
    if of == "settle":
        raw_lines = list(lines)
        return _read_invocations(raw_lines, of) if _has_invocation_format(raw_lines, of) else _read_legacy(raw_lines, of)
    return _read_legacy(lines, of)


def of_the_day(lines: list[Line], start: int, end: int) -> tuple[Line | None, Line, bool]:
    """What a process had strictly before its day, the line that its day ends
    with, and whether that one has everything."""
    before = [line for line in lines if line.at < start]
    for line in lines:
        if not line.open and (line.last or line.at >= end):
            return (before[-1] if before else None), line, True
    return (before[-1] if before else None), lines[-1], False


def surely_within(lines: list[Line], start: int, end: int, *, words: Sequence[str] = COMPARED) -> int:
    within = [line for line in lines if start <= line.at < end]
    if not within:
        return 0
    first, last = within[0], within[-1]
    return max(0, sum(last.totals.get(word, 0) - first.totals.get(word, 0) for word in words) - first.open)


def surely_within_held_back(lines: list[Line], start: int, end: int, *, words: Sequence[str] = COMPARED) -> int:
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
    found = [f"process {process} has {one.open} open at its last=1 line at {one.at}" for one in lines if one.last and one.open]
    found += [
        f"process {process} has a totals line at {after.at} after its last=1 line at {one.at}"
        for one, after in zip(lines, lines[1:], strict=False)
        if one.last
    ]
    return found


def faults_of(process: str, lines: list[Line], start: int, end: int, *, of: str = "heartbeat") -> list[str]:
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
                    if len(after_hours) != HEARTBEAT_HELD_BACK_HOURS or min_after is None or not hour < min_after:
                        found.append(f"process {process} counts less held_back at {after.at} than at {one.at}")
                        break
            for word in COMPARED:
                hb_inc = sum(
                    max(0, count - one.held_back.get(key, 0))
                    for key, count in after.held_back.items()
                    if key.partition("@")[0] == word
                )
                if hb_inc > after.totals.get(word, 0) - one.totals.get(word, 0):
                    found.append(
                        f"process {process} held_back increment for {word} at {after.at} exceeds totals increment since {one.at}"
                    )
        if after.at - one.at > SILENT and after.at > start and one.at < end:
            found.append(f"process {process} says nothing from {one.at} to {after.at}")
    return found


def _check_apart_numbers(
    who: str, word: str, start_num: int, end_num: int, told: Mapping[int, str], apart: set[str], faults: list[str],
) -> None:
    for number in range(start_num, end_num + 1):
        if number in told:
            apart.add(told[number])
        else:
            faults.append(f"process {who} has no line of its {word} number {number}")


def _check_diffs(
    label: str, of: str, start: int, end: int, diff_entries: set[tuple[int | None, str]],
    has_totals: bool, reported_within: int, reported_span: int, lo: int, hi: int,
    ends: Counter[str], faults: list[str],
) -> None:
    untimestamped = [text for ts, text in diff_entries if ts is None]
    in_day = [text for ts, text in diff_entries if ts is not None and start <= ts < end]
    if (untimestamped or in_day) and not has_totals:
        faults.append(f"{label} has a line of {DIFF_LINE[of]} and no totals")
    diff_total = len(untimestamped) + max(len(in_day), reported_span)
    if diff_total:
        ends["differs"] += diff_total
    if reported_within > len(in_day):
        faults.append(
            f"{label} totals report {reported_within} differs within the day "
            f"but only {len(in_day)} {DIFF_LINE[of]} lines were timestamped within the day"
        )
    elif reported_span > 0:
        span_diffs = [text for ts, text in diff_entries if ts is not None and lo <= ts <= hi]
        if reported_span > len(span_diffs):
            faults.append(
                f"{label} totals report {reported_span} differs across the day boundary "
                f"but only {len(span_diffs)} {DIFF_LINE[of]} lines were logged in that span"
            )


def _check_fleet_coverage(all_totals: Iterable[list[Line]], start: int, end: int, faults: list[str]) -> None:
    totals_list = list(all_totals)
    process_silent_spans = [
        (one.at, after.at)
        for said in totals_list
        for one, after in zip(said, said[1:], strict=False)
        if after.at - one.at > SILENT and after.at > start and one.at < end
    ]
    in_window_ts = sorted({line.at for said in totals_list for line in said if start <= line.at < end})
    if not in_window_ts:
        if (end - start > SILENT or not totals_list) and not any(lo <= start and end <= hi for lo, hi in process_silent_spans):
            faults.append(f"no totals line reported from {start} to {end}")
    else:
        for a, b in zip([start, *in_window_ts], [*in_window_ts, end], strict=True):
            if b - a > SILENT and not any(lo <= a and b <= hi for lo, hi in process_silent_spans):
                faults.append(f"no totals line reported from {a} to {b}")


def _judge_invocations(
    parsed: Parsed, of: str, start: int, end: int,
    served_in_day: Mapping[str, list[int]], explained_set: set[str],
) -> tuple[int, int, int, Counter[str], list[str], dict[str, int], set[str]]:
    """Judge every systemd invocation life overlapping [start, end)."""
    ends: Counter[str] = Counter()
    faults: list[str] = list(parsed.faults)
    forced: dict[str, int] = {}
    apart: set[str] = set()
    processes = arrived = compared = 0
    active_totals: list[list[Line]] = []

    if "" in parsed.diffs:
        orphan_count = sum(1 for ts, _text in parsed.diffs[""] if ts is None or start <= ts < end)
        if orphan_count:
            ends["differs"] += orphan_count

    lives_by_node: dict[str, list[Life]] = defaultdict(list)
    for life in parsed.lives:
        lives_by_node[life.instance].append(life)

    ordered_by_node: dict[str, list[tuple[Life, int | None, bool, int | None]]] = {}
    for node, node_lives in sorted(lives_by_node.items()):
        startless = sorted((one for one in node_lives if one.started_at is None), key=lambda one: one.invocation)
        with_start = sorted(
            (one for one in node_lives if one.started_at is not None),
            key=lambda one: (one.started_at if one.started_at is not None else -1, one.invocation),
        )
        if len(startless) > 1:
            faults.append(f"node {node} has multiple lives without a systemd start line: {', '.join(one.invocation for one in startless)}")
        for prev_l, curr_l in zip(with_start, with_start[1:], strict=False):
            if prev_l.started_at == curr_l.started_at:
                faults.append(f"node {node} has two systemd start lines at {prev_l.started_at}: {prev_l.invocation} and {curr_l.invocation}")
        ordered = [*startless, *with_start]
        spans: list[tuple[Life, int | None, bool, int | None]] = []
        for idx, life in enumerate(ordered):
            next_start = ordered[idx + 1].started_at if idx + 1 < len(ordered) else None
            comp_last = next((ln for ln in life.totals if ln.last and not ln.open), None)
            spans.append((life, comp_last.at, True, next_start) if comp_last is not None else (life, next_start, False, next_start))
        ordered_by_node[node] = spans

    served_by_life: dict[str, list[int]] = defaultdict(list)
    for node, times in sorted(served_in_day.items()):
        spans = ordered_by_node.get(node, [])
        no_life_buckets: dict[int, int] = {}
        for t in times:
            owner: Life | None = None
            for life, ended_at, clean_end, _next_start in spans:
                if life.started_at is not None and t < life.started_at:
                    continue
                if (clean_end and ended_at is not None and t <= ended_at) or (not clean_end and (ended_at is None or t < ended_at)):
                    owner = life
                    break
            if owner is None:
                no_life_buckets.setdefault((t - start) // SILENT, t)
            else:
                served_by_life[owner.invocation].append(t)
        for bucket in sorted(no_life_buckets):
            faults.append(f"instance {node} served at {no_life_buckets[bucket]} with no process start line")

    for node, spans in sorted(ordered_by_node.items()):
        for life, ended_at, clean_end, next_start in spans:
            if life.started_at is not None and life.started_at >= end:
                continue

            key = f"{node}/{life.invocation}"
            said, pass_lines, life_served = life.totals, life.pass_totals, served_by_life.get(life.invocation, [])
            if life.started_at is not None:
                early_at = next((ln.at for ln in said if ln.at < life.started_at), None)
                if early_at is not None:
                    faults.append(f"process {key} has totals at {early_at} before its systemd start at {life.started_at}")
            if next_start is not None:
                after_next = next((ln.at for ln in said if ln.at >= next_start), next((pl.at for pl in pass_lines if pl.at >= next_start), None))
                if after_next is not None:
                    faults.append(f"process {key} has a line at {after_next} at or after the next systemd start at {next_start}")

            overlaps = (ended_at is None) or (ended_at >= start if clean_end else ended_at > start)
            if not overlaps:
                if said:
                    faults += last_line_faults(key, said)
                bad_diffs = [t for ts, t in life.diffs if ts is None or start <= ts < end]
                if bad_diffs:
                    ends["differs"] += len(bad_diffs)
                    faults.append(f"process {key} logged {len(bad_diffs)} {DIFF_LINE[of]} line(s) after ending before {start}")
                continue

            faults += life.faults
            began_in_day = life.started_at is not None and life.started_at >= start
            max_pass_at = pass_lines[-1].at if pass_lines else None
            win_start = start if life.started_at is None else max(life.started_at, start)

            if not said:
                forced[key] = life_served[-1] if life_served else (max_pass_at if max_pass_at is not None else (life.started_at if life.started_at is not None else start))
                eff_start = life.started_at if (life.started_at is not None and life.started_at >= start - SILENT) else win_start
                if life.started_at is None or life.started_at < start - SILENT:
                    faults.append(f"process {key} started before {start} with no report before {start}")
                obs_end = max((x for x in (max_pass_at, life_served[-1] if life_served else None) if x is not None), default=None)
                if obs_end is not None and min(obs_end, end) - eff_start > SILENT:
                    faults.append(f"process {key} has no report within {SILENT} ms of {eff_start}")
                missing_uncovered: dict[int, int] = {}
                for t in life_served:
                    if t > eff_start + SILENT or key not in explained_set:
                        missing_uncovered.setdefault((t - start) // SILENT, t)
                for bucket in sorted(missing_uncovered):
                    faults.append(f"instance {node} process {life.invocation} served at {missing_uncovered[bucket]} with no totals line")
                _check_diffs(f"process {key}", of, start, end, life.diffs, False, 0, 0, start, end, ends, faults)
                for word, told in sorted(life.apart.items()):
                    faults.append(f"process {key} has a line of {word} and no totals")
                    highest = max(told)
                    ends[word] += highest
                    _check_apart_numbers(key, word, 1, highest, told, apart, faults)
                continue

            active_totals.append(said)
            faults += last_line_faults(key, said)
            faults += faults_of(key, said, start, end, of=of)
            before_line, close, whole = of_the_day(said, start, end)
            if began_in_day:
                before_line = None
            had = before_line.totals if before_line is not None else {}

            if close.open:
                faults.append(f"process {key} has {close.open} at {close.at} that arrived and did not end")
            if not whole and (close.at < end or ended_at is not None):
                forced[key] = close.at

            if not began_in_day:
                if before_line is None:
                    if life.started_at is None or life.started_at < start - SILENT:
                        faults.append(f"process {key} started before {start} with no report before {start}")
                    elif said[0].at - life.started_at > SILENT:
                        faults.append(f"process {key} has no report within {SILENT} ms of {life.started_at}")
            elif life.started_at is not None and said[0].at - life.started_at > SILENT:
                faults.append(f"process {key} has no report within {SILENT} ms of {life.started_at}")
            obs_end = min(max_pass_at, end) if max_pass_at is not None else None
            if obs_end is not None and said[-1].at < obs_end and obs_end - said[-1].at > SILENT:
                msg_end = f"has no report within {SILENT} ms of {obs_end}" if (whole and close.last) else f"went silent from {said[-1].at} to {obs_end}"
                faults.append(f"process {key} {msg_end}")

            within = [line for line in said if start <= line.at < end]
            if within:
                compared += sum(within[-1].totals.get(w, 0) for w in COMPARED) if began_in_day else surely_within(said, start, end)

            came = {word: n - had.get(word, 0) for word, n in close.totals.items() if n > had.get(word, 0)}
            arrived += came.pop("arrived", 0)
            came_differs = came.pop("differs", 0)
            processes += bool(came) or bool(came_differs)
            ends.update(came)

            for word, n in came.items():
                if word.split(".")[0] in APART[of]:
                    _check_apart_numbers(key, word, had.get(word, 0) + 1, had.get(word, 0) + n, life.apart.get(word, {}), apart, faults)
            for word, told in sorted(life.apart.items()):
                last_count = said[-1].totals.get(word, 0)
                past = [number for number in told if number > last_count]
                if past:
                    highest = max(past)
                    ends[word] += highest - last_count
                    _check_apart_numbers(key, word, last_count + 1, highest, told, apart, faults)

            had_arrived = had.get("arrived", 0)
            for line in said:
                if line.at < start:
                    continue
                seen_samples = len(life_served) if line.last else bisect.bisect_right(life_served, line.at - SAMPLE_SKEW_MS)
                arrived_since = line.totals.get("arrived", 0) - had_arrived
                if seen_samples > arrived_since:
                    faults.append(f"process {key} served at least {seen_samples} sampled requests by {line.at} but only {arrived_since} arrived")
                    break

            p_times = [line.at for line in said]
            uncovered: dict[int, int] = {}
            for t in life_served:
                idx = bisect.bisect_left(p_times, t)
                if idx < len(said) and said[idx].at <= t + SILENT:
                    continue
                if key in forced and key in explained_set and close.at < t <= close.at + SILENT:
                    continue
                uncovered.setdefault((t - start) // SILENT, t)
            for bucket in sorted(uncovered):
                faults.append(f"instance {node} process {life.invocation} served at {uncovered[bucket]} with no totals line")

            comp_last_line = next((line for line in said if line.last), None)
            pass_last_line = next((pl for pl in pass_lines if pl.last), None)
            if comp_last_line is not None and pass_last_line is not None:
                comp_arrived = comp_last_line.totals.get("arrived", 0)
                if of == "edge_heartbeat" and comp_arrived != pass_last_line.passes:
                    faults.append(f"process {key} arrived {comp_arrived} at last=1 does not match pass totals {pass_last_line.passes}")
                elif of == "settle":
                    forwarded = comp_arrived - comp_last_line.totals.get("answered", 0)
                    if forwarded > pass_last_line.passes:
                        faults.append(f"process {key} forwarded {forwarded} settles at last=1, more than pass totals {pass_last_line.passes}")
            elif comp_last_line is not None and pass_lines and of == "edge_heartbeat":
                comp_arrived = comp_last_line.totals.get("arrived", 0)
                if pass_lines[-1].passes > comp_arrived:
                    faults.append(f"process {key} arrived {comp_arrived} at last=1 is less than pass totals {pass_lines[-1].passes}")

            reported_within = 0
            if within:
                within_base = 0 if began_in_day else within[0].totals.get("differs", 0)
                reported_within = max(0, within[-1].totals.get("differs", 0) - within_base)
            lo = before_line.at if before_line is not None else (life.started_at if life.started_at is not None else start)
            _check_diffs(f"process {key}", of, start, end, life.diffs, True, reported_within, came_differs, lo, close.at, ends, faults)

    _check_fleet_coverage(active_totals, start, end, faults)
    return processes, arrived, compared, ends, faults, forced, apart


def day(
    lines: Iterable[str], of: str, start: int, end: int, served: Mapping[str, Sequence[int]],
    explained: Sequence[str] = (), earlier: Sequence[int] = (), *, size: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """What the day (or size, when `size=True`) from `start` to `end`, in
    milliseconds, came to, and the authorizations of the requests counted apart."""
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
        denom = 2 * len(earlier)
        least = max(LEAST, (sum(earlier) + denom - 1) // denom) if earlier else LEAST

    parsed = read(lines, of)
    explained_set = set(explained)
    served_in_day = {inst: sorted(t for t in times if start <= t < end) for inst, times in served.items()}
    served_in_day = {inst: times for inst, times in served_in_day.items() if times}
    size_served = size_held_back_compared = 0
    held_back_ends: Counter[str] = Counter()

    if parsed.use_invocations:
        processes, arrived, compared, ends, faults, forced, apart = _judge_invocations(
            parsed, of, start, end, served_in_day, explained_set,
        )
        if not served_in_day:
            faults.append("served file has no requests within the window")
    else:
        ends = Counter()
        totals, instances, numbered, diffs = parsed.totals, parsed.instances, parsed.apart, parsed.diffs
        faults, apart, forced = list(parsed.faults), set(), {}
        processes = arrived = compared = 0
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
                if whole or not (inst in served_in_day or close.open):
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
                if word.split(".")[0] in APART[of]:
                    _check_apart_numbers(process, word, had.get(word, 0) + 1, had.get(word, 0) + n, numbered.get((process, word), {}), apart, faults)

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
                _check_apart_numbers(process, word, last_count + 1, highest, told, apart, faults)

        for inst in sorted(set(diffs) | set(totals_differs_by_instance) | set(within_differs_by_instance)):
            diff_entries = diffs.get(inst, set())
            if not inst:
                ends["differs"] += sum(1 for ts, _text in diff_entries if ts is None or start <= ts < end)
                continue
            _check_diffs(
                f"instance {inst}", of, start, end, diff_entries, inst in lines_by_instance,
                within_differs_by_instance.get(inst, 0), totals_differs_by_instance.get(inst, 0),
                span_lo.get(inst, start), span_hi.get(inst, end), ends, faults,
            )

        for inst, times in sorted(served_in_day.items()):
            inst_procs = [([line.at for line in proc_lines], proc_lines) for proc_lines in active_procs_by_instance.get(inst, ())]
            known_stops = forced_by_instance.get(inst, ())
            explained_stops = [at for process, at in known_stops if process in explained_set]
            uncovered: dict[int, int] = {}
            missing_process_times: list[int] = []
            for t in times:
                covered = False
                for p_times, proc_lines in inst_procs:
                    idx = bisect.bisect_left(p_times, t)
                    while idx < len(proc_lines) and proc_lines[idx].at == t and proc_lines[idx].totals.get("arrived", 0) == 0:
                        idx += 1
                    if idx < len(proc_lines) and proc_lines[idx].at <= t + SILENT and (proc_lines[idx].totals.get("arrived", 0) > 0 or p_times[0] < t):
                        covered = True
                        break
                if covered or any(at < t <= at + SILENT for at in explained_stops):
                    continue
                if not any(at < t <= at + SILENT for _process, at in known_stops):
                    missing_process_times.append(t)
                    if inst in explained_set:
                        continue
                uncovered.setdefault((t - start) // SILENT, t)
            if missing_process_times:
                forced[inst] = missing_process_times[-1]
            for bucket in sorted(uncovered):
                faults.append(f"instance {inst} served at {uncovered[bucket]} with no totals line")

        _check_fleet_coverage(totals.values(), start, end, faults)

    for word in sorted(ends):
        if word == "arrived" or not _is_known_word(of, word):
            faults.append(f"unknown end word {word!r} for {of}")
    if len(forced) > FORCED:
        faults.append(f"{len(forced)} processes were ended by force, more than {FORCED}")
    unexplained = {who: at for who, at in forced.items() if who not in explained_set}
    wrong = {
        word: n
        for word, n in sorted(ends.items())
        if word in WRONG_WORDS[of] or word.split(".")[0] in WRONG_PREFIXES[of] or word == "arrived" or not _is_known_word(of, word)
    }
    whole = not faults and not unexplained
    sorted_apart = sorted(apart)
    apart_sha256 = hashlib.sha256("".join(f"{one}\n" for one in sorted_apart).encode("utf-8")).hexdigest()
    result: dict[str, Any] = {
        "of": of, "start": _iso_ms(start), "end": _iso_ms(end),
        "processes": processes, "arrived": arrived, "compared": compared,
        "ends": dict(sorted(ends.items())),
        "faults": len(faults), "first_of_them": faults[:20],
        "ended_by_force": dict(sorted(forced.items())), "unexplained": sorted(unexplained),
        "wrong": wrong, "apart": len(sorted_apart), "apart_sha256": apart_sha256, "whole": whole,
    }
    if size:
        result.update({
            "size": True, "served": size_served, "served_least": SIZE_SERVED_LEAST,
            "held_back_compared": size_held_back_compared, "held_back_least": SIZE_HELD_BACK_LEAST,
            "held_back_ends": dict(sorted(held_back_ends.items())),
            "counts": whole and not wrong and size_served >= SIZE_SERVED_LEAST and size_held_back_compared >= SIZE_HELD_BACK_LEAST,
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
        found, apart = day(lines, args.of, args.start, end, served, args.explained, args.earlier, size=args.size)
    if args.apart:
        args.apart.write_text("".join(f"{one}\n" for one in apart), encoding="utf-8")
    print(json.dumps(found, indent=2))
    return 0 if found["counts"] else 1


if __name__ == "__main__":
    sys.exit(main())
