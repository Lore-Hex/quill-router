#!/usr/bin/env python3
"""Evaluate the settle route weight gates from load balancer and journal reads
(docs/runbooks/fastpath-deploy.md, "Raising the settle route weight", step 5).

    settle_weight_gate.py --weight W --start S --end E --scope hour|pool \\
        --nodes NODE,NODE --edge-lb FILE... --other-lb FILE... \\
        --journal FILE... [--reference-lb FILE...]

Each FILE is one `gcloud logging read --format=json` output. A file holding
100,000 entries fails the read because Cloud Logging truncated it at the limit.
At weight 100, `--reference-lb` holds the direct backend's pool from every hour
held at 50 and stands in for `--other-lb` on the comparative gates while
`--other-lb` still checks live traffic and hard faults.

Exit codes:
  0  Every gate read is met.
  1  At least one gate is missed, and none is stopped.
  2  The read failed; no gate is judged.
  3  At least one gate is not met, and none is missed or stopped.
  4  At least one gate stopped the step.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any

VALID_WEIGHTS = (0, 1, 5, 50, 100)
VALID_SCOPES = ("hour", "pool")
MAX_LOG_ENTRIES = 100_000
TWO_MINUTES_MS = 120_000
BACKEND_SENT = "response_sent_by_backend"
CLIENT_DISCONNECT = "client_disconnected_before_any_response"
SAMPLED_SEVERITIES = frozenset({"DEFAULT", "DEBUG", "INFO", "NOTICE"})
ADDED_BUCKETS = (
    "le_5ms",
    "le_10ms",
    "le_25ms",
    "le_50ms",
    "le_100ms",
    "le_250ms",
    "le_1s",
    "gt_1s",
)
ADDED_BUCKET_SET = frozenset(ADDED_BUCKETS)
PASS_TOTAL_KEYS = frozenset({"passes", "aborted", "added", "status"})
OVER_25MS_BUCKETS = ("le_50ms", "le_100ms", "le_250ms", "le_1s", "gt_1s")
OVER_100MS_BUCKETS = ("le_250ms", "le_1s", "gt_1s")
OVER_250MS_BUCKETS = ("le_1s", "gt_1s")

TYPICAL_MIN_SAMPLES = 20
TYPICAL_MAX_SHIFT_MS = Decimal(50)
ANSWERS_Z = 3.5
ANSWERS_MAX_TOLERANCE = 0.10
TRAFFIC_BANDS: dict[int, tuple[Fraction, Fraction]] = {
    1: (Fraction(5, 1000), Fraction(2, 100)),
    5: (Fraction(25, 1000), Fraction(10, 100)),
    50: (Fraction(40, 100), Fraction(60, 100)),
}
TRAFFIC_100_MAX_OTHER_SHARE = Fraction(1, 100)
COUNT_MINIMUMS: dict[int, int] = {
    1: 100,
    5: 500,
    50: 1000,
    100: 1000,
}

EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
UTC_ISO_RE = re.compile(
    r"^(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})T(?P<time>[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.(?P<frac>[0-9]{1,3}))?(?:Z|\+00:00)$"
)
LATENCY_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?s$")
STATUS_CODE_RE = re.compile(r"^[0-9]{3}$")
PASS_TOTAL_RE = re.compile(
    r"(?:^|\s)fastpath edge settle pass total: "
    r"process=(?P<process>\S+) "
    r"started_ms=(?P<started_ms>0|[1-9][0-9]*) "
    r"last=(?P<last>[01]) "
    r"at_ms=(?P<at_ms>0|[1-9][0-9]*) "
    r"totals=(?P<totals>\{.*\})\s*$"
)
SETTLES_TOTAL_RE = re.compile(
    r"(?:^|\s)fastpath edge settles total: "
    r"metric=edge_settles "
    r"process=(?P<process>\S+) "
    r"(?:started_ms=(?P<started_ms>0|[1-9][0-9]*) )?"
    r"last=(?P<last>[01]) "
    r"at_ms=(?P<at_ms>0|[1-9][0-9]*) "
    r"totals=(?P<totals>\{[^{}]*\})"
    r"(?: held_back=(?P<held_back>\{[^{}]*\}))?\s*$"
)


class Refused(Exception):
    """The read is incomplete or malformed, so no gate can be judged."""


@dataclass(frozen=True)
class LBSummary:
    rows: int
    failed: list[dict[str, Any]]
    throttled: int
    rejected: int
    cut: int
    slow: int
    untimed: int
    unanswered: list[dict[str, Any]]
    odd: int
    all_estimate: int
    quick_by_status: dict[str, int]
    quick_over_500ms: int
    quick_successes: int
    quick_200_ms: list[Decimal]
    quick_200: int
    quick_202: int
    other_200: int
    other_202: int
    backend_503: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "failed": self.failed,
            "throttled": self.throttled,
            "rejected": self.rejected,
            "cut": self.cut,
            "slow": self.slow,
            "untimed": self.untimed,
            "unanswered": self.unanswered,
            "odd": self.odd,
            "all": self.all_estimate,
            "quick_by_status": self.quick_by_status,
            "quick_over_500ms": self.quick_over_500ms,
        }


@dataclass(frozen=True)
class PassLine:
    node: str
    process: str
    started_ms: int
    last: bool
    at_ms: int
    passes: int
    aborted: int
    added: dict[str, int]
    status: dict[str, int]


@dataclass(frozen=True)
class SettleLine:
    node: str
    process: str
    started_ms: int | None
    last: bool
    at_ms: int
    totals: dict[str, int]


@dataclass(frozen=True)
class SpanTotals:
    processes: int
    arrived: int
    passes: int
    aborted: int
    added: dict[str, int]
    status: dict[str, int]
    over_25ms: int
    over_100ms: int
    over_250ms: int
    over_1s: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "processes": self.processes,
            "arrived": self.arrived,
            "passes": self.passes,
            "aborted": self.aborted,
            "added": self.added,
            "status": self.status,
            "over_25ms": self.over_25ms,
            "over_100ms": self.over_100ms,
            "over_250ms": self.over_250ms,
            "over_1s": self.over_1s,
        }


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise Refused(f"JSON object repeats key {key!r}")
        out[key] = value
    return out


def _loads_strict(raw: str, what: str) -> Any:
    try:
        return json.loads(raw, object_pairs_hook=_no_duplicate_keys)
    except ValueError as exc:
        raise Refused(f"{what} is not valid JSON: {exc}") from exc


def _non_neg_int(value: Any, what: str) -> int:
    if type(value) is not int or value < 0:
        raise Refused(f"{what} must be a non-negative integer, got {value!r}")
    return value


def parse_utc_ms(text: str) -> int:
    """Parse a UTC ISO timestamp into whole milliseconds since the epoch."""
    match = UTC_ISO_RE.fullmatch(text)
    if not match:
        raise Refused(f"not a UTC ISO time: {text!r}")
    try:
        base = dt.datetime.fromisoformat(f"{match.group('date')}T{match.group('time')}+00:00")
    except ValueError as exc:
        raise Refused(f"not a valid UTC ISO time: {text!r}") from exc
    delta = base - EPOCH
    frac = match.group("frac") or ""
    ms = int(frac.ljust(3, "0"))
    return (delta.days * 86_400 + delta.seconds) * 1000 + ms


def parse_nodes(text: str) -> list[str]:
    """Parse the comma-separated list of required edge nodes."""
    if not text:
        raise Refused("--nodes must list at least one node")
    parts = text.split(",")
    nodes: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not part or part != part.strip() or any(ch.isspace() for ch in part):
            raise Refused(f"invalid node name in --nodes: {part!r}")
        if part in seen:
            raise Refused(f"duplicate node in --nodes: {part!r}")
        seen.add(part)
        nodes.append(part)
    return nodes


def read_log_files(paths: Sequence[str | Path]) -> list[dict[str, Any]]:
    """Read gcloud logging JSON files and refuse any file at the read limit."""
    if not paths:
        raise Refused("at least one log file is required")
    all_entries: list[dict[str, Any]] = []
    for raw_path in paths:
        path = Path(raw_path)
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise Refused(f"cannot read {path}: {exc}") from exc
        data = _loads_strict(content, str(path))
        if not isinstance(data, list):
            raise Refused(f"{path} must contain a JSON array")
        if len(data) >= MAX_LOG_ENTRIES:
            raise Refused(f"{path} has {len(data)} entries, reaching the {MAX_LOG_ENTRIES} read limit")
        for idx, entry in enumerate(data):
            if not isinstance(entry, dict):
                raise Refused(f"{path} entry {idx} is not a JSON object")
            all_entries.append(entry)
    return all_entries


def summarize_lb(entries: Sequence[dict[str, Any]]) -> LBSummary:
    """Port the step 5 load balancer classification and counts."""
    failed_counts: Counter[tuple[int, str | None]] = Counter()
    unanswered_counts: Counter[str | None] = Counter()
    quick_by_status: Counter[int] = Counter()
    quick_200_ms: list[Decimal] = []
    throttled = 0
    rejected = 0
    cut = 0
    slow = 0
    untimed = 0
    odd = 0
    all_estimate = 0
    quick_over_500ms = 0
    quick_successes = 0
    quick_200 = 0
    quick_202 = 0
    other_200 = 0
    other_202 = 0
    backend_503 = 0

    for idx, entry in enumerate(entries):
        req = entry.get("httpRequest")
        if req is None:
            req = {}
        elif not isinstance(req, dict):
            raise Refused(f"load balancer entry {idx} httpRequest is not an object")

        payload = entry.get("jsonPayload")
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            raise Refused(f"load balancer entry {idx} jsonPayload is not an object")

        status = req.get("status")
        if status is not None and (type(status) is not int or status < 0):
            raise Refused(f"load balancer entry {idx} has invalid status {status!r}")

        latency_raw = req.get("latency")
        if latency_raw is None:
            latency_s: Decimal | None = None
        else:
            if not isinstance(latency_raw, str) or not LATENCY_RE.fullmatch(latency_raw):
                raise Refused(f"load balancer entry {idx} has invalid latency {latency_raw!r}")
            try:
                latency_s = Decimal(latency_raw[:-1])
            except InvalidOperation as exc:
                raise Refused(f"load balancer entry {idx} has invalid latency {latency_raw!r}") from exc

        details = payload.get("statusDetails")
        if details is not None and not isinstance(details, str):
            raise Refused(f"load balancer entry {idx} has invalid statusDetails {details!r}")

        severity = entry.get("severity")
        if severity is None:
            severity = "DEFAULT"
        elif not isinstance(severity, str):
            raise Refused(f"load balancer entry {idx} has invalid severity {severity!r}")

        preview = payload.get("previewSecurityPolicy") is not None

        # Cloud Logging treats a missing status as 0 when evaluating status < 400.
        tenth = (
            severity in SAMPLED_SEVERITIES
            and (status if status is not None else 0) < 400
            and latency_s is not None
            and latency_s < Decimal(1)
            and details == BACKEND_SENT
            and not preview
        )
        all_estimate += 10 if tenth else 1

        if status is None:
            unanswered_counts[details] += 1
        elif status >= 500:
            failed_counts[(status, details)] += 1
            if status == 503 and details == BACKEND_SENT:
                backend_503 += 1
        elif status == 429:
            throttled += 1
        elif status >= 400:
            rejected += 1
        else:
            if details != BACKEND_SENT:
                cut += 1
            if status not in (200, 202):
                odd += 1

        if latency_s is None:
            untimed += 1
        elif latency_s >= Decimal(1):
            slow += 1

        if tenth and status is not None:
            quick_successes += 1
            quick_by_status[status] += 1
            if latency_s is not None and latency_s >= Decimal("0.5"):
                quick_over_500ms += 1
            if status == 200 and latency_s is not None:
                quick_200 += 1
                quick_200_ms.append(latency_s * Decimal(1000))
            elif status == 202:
                quick_202 += 1
        elif not tenth:
            if status == 200:
                other_200 += 1
            elif status == 202:
                other_202 += 1

    failed = [
        {"status": s, "details": d, "n": n}
        for (s, d), n in sorted(failed_counts.items(), key=lambda item: (item[0][0], item[0][1] is not None, item[0][1] or ""))
    ]
    unanswered = [
        {"details": d, "n": n}
        for d, n in sorted(unanswered_counts.items(), key=lambda item: (item[0] is not None, item[0] or ""))
    ]
    quick_by_status_out = {str(s): n for s, n in sorted(quick_by_status.items())}

    return LBSummary(
        rows=len(entries),
        failed=failed,
        throttled=throttled,
        rejected=rejected,
        cut=cut,
        slow=slow,
        untimed=untimed,
        unanswered=unanswered,
        odd=odd,
        all_estimate=all_estimate,
        quick_by_status=quick_by_status_out,
        quick_over_500ms=quick_over_500ms,
        quick_successes=quick_successes,
        quick_200_ms=quick_200_ms,
        quick_200=quick_200,
        quick_202=quick_202,
        other_200=other_200,
        other_202=other_202,
        backend_503=backend_503,
    )


def _parse_pass_line(node: str, match: re.Match[str]) -> PassLine:
    process = match.group("process")
    started_ms = int(match.group("started_ms"))
    last = match.group("last") == "1"
    at_ms = int(match.group("at_ms"))
    if at_ms < started_ms:
        raise Refused(f"process {process} pass total has at_ms {at_ms} before started_ms {started_ms}")
    totals = _loads_strict(match.group("totals"), f"process {process} pass totals")
    if not isinstance(totals, dict) or set(totals.keys()) != PASS_TOTAL_KEYS:
        raise Refused(f"process {process} pass totals must have exactly {sorted(PASS_TOTAL_KEYS)}")
    passes = _non_neg_int(totals["passes"], f"process {process} passes")
    aborted = _non_neg_int(totals["aborted"], f"process {process} aborted")
    if aborted > passes:
        raise Refused(f"process {process} aborted {aborted} exceeds passes {passes}")

    added_raw = totals["added"]
    if not isinstance(added_raw, dict) or set(added_raw.keys()) != ADDED_BUCKET_SET:
        raise Refused(f"process {process} added must have all eight buckets")
    added = {bucket: _non_neg_int(added_raw[bucket], f"process {process} added.{bucket}") for bucket in ADDED_BUCKETS}
    if sum(added.values()) != passes:
        raise Refused(f"process {process} added sum {sum(added.values())} does not equal passes {passes}")

    status_raw = totals["status"]
    if not isinstance(status_raw, dict):
        raise Refused(f"process {process} status must be a JSON object")
    status: dict[str, int] = {}
    for code, count in status_raw.items():
        if not isinstance(code, str) or (code != "none" and not STATUS_CODE_RE.fullmatch(code)):
            raise Refused(f"process {process} has invalid status key {code!r}")
        status[code] = _non_neg_int(count, f"process {process} status.{code}")
    if sum(status.values()) != passes:
        raise Refused(f"process {process} status sum {sum(status.values())} does not equal passes {passes}")

    return PassLine(
        node=node,
        process=process,
        started_ms=started_ms,
        last=last,
        at_ms=at_ms,
        passes=passes,
        aborted=aborted,
        added=added,
        status=status,
    )


def _parse_settle_line(node: str, match: re.Match[str]) -> SettleLine:
    process = match.group("process")
    started_raw = match.group("started_ms")
    started_ms = int(started_raw) if started_raw is not None else None
    last = match.group("last") == "1"
    at_ms = int(match.group("at_ms"))
    if started_ms is not None and at_ms < started_ms:
        raise Refused(f"process {process} settle total has at_ms {at_ms} before started_ms {started_ms}")
    totals_raw = _loads_strict(match.group("totals"), f"process {process} settle totals")
    if not isinstance(totals_raw, dict):
        raise Refused(f"process {process} settle totals must be a JSON object")
    totals: dict[str, int] = {}
    for key, val in totals_raw.items():
        if not isinstance(key, str) or not key:
            raise Refused(f"process {process} settle totals has invalid key {key!r}")
        totals[key] = _non_neg_int(val, f"process {process} settle totals.{key}")
    arrived = totals.get("arrived", 0)
    ended = sum(v for k, v in totals.items() if k != "arrived")
    if ended > arrived:
        raise Refused(f"process {process} settle totals has {ended} ended, more than {arrived} arrived")
    held_back_raw = match.group("held_back")
    if held_back_raw is not None:
        held_back = _loads_strict(held_back_raw, f"process {process} held_back")
        if not isinstance(held_back, dict):
            raise Refused(f"process {process} held_back must be a JSON object")
        for key, val in held_back.items():
            if not isinstance(key, str) or not key:
                raise Refused(f"process {process} held_back has invalid key {key!r}")
            _non_neg_int(val, f"process {process} held_back.{key}")
    return SettleLine(
        node=node,
        process=process,
        started_ms=started_ms,
        last=last,
        at_ms=at_ms,
        totals=totals,
    )


def _validate_pass_series(process: str, lines: list[PassLine]) -> list[PassLine]:
    if len({ln.node for ln in lines}) != 1:
        raise Refused(f"process {process} appears on more than one node")
    if len({ln.started_ms for ln in lines}) != 1:
        raise Refused(f"process {process} changes started_ms across lines")
    ordered = sorted(lines, key=lambda ln: (ln.at_ms, ln.last, ln.passes, ln.aborted))
    last_count = sum(1 for ln in ordered if ln.last)
    if last_count > 1:
        raise Refused(f"process {process} wrote last=1 more than once")
    if last_count == 1 and not ordered[-1].last:
        raise Refused(f"process {process} wrote a line after last=1")
    for prev, cur in zip(ordered, ordered[1:], strict=False):
        if cur.passes < prev.passes or cur.aborted < prev.aborted:
            raise Refused(f"process {process} pass totals decreased at {cur.at_ms}")
        for bucket in ADDED_BUCKETS:
            if cur.added[bucket] < prev.added[bucket]:
                raise Refused(f"process {process} added.{bucket} decreased at {cur.at_ms}")
        for code, count in prev.status.items():
            if cur.status.get(code, 0) < count:
                raise Refused(f"process {process} status.{code} decreased at {cur.at_ms}")
    return ordered


def _validate_settle_series(process: str, lines: list[SettleLine]) -> list[SettleLine]:
    if len({ln.node for ln in lines}) != 1:
        raise Refused(f"process {process} settle totals appear on more than one node")
    starts = {ln.started_ms for ln in lines if ln.started_ms is not None}
    if len(starts) > 1:
        raise Refused(f"process {process} settle totals change started_ms across lines")
    ordered = sorted(lines, key=lambda ln: (ln.at_ms, ln.last, ln.totals.get("arrived", 0), sum(ln.totals.values())))
    last_count = sum(1 for ln in ordered if ln.last)
    if last_count > 1:
        raise Refused(f"process {process} settle totals wrote last=1 more than once")
    if last_count == 1 and not ordered[-1].last:
        raise Refused(f"process {process} settle totals wrote a line after last=1")
    for prev, cur in zip(ordered, ordered[1:], strict=False):
        for key, count in prev.totals.items():
            if cur.totals.get(key, 0) < count:
                raise Refused(f"process {process} settle totals.{key} decreased at {cur.at_ms}")
    return ordered


def read_journal(
    entries: Sequence[dict[str, Any]],
    *,
    start_ms: int,
    end_ms: int,
    nodes: Sequence[str],
) -> SpanTotals:
    """Validate journal totals, check node coverage, and sum span deltas."""
    pass_raw: dict[str, list[PassLine]] = defaultdict(list)
    settle_raw: dict[str, list[SettleLine]] = defaultdict(list)

    for idx, entry in enumerate(entries):
        labels = entry.get("labels")
        if not isinstance(labels, dict):
            raise Refused(f"journal entry {idx} is missing labels")
        node = labels.get("compute.googleapis.com/resource_name")
        if not isinstance(node, str) or not node:
            raise Refused(f"journal entry {idx} is missing compute.googleapis.com/resource_name")
        payload = entry.get("jsonPayload")
        if not isinstance(payload, dict):
            raise Refused(f"journal entry {idx} is missing jsonPayload")
        message = payload.get("MESSAGE")
        if not isinstance(message, str):
            raise Refused(f"journal entry {idx} is missing jsonPayload.MESSAGE")
        text = message.rstrip("\r\n")

        pass_match = PASS_TOTAL_RE.search(text)
        if pass_match:
            line = _parse_pass_line(node, pass_match)
            pass_raw[line.process].append(line)
            continue

        settle_match = SETTLES_TOTAL_RE.search(text)
        if settle_match:
            sline = _parse_settle_line(node, settle_match)
            settle_raw[sline.process].append(sline)
            continue

        raise Refused(f"journal entry {idx} does not parse as a settle or pass total: {text!r}")

    pass_by_proc = {p: _validate_pass_series(p, lines) for p, lines in pass_raw.items()}
    settle_by_proc = {p: _validate_settle_series(p, lines) for p, lines in settle_raw.items()}

    for proc, slines in settle_by_proc.items():
        if proc in pass_by_proc:
            pnode = pass_by_proc[proc][0].node
            pstart = pass_by_proc[proc][0].started_ms
            if slines[0].node != pnode:
                raise Refused(f"process {proc} reports node {slines[0].node!r} in settle totals and {pnode!r} in pass totals")
            for sln in slines:
                if sln.started_ms is not None and sln.started_ms != pstart:
                    raise Refused(f"process {proc} started_ms differs between settle totals and pass totals")
                if sln.at_ms < pstart:
                    raise Refused(f"process {proc} settle total at_ms {sln.at_ms} is before started_ms {pstart}")

    active_pass_starts: dict[str, int] = {}
    # Every process a node ran around the span, as (start, stop, stopped
    # cleanly): stop is its last=1 line's at_ms, or E for one still running.
    intervals_by_node: dict[str, list[tuple[int, int, bool]]] = defaultdict(list)
    for lines in pass_by_proc.values():
        if lines[0].started_ms >= end_ms:
            continue
        if lines[-1].last:
            intervals_by_node[lines[0].node].append((lines[0].started_ms, lines[-1].at_ms, True))
        else:
            intervals_by_node[lines[0].node].append((lines[0].started_ms, end_ms, False))
    total_passes = 0
    total_aborted = 0
    total_added = {bucket: 0 for bucket in ADDED_BUCKETS}
    total_status: Counter[str] = Counter()

    for proc, lines in sorted(pass_by_proc.items()):
        started_ms = lines[0].started_ms
        node = lines[0].node
        last_line = lines[-1] if lines[-1].last else None

        if started_ms >= end_ms:
            continue
        if last_line is not None and last_line.at_ms < start_ms:
            continue

        if started_ms >= start_ms:
            base_passes = 0
            base_aborted = 0
            base_added = {bucket: 0 for bucket in ADDED_BUCKETS}
            base_status: dict[str, int] = {}
        else:
            baseline = next((ln for ln in lines if ln.at_ms >= start_ms), None)
            if baseline is None or baseline.at_ms >= start_ms + TWO_MINUTES_MS:
                raise Refused(f"process {proc} has no pass-total baseline before S + 2 minutes")
            base_passes = baseline.passes
            base_aborted = baseline.aborted
            base_added = baseline.added
            base_status = baseline.status

        close_after = next((ln for ln in lines if ln.at_ms >= end_ms), None)
        if close_after is not None and close_after.at_ms < end_ms + TWO_MINUTES_MS:
            close = close_after
        elif last_line is not None and last_line.at_ms < end_ms:
            close = last_line
        else:
            raise Refused(f"process {proc} has no pass-total close line before E + 2 minutes and no last=1 before E")

        active_pass_starts[proc] = started_ms

        total_passes += close.passes - base_passes
        total_aborted += close.aborted - base_aborted
        for bucket in ADDED_BUCKETS:
            total_added[bucket] += close.added[bucket] - base_added[bucket]
        for code in set(close.status) | set(base_status):
            delta = close.status.get(code, 0) - base_status.get(code, 0)
            if delta > 0:
                total_status[code] += delta

    for node in nodes:
        # A node is covered when its processes leave no gap within [S, E),
        # but for a restart: a gap that begins at a process's clean stop
        # (its last=1 line) and ends at the next process's start within two
        # minutes, while no process runs and nothing can pass.
        intervals = sorted(intervals_by_node.get(node, ()))
        if not intervals or intervals[0][0] > start_ms:
            first = intervals[0][0] if intervals else end_ms
            raise Refused(f"node {node} has a coverage gap from {start_ms} to {first}")
        covered, clean = intervals[0][1], intervals[0][2]
        for lo, hi, stopped in intervals[1:]:
            if lo > covered and covered < end_ms and lo > start_ms:
                if not (clean and lo - covered < TWO_MINUTES_MS):
                    raise Refused(f"node {node} has a coverage gap from {covered} to {lo}")
            if hi > covered:
                covered, clean = hi, stopped
        if covered < end_ms:
            raise Refused(f"node {node} has a coverage gap from {covered} to {end_ms}")

    active_settle_procs: set[str] = set()
    for proc, slines in settle_by_proc.items():
        slast = slines[-1] if slines[-1].last else None
        known_start = (
            pass_by_proc[proc][0].started_ms
            if proc in pass_by_proc
            else next((ln.started_ms for ln in slines if ln.started_ms is not None), None)
        )
        if known_start is not None and known_start >= end_ms:
            continue
        if slast is not None and slast.at_ms < start_ms:
            continue
        active_settle_procs.add(proc)

    if set(active_pass_starts) != active_settle_procs:
        only_pass = sorted(set(active_pass_starts) - active_settle_procs)
        only_settle = sorted(active_settle_procs - set(active_pass_starts))
        raise Refused(
            f"process sets differ over the span (only in pass totals: {only_pass}, only in settle totals: {only_settle})"
        )

    total_arrived = 0
    for proc, started_ms in sorted(active_pass_starts.items()):
        slines = settle_by_proc[proc]
        slast = slines[-1] if slines[-1].last else None
        if started_ms >= start_ms:
            base_arrived = 0
        else:
            sbase = next((ln for ln in slines if ln.at_ms >= start_ms), None)
            if sbase is None or sbase.at_ms >= start_ms + TWO_MINUTES_MS:
                raise Refused(f"process {proc} has no settle-total baseline before S + 2 minutes")
            base_arrived = sbase.totals.get("arrived", 0)

        sclose_after = next((ln for ln in slines if ln.at_ms >= end_ms), None)
        if sclose_after is not None and sclose_after.at_ms < end_ms + TWO_MINUTES_MS:
            close_arrived = sclose_after.totals.get("arrived", 0)
        elif slast is not None and slast.at_ms < end_ms:
            close_arrived = slast.totals.get("arrived", 0)
        else:
            raise Refused(f"process {proc} has no settle-total close line before E + 2 minutes and no last=1 before E")

        total_arrived += close_arrived - base_arrived

    over_25ms = sum(total_added[b] for b in OVER_25MS_BUCKETS)
    over_100ms = sum(total_added[b] for b in OVER_100MS_BUCKETS)
    over_250ms = sum(total_added[b] for b in OVER_250MS_BUCKETS)
    over_1s = total_added["gt_1s"]

    return SpanTotals(
        processes=len(active_pass_starts),
        arrived=total_arrived,
        passes=total_passes,
        aborted=total_aborted,
        added=total_added,
        status=dict(sorted(total_status.items())),
        over_25ms=over_25ms,
        over_100ms=over_100ms,
        over_250ms=over_250ms,
        over_1s=over_1s,
    )


def _evaluate_hard(
    edge_lb: LBSummary,
    other_lb: LBSummary,
    reference_lb: LBSummary | None,
    totals: SpanTotals,
) -> dict[str, Any]:
    reasons: list[str] = []
    if edge_lb.untimed != 0:
        reasons.append(f"edge_lb has {edge_lb.untimed} untimed entries")
    if edge_lb.odd != 0:
        reasons.append(f"edge_lb has {edge_lb.odd} odd answers below 400")
    edge_bad_failed = [
        item for item in edge_lb.failed if not (item["status"] == 503 and item["details"] == BACKEND_SENT)
    ]
    if edge_bad_failed:
        reasons.append("edge_lb has failures other than backend-sent 503")
    if edge_lb.throttled != 0:
        reasons.append(f"edge_lb has {edge_lb.throttled} throttled entries")
    if edge_lb.unanswered:
        reasons.append("edge_lb has unanswered entries")

    def _check_direct(label: str, lb: LBSummary) -> None:
        if lb.untimed != 0:
            reasons.append(f"{label} has {lb.untimed} untimed entries")
        if lb.odd != 0:
            reasons.append(f"{label} has {lb.odd} odd answers below 400")
        if any(item["details"] != BACKEND_SENT for item in lb.failed):
            reasons.append(f"{label} has failures not sent by backend")
        if any(item["details"] != CLIENT_DISCONNECT for item in lb.unanswered):
            reasons.append(f"{label} has unanswered entries other than {CLIENT_DISCONNECT}")

    _check_direct("other_lb", other_lb)
    if reference_lb is not None:
        _check_direct("reference_lb", reference_lb)

    totals_odd_status = {
        code: count
        for code, count in totals.status.items()
        if count > 0 and code != "none" and int(code) < 400 and int(code) not in (200, 202)
    }
    if totals_odd_status:
        reasons.append(f"totals has statuses below 400 other than 200 and 202: {totals_odd_status}")

    result: dict[str, Any] = {
        "state": "stop" if reasons else "met",
        "reasons": reasons,
        "edge_untimed": edge_lb.untimed,
        "edge_odd": edge_lb.odd,
        "edge_throttled": edge_lb.throttled,
        "edge_failed": edge_lb.failed,
        "edge_unanswered": edge_lb.unanswered,
        "other_untimed": other_lb.untimed,
        "other_odd": other_lb.odd,
        "other_failed": other_lb.failed,
        "other_unanswered": other_lb.unanswered,
        "totals_odd_status": totals_odd_status,
    }
    if reference_lb is not None:
        result["reference_untimed"] = reference_lb.untimed
        result["reference_odd"] = reference_lb.odd
        result["reference_failed"] = reference_lb.failed
        result["reference_unanswered"] = reference_lb.unanswered
    return result


def evaluate(
    *,
    weight: int,
    start: str,
    end: str,
    scope: str,
    nodes: Sequence[str],
    edge_lb: LBSummary,
    other_lb: LBSummary,
    totals: SpanTotals,
    reference_lb: LBSummary | None = None,
) -> tuple[dict[str, Any], int]:
    """Evaluate all gates and compute the report and exit code."""
    if weight == 100:
        if reference_lb is None:
            raise Refused("--reference-lb is required at weight 100")
        comp_lb = reference_lb
    else:
        comp_lb = other_lb

    gates: dict[str, dict[str, Any]] = {}
    gates["hard"] = _evaluate_hard(edge_lb, other_lb, reference_lb, totals)

    if weight == 0:
        for name in ("latency", "typical", "tail", "answers", "adverse", "traffic", "count"):
            gates[name] = {"state": "skipped"}
    else:
        no_passes = totals.passes == 0

        # latency
        max_25 = Fraction(totals.passes, 10) + 2
        max_100 = Fraction(totals.passes, 100) + 2
        max_250 = Fraction(totals.passes, 500) + 1
        if no_passes:
            lat_state = "not_met"
        elif (
            totals.over_25ms <= max_25
            and totals.over_100ms <= max_100
            and totals.over_250ms <= max_250
            and totals.over_1s <= 1
        ):
            lat_state = "met"
        else:
            lat_state = "missed"
        gates["latency"] = {
            "state": lat_state,
            "passes": totals.passes,
            "over_25ms": totals.over_25ms,
            "over_25ms_max": float(max_25),
            "over_100ms": totals.over_100ms,
            "over_100ms_max": float(max_100),
            "over_250ms": totals.over_250ms,
            "over_250ms_max": float(max_250),
            "over_1s": totals.over_1s,
            "over_1s_max": 1,
        }

        # typical
        edge_q200_n = len(edge_lb.quick_200_ms)
        other_q200_n = len(comp_lb.quick_200_ms)
        edge_med_ms: Decimal | None = statistics.median(edge_lb.quick_200_ms) if edge_q200_n else None
        other_med_ms: Decimal | None = statistics.median(comp_lb.quick_200_ms) if other_q200_n else None
        if (
            no_passes
            or edge_med_ms is None
            or other_med_ms is None
            or edge_q200_n < TYPICAL_MIN_SAMPLES
            or other_q200_n < TYPICAL_MIN_SAMPLES
        ):
            typ_state = "not_met"
        else:
            typ_state = "met" if edge_med_ms <= other_med_ms + TYPICAL_MAX_SHIFT_MS else "missed"
        gates["typical"] = {
            "state": typ_state,
            "edge_quick_200": edge_q200_n,
            "other_quick_200": other_q200_n,
            "edge_median_ms": float(edge_med_ms) if edge_med_ms is not None else None,
            "other_median_ms": float(other_med_ms) if other_med_ms is not None else None,
            "max_ms": float(other_med_ms + TYPICAL_MAX_SHIFT_MS) if other_med_ms is not None else None,
        }

        # tail
        x = comp_lb.quick_over_500ms
        m = comp_lb.quick_successes
        n = edge_lb.quick_successes
        if no_passes or m == 0:
            tail_state = "not_met"
            tail_max: float | None = None
        else:
            tail_limit = Fraction(3, 2) * Fraction(x + 3, m) * n + 3
            tail_state = "met" if edge_lb.quick_over_500ms <= tail_limit else "missed"
            tail_max = float(tail_limit)
        gates["tail"] = {
            "state": tail_state,
            "edge_over_500ms": edge_lb.quick_over_500ms,
            "edge_quick": n,
            "other_over_500ms": x,
            "other_quick": m,
            "max": tail_max,
        }

        # answers
        x1 = totals.status.get("202", 0)
        n1 = totals.status.get("200", 0) + x1
        x2 = 10 * comp_lb.quick_202 + comp_lb.other_202
        n2 = 10 * (comp_lb.quick_200 + comp_lb.quick_202) + comp_lb.other_200 + comp_lb.other_202
        m2 = comp_lb.quick_200 + comp_lb.quick_202 + comp_lb.other_200 + comp_lb.other_202
        if no_passes or n1 == 0 or m2 == 0:
            ans_state = "not_met"
            p_val: float | None = None
            diff_val: float | None = None
            tol_val: float | None = None
        else:
            r1 = x1 / n1
            r2 = x2 / n2
            p_val = (x1 + r2 * m2) / (n1 + m2)
            variance = max(0.0, p_val * (1.0 - p_val)) * (1.0 / n1 + 1.0 / m2)
            tol_val = ANSWERS_Z * math.sqrt(variance)
            diff_val = abs(r1 - r2)
            if tol_val > ANSWERS_MAX_TOLERANCE:
                ans_state = "not_met"
            elif diff_val <= tol_val:
                ans_state = "met"
            else:
                ans_state = "missed"
        gates["answers"] = {
            "state": ans_state,
            "x1": x1,
            "n1": n1,
            "x2": x2,
            "n2": n2,
            "m2": m2,
            "p": p_val,
            "diff": diff_val,
            "tolerance": tol_val,
        }

        # adverse
        edge_adverse = edge_lb.rejected + max(edge_lb.cut, totals.aborted) + edge_lb.slow + edge_lb.backend_503
        other_adverse = comp_lb.rejected + comp_lb.cut + comp_lb.slow + comp_lb.backend_503
        if no_passes or comp_lb.all_estimate == 0:
            adv_state = "not_met"
            adv_max: float | None = None
        else:
            adv_limit = Fraction(3, 2) * Fraction(other_adverse + 3, comp_lb.all_estimate) * totals.passes + 2
            adv_state = "met" if edge_adverse <= adv_limit else "missed"
            adv_max = float(adv_limit)
        gates["adverse"] = {
            "state": adv_state,
            "edge_adverse": edge_adverse,
            "edge_rejected": edge_lb.rejected,
            "edge_cut": edge_lb.cut,
            "edge_aborted": totals.aborted,
            "edge_slow": edge_lb.slow,
            "edge_backend_503": edge_lb.backend_503,
            "other_adverse": other_adverse,
            "other_all": comp_lb.all_estimate,
            "passes": totals.passes,
            "max": adv_max,
        }

        # traffic (always compares against the live other backend, even at weight 100)
        if scope == "hour" and weight in (1, 5):
            gates["traffic"] = {"state": "skipped"}
        elif no_passes:
            gates["traffic"] = {
                "state": "not_met",
                "passes": totals.passes,
                "other_all": other_lb.all_estimate,
                "share": None,
            }
        else:
            total_traffic = totals.passes + other_lb.all_estimate
            edge_share = Fraction(totals.passes, total_traffic)
            if weight == 100:
                other_share = Fraction(other_lb.all_estimate, total_traffic)
                traf_state = "met" if other_share <= TRAFFIC_100_MAX_OTHER_SHARE else "missed"
                gates["traffic"] = {
                    "state": traf_state,
                    "passes": totals.passes,
                    "other_all": other_lb.all_estimate,
                    "share": float(edge_share),
                    "other_share": float(other_share),
                    "max_other_share": float(TRAFFIC_100_MAX_OTHER_SHARE),
                }
            else:
                min_share, max_share = TRAFFIC_BANDS[weight]
                traf_state = "met" if min_share <= edge_share <= max_share else "missed"
                gates["traffic"] = {
                    "state": traf_state,
                    "passes": totals.passes,
                    "other_all": other_lb.all_estimate,
                    "share": float(edge_share),
                    "min_share": float(min_share),
                    "max_share": float(max_share),
                }

        # count
        if scope == "hour":
            gates["count"] = {"state": "skipped"}
        else:
            min_arrived = COUNT_MINIMUMS[weight]
            cnt_state = "met" if (not no_passes and totals.arrived >= min_arrived) else "not_met"
            gates["count"] = {
                "state": cnt_state,
                "arrived": totals.arrived,
                "min_arrived": min_arrived,
            }

    states = {gate["state"] for gate in gates.values()}
    if "stop" in states:
        code = 4
    elif "missed" in states:
        code = 1
    elif "not_met" in states:
        code = 3
    else:
        code = 0

    report: dict[str, Any] = {
        "weight": weight,
        "scope": scope,
        "start": start,
        "end": end,
        "nodes": list(nodes),
        "edge_lb": edge_lb.to_dict(),
        "other_lb": other_lb.to_dict(),
        "totals": totals.to_dict(),
        "gates": gates,
    }
    if reference_lb is not None:
        report["reference_lb"] = reference_lb.to_dict()
    return report, code


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--weight", type=int, choices=VALID_WEIGHTS, required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--scope", choices=VALID_SCOPES, required=True)
    parser.add_argument("--nodes", required=True)
    parser.add_argument("--edge-lb", action="extend", nargs="+", required=True, metavar="FILE")
    parser.add_argument("--other-lb", action="extend", nargs="+", required=True, metavar="FILE")
    parser.add_argument("--journal", action="extend", nargs="+", required=True, metavar="FILE")
    parser.add_argument("--reference-lb", action="extend", nargs="+", default=None, metavar="FILE")
    args = parser.parse_args(argv)

    try:
        start_ms = parse_utc_ms(args.start)
        end_ms = parse_utc_ms(args.end)
        if end_ms <= start_ms:
            raise Refused("--end must be after --start")
        nodes = parse_nodes(args.nodes)
        if args.weight == 100 and not args.reference_lb:
            raise Refused("--reference-lb is required at weight 100")
        if args.weight != 100 and args.reference_lb:
            raise Refused("--reference-lb is only valid at weight 100")

        edge_lb = summarize_lb(read_log_files(args.edge_lb))
        other_lb = summarize_lb(read_log_files(args.other_lb))
        reference_lb = summarize_lb(read_log_files(args.reference_lb)) if args.reference_lb else None
        totals = read_journal(read_log_files(args.journal), start_ms=start_ms, end_ms=end_ms, nodes=nodes)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    report, exit_code = evaluate(
        weight=args.weight,
        start=args.start,
        end=args.end,
        scope=args.scope,
        nodes=nodes,
        edge_lb=edge_lb,
        other_lb=other_lb,
        totals=totals,
        reference_lb=reference_lb,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
