#!/usr/bin/env python3
"""Say whether a comparison left nothing out of a day, and what it found
(docs/design/fast-admission-terminals.md, section 8.1, "A day that counts").

Each process that compares counts every request in the comparison's scope as it
arrives, and by one word as it ends, and writes its totals since it started, whole,
once a minute, and with last=1 once its last request has ended:

    <instance> ... metric=<what> process=<hex> last=<0|1> at_ms=<epoch> totals={"arrived":<n>,"<word>":<n>,...}

The edge's totals line may carry a second member after totals={...}, written
" held_back={...}". For --of edge_heartbeat held_back must be an empty JSON
object {}; for --of settle it must be a valid JSON object of known settle words
with whole-number counts; for --of heartbeat held_back is refused. Every word in
totals (and held_back) must belong to the chosen comparison's vocabulary.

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
  absent for heartbeat). A line that fails is a fault and counts for nothing.
- The --served file must contain at least one entry within the day [start, end);
  an empty served file or one with only out-of-window timestamps fails closed.
- For every served request at time t on an instance within the day, some process
  on that instance must have a valid totals line (including one with last=1) at
  or after t and no later than ten minutes after t. Missing coverage is reported
  once per instance and ten minutes. An instance that served within the day with
  no process at all is reported as such and counts among the five ended by force;
  it may be explained by its instance word. An instance with totals lines that is
  absent from --served is not a fault (the served log is sampled), and its counts
  count.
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
  --apart). Differences count from both totals and individual differs lines: per
  instance, the day's differs are the larger of the sum of its processes' full
  day differs deltas (from zero for processes first seen within the day, across
  both day boundaries) and its differs lines timestamped within the day (plus
  any untimestamped differs lines). Per instance, the sum over its processes of
  within-day differs increases (from zero for a process first seen within the
  day, or from its first in-day line otherwise) must not exceed that instance's
  differs lines timestamped within the day; more is a fault (a differs line was
  lost). Explaining a stop never clears any of these.
- Wrong ends are differs, answered, any asked or asked.<reason>, any failed or
  failed.<reason>, for --of settle and --of edge_heartbeat passed.no_rules,
  and for --of edge_heartbeat any gap or gap.<reason>.
- The day must compare at least the larger of 1,000 and half the mean of any
  --earlier days (reported as "least" in the output).

It prints what it found as JSON, writes the authorizations of those counted apart to
the --apart file one per line, and exits 1 unless the day counts.
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import fileinput
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

LEAST = 1000
EARLIER_MAX = 7
FORCED = 5
DAY_MS = 24 * 3_600_000
# Every ten minutes of the day, each process that serves reports (section 8.1).
SILENT = 600_000
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
COMPARED = ("same", "differs")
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
HEARTBEAT_RULES_WORDS = frozenset({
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
METRIC_TAG = {of: re.compile(rf"\bmetric={re.escape(name)}\b") for of, name in METRIC.items()}
APART_TAG = {
    of: re.compile(rf"\b{re.escape(name)}\b")
    for of, name in APART_LINE.items()
    if name is not None
}
DIFF_TAG = {of: re.compile(rf"\b{re.escape(name)}\b") for of, name in DIFF_LINE.items()}


class Line(NamedTuple):
    """A process's totals as it wrote them."""

    at: int
    last: bool
    totals: dict[str, int]
    instance: str = ""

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
        return word in HEARTBEAT_RULES_WORDS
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


def _parse_json_counts(raw: str, of: str) -> tuple[dict[str, int] | None, str | None]:
    """Parse one totals or held_back JSON object, refusing duplicate keys,
    non-whole-number counts, and words outside the comparison's vocabulary."""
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
    cleaned: dict[str, int] = {}
    for key, value in loaded.items():
        if type(key) is not str or not key or type(value) is not int or value < 0:
            return None, f"count for {key!r} is not a whole number of zero or more"
        if not _is_known_word(of, key):
            return None, f"unknown word {key!r} for {of}"
        cleaned[key] = value
    return cleaned, None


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
    if not served:
        raise ValueError("served file has no entries")
    return dict(served)


def read(lines: Iterable[str], of: str) -> Parsed:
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
            said_raw[process].add((instance, int(at_str), last == "1", raw_totals, raw_held_back))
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
                if word == "arrived" or not _is_known_word(of, word):
                    faults.add(f"process {process} has unknown apart word {word!r} in {want_apart}")
                num = int(num_str)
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
                    if word == "arrived" or not _is_known_word(of, word):
                        faults.add(f"process {process} has unknown apart word {word!r} in {want_apart}")
                    num = int(num_str)
                    if num > 0:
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
        for instance, at, last, raw_totals, raw_held_back in sorted(found):
            bad = False
            cleaned, err = _parse_json_counts(raw_totals, of)
            if err is not None or cleaned is None:
                faults.add(f"process {process} has invalid totals at {at}: {err}")
                bad = True
            if raw_held_back is not None:
                if of == "heartbeat":
                    faults.add(f"process {process} has unexpected held_back at {at}")
                    bad = True
                else:
                    held_cleaned, held_err = _parse_json_counts(raw_held_back, of)
                    if held_err is not None or held_cleaned is None:
                        faults.add(f"process {process} has invalid held_back at {at}: {held_err}")
                        bad = True
                    elif of == "edge_heartbeat" and held_cleaned:
                        faults.add(f"process {process} has non-empty held_back at {at}: expected empty object")
                        bad = True
            if bad or cleaned is None:
                continue
            arrived_count = cleaned.get("arrived", 0)
            ended_count = sum(v for k, v in cleaned.items() if k != "arrived")
            if ended_count > arrived_count:
                faults.add(
                    f"process {process} has impossible totals at {at}: "
                    f"{ended_count} ended is more than {arrived_count} arrived"
                )
                continue
            proc_instances[process].add(instance)
            parsed_lines.append(Line(at, last, cleaned, instance))
        if parsed_lines:
            deduped: list[Line] = []
            seen_parsed: set[tuple[int, bool, tuple[tuple[str, int], ...], str]] = set()
            for one in parsed_lines:
                sig = (one.at, one.last, tuple(sorted(one.totals.items())), one.instance)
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


def of_the_day(lines: list[Line], start: int, end: int) -> tuple[dict[str, int], Line, bool]:
    """What a process had strictly before its day, the line that its day ends
    with, and whether that one has everything."""
    before = [line.totals for line in lines if line.at < start]
    for line in lines:
        if not line.open and (line.last or line.at >= end):
            return (before[-1] if before else {}), line, True
    return (before[-1] if before else {}), lines[-1], False


def surely_within(lines: list[Line], start: int, end: int) -> int:
    """How many comparisons of the day's own requests ended between the first and the
    last of its lines within the day: those in flight by the first are left out,
    since they may have arrived before."""
    within = [line for line in lines if start <= line.at < end]
    if not within:
        return 0
    first, last = within[0], within[-1]
    return max(0, sum(last.totals.get(word, 0) - first.totals.get(word, 0) for word in COMPARED) - first.open)


def last_line_faults(process: str, lines: list[Line]) -> list[str]:
    """Any totals line after a process's last=1 line, wherever its lines fall."""
    return [
        f"process {process} has a totals line at {after.at} after its last=1 line at {one.at}"
        for one, after in zip(lines, lines[1:], strict=False)
        if one.last
    ]


def faults_of(process: str, lines: list[Line], start: int, end: int) -> list[str]:
    """What its lines leave unsaid between the day's start and its end."""
    found = []
    for one, after in zip(lines, lines[1:], strict=False):
        if any(after.totals.get(word, 0) < n for word, n in one.totals.items()):
            found.append(f"process {process} counts less at {after.at} than at {one.at}")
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
) -> tuple[dict[str, Any], list[str]]:
    """What the day from `start` to `end`, in milliseconds, came to, and the
    authorizations of the requests counted apart."""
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
    parsed = read(lines, of)
    totals, instances, numbered, diffs = parsed.totals, parsed.instances, parsed.apart, parsed.diffs
    faults: list[str] = list(parsed.faults)
    apart: set[str] = set()
    forced: dict[str, int] = {}
    explained_set = set(explained)
    processes = arrived = compared = 0

    served_in_day: dict[str, list[int]] = {}
    for inst, times in served.items():
        in_day = sorted(t for t in times if start <= t < end)
        if in_day:
            served_in_day[inst] = in_day
    if not served:
        faults.append("served file has no entries")
    elif not served_in_day:
        faults.append("served file has no entries within the day")

    lines_by_instance: dict[str, list[Line]] = defaultdict(list)
    for said in totals.values():
        for line in said:
            lines_by_instance[line.instance].append(line)

    totals_day_differs_by_instance: Counter[str] = Counter()
    totals_within_differs_by_instance: Counter[str] = Counter()
    forced_by_instance: dict[str, list[tuple[str, int]]] = defaultdict(list)

    for process, said in sorted(totals.items()):
        inst = instances[process]
        faults += last_line_faults(process, said)
        has_before_start = any(line.at < start for line in said)
        within = [line for line in said if start <= line.at < end]
        if within:
            within_base = within[0].totals.get("differs", 0) if has_before_start else 0
            diff_increase = within[-1].totals.get("differs", 0) - within_base
            if diff_increase > 0:
                totals_within_differs_by_instance[inst] += diff_increase

        had, close, whole = of_the_day(said, start, end)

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
            faults += faults_of(process, said, start, end)
            continue

        if close.open:
            faults.append(f"process {process} has {close.open} at {close.at} that arrived and did not end")
        if not whole and close.at < end:
            forced[process] = close.at
            forced_by_instance[inst].append((process, close.at))
        faults += faults_of(process, said, start, end)
        compared += surely_within(said, start, end)
        came = {word: n - had.get(word, 0) for word, n in close.totals.items() if n > had.get(word, 0)}
        arrived += came.pop("arrived", 0)
        processes += bool(came)
        proc_differs = came.pop("differs", 0)
        if proc_differs:
            totals_day_differs_by_instance[inst] += proc_differs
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

    in_day_diff_counts: Counter[str] = Counter()
    line_diff_counts: Counter[str] = Counter()
    for inst, diff_entries in sorted(diffs.items()):
        untimestamped = [text for ts, text in diff_entries if ts is None]
        in_day_diffs = [text for ts, text in diff_entries if ts is not None and start <= ts < end]
        if not inst:
            if untimestamped or in_day_diffs:
                ends["differs"] += len(untimestamped) + len(in_day_diffs)
            continue
        in_day_diff_counts[inst] = len(in_day_diffs)
        if not untimestamped and not in_day_diffs:
            continue
        if inst not in lines_by_instance:
            faults.append(f"instance {inst} has a line of {DIFF_LINE[of]} and no totals")
        line_diff_counts[inst] = len(untimestamped) + len(in_day_diffs)

    for inst in sorted(set(totals_day_differs_by_instance) | set(line_diff_counts)):
        inst_differs = max(totals_day_differs_by_instance.get(inst, 0), line_diff_counts.get(inst, 0))
        if inst_differs:
            ends["differs"] += inst_differs

    for inst, reported in sorted(totals_within_differs_by_instance.items()):
        seen_diffs = in_day_diff_counts.get(inst, 0)
        if reported > seen_diffs:
            faults.append(
                f"instance {inst} totals report {reported} differs within the day "
                f"but only {seen_diffs} {DIFF_LINE[of]} lines were timestamped within the day"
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
    return {
        "of": of,
        "processes": processes,
        "arrived": arrived,
        "compared": compared,
        "least": least,
        "ends": dict(sorted(ends.items())),
        "faults": len(faults),
        "first_of_them": faults[:20],
        "ended_by_force": dict(sorted(forced.items())),
        "unexplained": sorted(unexplained),
        "wrong": wrong,
        "apart": len(apart),
        "whole": whole,
        "counts": whole and not wrong and compared >= least,
    }, sorted(apart)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--of", choices=sorted(METRIC), required=True)
    parser.add_argument("--start", type=milliseconds, required=True)
    parser.add_argument("--served", type=Path, required=True, metavar="FILE")
    parser.add_argument("--apart", type=Path)
    parser.add_argument("--explained", action="append", default=[], metavar="PROCESS")
    parser.add_argument("--earlier", action="append", type=non_negative_int, default=[], metavar="N")
    parser.add_argument("logs", nargs="*")
    args = parser.parse_args(argv)
    if len(args.earlier) > EARLIER_MAX:
        parser.error(f"--earlier takes at most {EARLIER_MAX} days")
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
            args.start + DAY_MS,
            served,
            args.explained,
            args.earlier,
        )
    if args.apart:
        args.apart.write_text("".join(f"{one}\n" for one in apart), encoding="utf-8")
    print(json.dumps(found, indent=2))
    return 0 if found["counts"] else 1


if __name__ == "__main__":
    sys.exit(main())
