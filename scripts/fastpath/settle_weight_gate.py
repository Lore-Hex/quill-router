#!/usr/bin/env python3
"""Evaluate the settle route weight gates from load balancer and journal reads
(docs/runbooks/fastpath-deploy.md, "Raising the settle route weight", step 5).

    settle_weight_gate.py --weight W --configured-weight N \\
        (--start S --restart-journal FILE --restart-journal-start T --release COMMIT | --applied A0,A1) \\
        (--end E | --closing --next-applied B0,B1) \\
        --scope hour|pool [--previous-end PREV] [--handoff WEIGHT,B0,B1] \\
        [--ramp R0,R1] --way-back PATH --nodes NODE,NODE \\
        --edge-lb HOUR=FILE... --other-lb HOUR=FILE... \\
        --journal-start T --journal FILE... [--compare FILE...]

Each journal, restart-journal, or compare FILE is one `gcloud logging read
--format=json` output.
Each backend's load balancer evidence is one JSON object file per hour on the
step's hour grid covering the whole overage span, recording the queried backend,
query interval [H - 30s, H + 1h), and fetch start time beside its entries and
selected by completion time (start plus latency, or start when untimed). Any
file holding 100,000 entries fails the read because Cloud Logging truncated it
at the limit.

Exit codes:
  0  Every gate read is met.
  1  At least one gate is missed, and none is stopped.
  2  The read failed; no gate is judged.
  3  At least one gate is not met before 72 hours on a non-closing pool (or on
     hour scope), and none is missed or stopped.
  4  At least one gate stopped the step.
  5  Held for a person to decide (at least one gate is still not met on a
     positive-weight pool at or past 72 hours, or at its 72-hour hold point,
     or on a closing pool read, and none is missed or stopped).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VALID_WEIGHTS = (0, 1, 5, 50, 100)
NEXT_WEIGHT: dict[int, int] = {
    1: 5,
    5: 50,
    50: 100,
}
VALID_SCOPES = ("hour", "pool")
MAX_LOG_ENTRIES = 100_000
HOUR_MS = 3_600_000
HOUR_NS = HOUR_MS * 1_000_000
LB_OVERLAP_NS = 30 * 1_000_000_000
LB_FILE_KEYS = frozenset({"backend", "start", "end", "fetched", "entries"})
START_LINE_WINDOW_MS = 5_000
# Margin above startBudget plus service.WarmStall covering execve, Go runtime
# init and flag parsing between systemd's start line and main arming
# startWatch, local listener and edge setup between WarmSession returning and
# edge.New taking started_ms, and journald timestamp skew. Keeps the whole
# bound (240 s) below the 5-minute journal lookback.
SYSTEMD_START_MARGIN_MS = 15_000
# Whole start bound from systemd's "Started fastpath.service" line to
# edge.New taking started_ms: startBudget(2) in fastpath/cmd/fastpath/main.go
# (2 secret reads at secretDeadline 15 s plus service.StartStall 60 s = 90 s),
# plus service.WarmStall (store.WarmSessionWait 2 min plus StartDeadline
# 15 s = 135 s), plus SYSTEMD_START_MARGIN_MS (15 s) = 240 s.
SYSTEMD_START_WINDOW_MS = 240_000
SYSTEMD_START_WINDOW_NS = SYSTEMD_START_WINDOW_MS * 1_000_000
TWO_MINUTES_MS = 120_000
THREE_MINUTES_MS = 3 * 60_000
FIVE_MINUTES_MS = 5 * 60_000
SEVEN_MINUTES_MS = 7 * 60_000
SIXTY_FIVE_MINUTES_MS = HOUR_MS + FIVE_MINUTES_MS
# Journal reads begin SYSTEMD_START_WINDOW_MS earlier than their lookback floor
# so any intervening process line between a candidate start and started_ms is in
# the read.
JOURNAL_LOOKBACK_MS = FIVE_MINUTES_MS + SYSTEMD_START_WINDOW_MS
JOURNAL_LOOKBACK_NS = JOURNAL_LOOKBACK_MS * 1_000_000
RESTART_JOURNAL_LOOKBACK_MS = SIXTY_FIVE_MINUTES_MS + SYSTEMD_START_WINDOW_MS
RESTART_JOURNAL_LOOKBACK_NS = RESTART_JOURNAL_LOOKBACK_MS * 1_000_000
RESTART_JOURNAL_WINDOW_MS = RESTART_JOURNAL_LOOKBACK_MS - FIVE_MINUTES_MS
# Margin for the load balancer to take up a newly applied weight.
WEIGHT_PROPAGATION_MS = 5 * 60_000
MAX_RESTART_GAP_MS = 60_000
FIVE_MINUTES_NS = 5 * 60 * 1_000_000_000
SIXTY_FIVE_MINUTES_NS = HOUR_NS + FIVE_MINUTES_NS
THREE_MINUTES_NS = 3 * 60 * 1_000_000_000
SEVEN_MINUTES_NS = 7 * 60 * 1_000_000_000
EDGE_BACKEND = "tr-fastpath-edge-backend"
OTHER_BACKEND = "trusted-router-control-terminal-c1-backend"
BACKEND_SENT = "response_sent_by_backend"
CLIENT_DISCONNECT = "client_disconnected_before_any_response"
CLIENT_DISCONNECT_PREFIX = "client_disconnected_"
LOG_SEVERITY_RANK: dict[str, int] = {
    "DEFAULT": 0,
    "DEBUG": 100,
    "INFO": 200,
    "NOTICE": 300,
    "WARNING": 400,
    "ERROR": 500,
    "CRITICAL": 600,
    "ALERT": 700,
    "EMERGENCY": 800,
}
WARNING_SEVERITY_RANK = LOG_SEVERITY_RANK["WARNING"]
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
PASS_TOTAL_KEYS_NO_CUT = frozenset({"passes", "aborted", "added", "status"})
PASS_TOTAL_KEYS_WITH_CUT = frozenset({"passes", "aborted", "cut", "added", "status"})
OVER_25MS_BUCKETS = ("le_50ms", "le_100ms", "le_250ms", "le_1s", "gt_1s")
OVER_100MS_BUCKETS = ("le_250ms", "le_1s", "gt_1s")
OVER_250MS_BUCKETS = ("le_1s", "gt_1s")

HOLD_HOURS = 72
HOLD_MS = HOLD_HOURS * HOUR_MS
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
UTC_ISO_NS_RE = re.compile(
    r"^(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})T(?P<time>[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.(?P<frac>[0-9]{1,9}))?(?:Z|\+00:00)$"
)
CANONICAL_HOUR_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00:00Z$")
SETTLE_URL_RE = re.compile(r"^https?://[^/?#]+/internal/gateway/settle(?:\?.*)?$")
LATENCY_RE = re.compile(r"^(?P<whole>[0-9]+)(?:\.(?P<frac>[0-9]+))?s$")
STATUS_CODE_RE = re.compile(r"^[0-9]{3}$")
WHOLE_NUMBER_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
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
SETTLE_DIFFERS_RE = re.compile(r"\bfastpath\.settle_differs\b")
SYSTEMD_START_RE = re.compile(r"^Started fastpath\.service( - .*)?\.$")
RELEASE_RE = re.compile(r"^[0-9a-f]{40}$")


def _systemd_start_message(release: str) -> str:
    """Return the exact systemd start message for a pinned release."""
    return f"Started fastpath.service - TrustedRouter fast admission node ({release})."


def _is_systemd_start(text: str, payload: dict[str, Any], *, require_fields: bool) -> bool:
    """Return True when a journal entry is systemd's start of fastpath.service."""
    if not SYSTEMD_START_RE.fullmatch(text):
        return False
    if "UNIT" in payload:
        if payload["UNIT"] != "fastpath.service":
            return False
    elif require_fields:
        return False
    if "SYSLOG_IDENTIFIER" in payload:
        if payload["SYSLOG_IDENTIFIER"] != "systemd":
            return False
    elif require_fields:
        return False
    return True


class Refused(Exception):
    """The read is incomplete or malformed, so no gate can be judged."""


@dataclass(frozen=True)
class LBSummary:
    failed: list[dict[str, Any]]
    throttled: int
    rejected: int
    cut: int
    slow: int
    untimed: int
    unanswered: list[dict[str, Any]]
    odd: int
    bad_details: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "failed": self.failed,
            "throttled": self.throttled,
            "rejected": self.rejected,
            "cut": self.cut,
            "slow": self.slow,
            "untimed": self.untimed,
            "unanswered": self.unanswered,
            "odd": self.odd,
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
    cut: int | None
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
    passes: int
    narrow_passes: int
    aborted: int
    cut: int | None
    added: dict[str, int]
    narrow_added: dict[str, int]
    status: dict[str, int]
    over_25ms: int
    over_100ms: int
    over_250ms: int
    over_1s: int
    narrow_over_25ms: int
    narrow_over_100ms: int
    narrow_over_250ms: int
    narrow_over_1s: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "processes": self.processes,
            "passes": self.passes,
            "narrow_passes": self.narrow_passes,
            "aborted": self.aborted,
            "cut": self.cut,
            "added": self.added,
            "narrow_added": self.narrow_added,
            "status": self.status,
            "over_25ms": self.over_25ms,
            "over_100ms": self.over_100ms,
            "over_250ms": self.over_250ms,
            "over_1s": self.over_1s,
            "narrow_over_25ms": self.narrow_over_25ms,
            "narrow_over_100ms": self.narrow_over_100ms,
            "narrow_over_250ms": self.narrow_over_250ms,
            "narrow_over_1s": self.narrow_over_1s,
        }


@dataclass(frozen=True)
class JournalDiffers:
    per_proc_delta: dict[str, int]
    differs_ids: frozenset[str]

    @property
    def differs_delta(self) -> int:
        return sum(self.per_proc_delta.values())

    @property
    def differs_lines(self) -> int:
        return len(self.differs_ids)


@dataclass(frozen=True)
class CompareSummary:
    processes: int
    differs_delta: int
    differs_lines: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "processes": self.processes,
            "differs_delta": self.differs_delta,
            "differs_lines": self.differs_lines,
        }


def _is_client_disconnect(details: str | None) -> bool:
    return details is not None and details.startswith(CLIENT_DISCONNECT_PREFIX)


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


def parse_utc_ns(text: str) -> int:
    """Parse a UTC ISO timestamp with up to nanosecond precision."""
    match = UTC_ISO_NS_RE.fullmatch(text)
    if not match:
        raise Refused(f"not a UTC ISO time: {text!r}")
    try:
        base = dt.datetime.fromisoformat(f"{match.group('date')}T{match.group('time')}+00:00")
    except ValueError as exc:
        raise Refused(f"not a valid UTC ISO time: {text!r}") from exc
    delta = base - EPOCH
    frac = match.group("frac") or ""
    ns = int(frac.ljust(9, "0"))
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + ns


def format_utc_ms(ms: int) -> str:
    """Format whole milliseconds since the epoch as a UTC ISO timestamp."""
    sec, rem = divmod(ms, 1000)
    base = (EPOCH + dt.timedelta(seconds=sec)).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{base}.{rem:03d}Z" if rem else f"{base}Z"


def parse_applied_window(text: str, flag: str) -> tuple[int, int, str, str]:
    """Parse START,END of an apply as two UTC ISO timestamps with START <= END."""
    parts = text.split(",")
    if len(parts) != 2:
        raise Refused(f"{flag} must have the form START,END")
    start_raw, end_raw = parts
    start_ms = parse_utc_ms(start_raw)
    end_ms = parse_utc_ms(end_raw)
    if end_ms < start_ms:
        raise Refused(f"{flag} end {end_raw!r} is before start {start_raw!r}")
    return start_ms, end_ms, start_raw, end_raw


def _check_not_before_ramp(
    start_ms: int,
    r1_ms: int,
    *,
    flag: str,
    raw: str,
    ramp_raw: str,
    r1_raw: str,
) -> None:
    """Refuse evidence whose start precedes the ramp's weight-1 apply end."""
    if start_ms < r1_ms:
        raise Refused(f"{flag} {raw!r} starts before --ramp {ramp_raw!r} end {r1_raw!r}")


def parse_handoff(text: str) -> tuple[int, int, int, str, str]:
    """Parse WEIGHT,START,END of a handoff as a whole-number weight and two UTC ISO timestamps."""
    parts = text.split(",")
    if len(parts) != 3:
        raise Refused("--handoff must have the form WEIGHT,START,END")
    weight_raw, start_raw, end_raw = parts
    if not WHOLE_NUMBER_RE.fullmatch(weight_raw):
        raise Refused(f"--handoff weight must be a whole number, got {weight_raw!r}")
    weight = int(weight_raw)
    start_ms = parse_utc_ms(start_raw)
    end_ms = parse_utc_ms(end_raw)
    if end_ms < start_ms:
        raise Refused(f"--handoff end {end_raw!r} is before start {start_raw!r}")
    return weight, start_ms, end_ms, start_raw, end_raw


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


def _parse_latency_parts(raw: Any, what: str) -> tuple[int, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise Refused(f"{what} has invalid latency {raw!r}")
    match = LATENCY_RE.fullmatch(raw)
    if not match:
        raise Refused(f"{what} has invalid latency {raw!r}")
    return int(match.group("whole")), match.group("frac") or ""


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


def parse_lb_hour_specs(
    specs: Sequence[str],
    *,
    label: str,
    start_ms: int,
    end_ms: int,
    exact_grid: bool = True,
    anchor_start_ms: int | None = None,
) -> list[tuple[int, Path]]:
    """Parse HOUR=FILE arguments and verify contiguous hourly coverage of [start_ms, end_ms)."""
    by_hour: dict[int, Path] = {}
    for raw in specs:
        hour_raw, sep, file_raw = raw.partition("=")
        if not sep or not hour_raw or not file_raw:
            raise Refused(f"{label} argument {raw!r} must have the form HOUR=FILE")
        if not CANONICAL_HOUR_RE.fullmatch(hour_raw):
            raise Refused(f"{label} hour {hour_raw!r} must have the form YYYY-MM-DDTHH:00:00Z")
        hour_ms = parse_utc_ms(hour_raw)
        if hour_ms in by_hour:
            raise Refused(f"{label} repeats hour {hour_raw!r}")
        by_hour[hour_ms] = Path(file_raw)

    if exact_grid:
        expected_hours = [start_ms + k * HOUR_MS for k in range((end_ms - start_ms) // HOUR_MS)]
        expected_set = set(expected_hours)
        seen_set = set(by_hour)
        if seen_set != expected_set:
            missing = sorted(expected_set - seen_set)
            extra = sorted(seen_set - expected_set)
            raise Refused(f"{label} hours do not match the span (missing: {missing}, unexpected: {extra})")
        return [(hour_ms, by_hour[hour_ms]) for hour_ms in expected_hours]

    hours = sorted(by_hour)
    if not hours:
        raise Refused(f"{label} requires at least one HOUR=FILE")
    for prev_h, cur_h in zip(hours, hours[1:], strict=False):
        if cur_h - prev_h != HOUR_MS:
            raise Refused(f"{label} hours are not contiguous between {prev_h} and {cur_h}")
    if anchor_start_ms is not None and hours[0] != anchor_start_ms:
        raise Refused(f"{label} first hour {hours[0]} does not match --start {anchor_start_ms}")
    if hours[0] > start_ms or hours[-1] + HOUR_MS < end_ms:
        raise Refused(
            f"{label} hours [{hours[0]}, {hours[-1] + HOUR_MS}) do not cover overage span [{start_ms}, {end_ms})"
        )
    if hours[0] + HOUR_MS <= start_ms or hours[-1] >= end_ms:
        raise Refused(
            f"{label} includes hours outside overage span [{start_ms}, {end_ms})"
        )
    return [(hour_ms, by_hour[hour_ms]) for hour_ms in hours]


def utc_now_ns() -> int:
    """Return the current UTC time in nanoseconds since the epoch."""
    return time.time_ns()


def read_lb_file(
    raw_path: str | Path,
    *,
    expected_backend: str,
    expected_start_ns: int,
    expected_end_ns: int,
    read_end_ns: int | None = None,
    now_ns: int | None = None,
) -> list[dict[str, Any]]:
    """Read one hourly LB file, require its recorded backend, query interval
    [H - 30s, H + 1h), and fetch time (at least 5 minutes after the earlier of
    the file's end and the read's end, and not later than the current UTC time)
    to match (even when empty), and refuse truncation."""
    path = Path(raw_path)
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(f"cannot read {path}: {exc}") from exc
    data = _loads_strict(content, str(path))
    if not isinstance(data, dict) or set(data.keys()) != LB_FILE_KEYS:
        raise Refused(f"{path} must be a JSON object with keys {sorted(LB_FILE_KEYS)}")
    backend_raw = data["backend"]
    if not isinstance(backend_raw, str) or backend_raw != expected_backend:
        raise Refused(f"{path} recorded backend {backend_raw!r} is not {expected_backend!r}")
    start_raw = data["start"]
    end_raw = data["end"]
    if not isinstance(start_raw, str) or not isinstance(end_raw, str):
        raise Refused(f"{path} start and end must be UTC ISO strings")
    recorded_start_ns = parse_utc_ns(start_raw)
    recorded_end_ns = parse_utc_ns(end_raw)
    if recorded_start_ns != expected_start_ns or recorded_end_ns != expected_end_ns:
        raise Refused(
            f"{path} recorded interval [{start_raw}, {end_raw}) does not match "
            f"the hour's query interval [{expected_start_ns}, {expected_end_ns})"
        )
    fetched_raw = data["fetched"]
    if not isinstance(fetched_raw, str):
        raise Refused(f"{path} fetched must be a UTC ISO string")
    try:
        fetched_ns = parse_utc_ns(fetched_raw)
    except Refused as exc:
        raise Refused(f"{path} fetched is {exc}") from exc
    cutoff_end_ns = expected_end_ns if read_end_ns is None else min(expected_end_ns, read_end_ns)
    if fetched_ns < cutoff_end_ns + FIVE_MINUTES_NS:
        raise Refused(
            f"{path} was fetched at {fetched_raw!r}, earlier than 5 minutes after "
            f"{format_utc_ms(cutoff_end_ns // 1_000_000)!r}"
        )
    effective_now_ns = utc_now_ns() if now_ns is None else now_ns
    if fetched_ns > effective_now_ns:
        raise Refused(
            f"{path} was fetched at {fetched_raw!r}, later than current time "
            f"{format_utc_ms(effective_now_ns // 1_000_000)!r}"
        )
    entries = data["entries"]
    if not isinstance(entries, list):
        raise Refused(f"{path} entries must be a JSON array")
    if len(entries) >= MAX_LOG_ENTRIES:
        raise Refused(f"{path} has {len(entries)} entries, reaching the {MAX_LOG_ENTRIES} read limit")
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise Refused(f"{path} entry {idx} is not a JSON object")
        out.append(entry)
    return out


def read_lb_windows(
    windows: Sequence[tuple[int, Path]],
    *,
    label: str,
    expected_backend: str,
    own_backend_ids: set[str],
    other_backend_ids: set[str],
    selected_ids: set[str],
    span_start_ms: int | None = None,
    span_end_ms: int | None = None,
    now_ns: int | None = None,
) -> list[dict[str, Any]]:
    """Validate each hourly LB file over [H - 30s, H + 1h) and select entries
    whose completion time (start plus latency, or start when untimed) lies in
    [H, H + 1h) and within [span_start_ms, span_end_ms) when given."""
    selected: list[dict[str, Any]] = []
    window_hours = {hour_ms for hour_ms, _ in windows}
    selected_by_hour: dict[int, set[str]] = defaultdict(set)
    expected_by_hour: dict[int, set[str]] = defaultdict(set)
    span_start_ns = span_start_ms * 1_000_000 if span_start_ms is not None else None
    span_end_ns = span_end_ms * 1_000_000 if span_end_ms is not None else None
    effective_now_ns = utc_now_ns() if now_ns is None else now_ns
    for hour_ms, path in windows:
        hour_ns = hour_ms * 1_000_000
        hour_end_ns = hour_ns + HOUR_NS
        query_start_ns = hour_ns - LB_OVERLAP_NS
        entries = read_lb_file(
            path,
            expected_backend=expected_backend,
            expected_start_ns=query_start_ns,
            expected_end_ns=hour_end_ns,
            read_end_ns=span_end_ns,
            now_ns=effective_now_ns,
        )
        file_ids: set[str] = set()

        for idx, entry in enumerate(entries):
            what = f"{label} ({path}) entry {idx}"
            insert_id = entry.get("insertId")
            if not isinstance(insert_id, str) or not insert_id:
                raise Refused(f"{what} is missing insertId")
            if insert_id in file_ids:
                raise Refused(f"duplicate load balancer insertId {insert_id!r} in {path}")
            if insert_id in other_backend_ids:
                raise Refused(f"duplicate load balancer insertId {insert_id!r} across backends")
            file_ids.add(insert_id)
            own_backend_ids.add(insert_id)

            ts_raw = entry.get("timestamp")
            if not isinstance(ts_raw, str):
                raise Refused(f"{what} is missing timestamp")
            ts_ns = parse_utc_ns(ts_raw)
            if ts_ns < query_start_ns or ts_ns >= hour_end_ns:
                raise Refused(f"{what} timestamp {ts_raw!r} is outside [H - 30s, H + 1h)")

            resource = entry.get("resource")
            if not isinstance(resource, dict):
                raise Refused(f"{what} is missing resource")
            if resource.get("type") != "http_load_balancer":
                raise Refused(f"{what} resource type is {resource.get('type')!r}, not 'http_load_balancer'")
            res_labels = resource.get("labels")
            if not isinstance(res_labels, dict):
                raise Refused(f"{what} is missing resource.labels")
            backend = res_labels.get("backend_service_name")
            if backend != expected_backend:
                raise Refused(f"{what} backend {backend!r} is not {expected_backend!r}")

            req = entry.get("httpRequest")
            if not isinstance(req, dict):
                raise Refused(f"{what} httpRequest is not an object")
            url = req.get("requestUrl")
            if not isinstance(url, str) or not SETTLE_URL_RE.fullmatch(url):
                raise Refused(f"{what} requestUrl {url!r} is not the settle route")

            status = req.get("status")
            if status is not None and (type(status) is not int or status < 0):
                raise Refused(f"{what} has invalid status {status!r}")

            payload = entry.get("jsonPayload")
            if payload is not None and not isinstance(payload, dict):
                raise Refused(f"{what} jsonPayload is not an object")
            if isinstance(payload, dict):
                details = payload.get("statusDetails")
                if details is not None and not isinstance(details, str):
                    raise Refused(f"{what} has invalid statusDetails {details!r}")

            severity = entry.get("severity")
            if severity is not None and (not isinstance(severity, str) or severity not in LOG_SEVERITY_RANK):
                raise Refused(f"{what} has invalid severity {severity!r}")

            lat_parts = _parse_latency_parts(req.get("latency"), what)
            if lat_parts is None:
                comp_scaled = ts_ns
                mult = 1
            else:
                whole_s, frac_s = lat_parts
                scale = max(9, len(frac_s))
                mult = 10 ** (scale - 9)
                lat_scaled = whole_s * (10**scale) + int(frac_s.ljust(scale, "0"))
                comp_scaled = ts_ns * mult + lat_scaled

            lo_bound = hour_ns * mult
            hi_bound = hour_end_ns * mult
            if lo_bound <= comp_scaled < hi_bound:
                if insert_id in selected_ids:
                    raise Refused(f"duplicate load balancer insertId {insert_id!r}")
                selected_ids.add(insert_id)
                selected_by_hour[hour_ms].add(insert_id)
                in_span = (
                    (span_start_ns is None or comp_scaled >= span_start_ns * mult)
                    and (span_end_ns is None or comp_scaled < span_end_ns * mult)
                )
                if in_span:
                    selected.append(entry)
            elif comp_scaled < lo_bound and (hour_ms - HOUR_MS) in window_hours:
                if comp_scaled >= (hour_ns - HOUR_NS) * mult:
                    expected_by_hour[hour_ms - HOUR_MS].add(insert_id)
            elif comp_scaled >= hi_bound and (hour_ms + HOUR_MS) in window_hours:
                if comp_scaled < (hour_end_ns + HOUR_NS) * mult:
                    expected_by_hour[hour_ms + HOUR_MS].add(insert_id)

    for target_hour, expected_ids in expected_by_hour.items():
        missing = sorted(expected_ids - selected_by_hour[target_hour])
        if missing:
            raise Refused(f"{label} hour {target_hour} is missing overlap entries seen in an adjacent hour: {missing}")

    return selected


def summarize_lb(entries: Sequence[dict[str, Any]]) -> LBSummary:
    """Classify unsampled load balancer entries (not backend-sent or WARNING and above)."""
    failed_counts: Counter[tuple[int, str | None]] = Counter()
    unanswered_counts: Counter[str | None] = Counter()
    bad_details_counts: Counter[tuple[int | None, str | None]] = Counter()
    throttled = 0
    rejected = 0
    cut = 0
    slow = 0
    untimed = 0
    odd = 0

    for idx, entry in enumerate(entries):
        what = f"load balancer entry {idx}"
        req = entry.get("httpRequest")
        if req is None:
            req = {}
        elif not isinstance(req, dict):
            raise Refused(f"{what} httpRequest is not an object")

        payload = entry.get("jsonPayload")
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            raise Refused(f"{what} jsonPayload is not an object")

        status = req.get("status")
        if status is not None and (type(status) is not int or status < 0):
            raise Refused(f"{what} has invalid status {status!r}")

        lat_parts = _parse_latency_parts(req.get("latency"), what)
        is_slow = lat_parts is not None and lat_parts[0] >= 1

        details = payload.get("statusDetails")
        if details is not None and not isinstance(details, str):
            raise Refused(f"{what} has invalid statusDetails {details!r}")

        severity = entry.get("severity")
        if severity is not None and (not isinstance(severity, str) or severity not in LOG_SEVERITY_RANK):
            raise Refused(f"{what} has invalid severity {severity!r}")
        is_warning_or_above = severity is not None and LOG_SEVERITY_RANK[severity] >= WARNING_SEVERITY_RANK
        backend_sent = details == BACKEND_SENT

        if is_slow:
            slow += 1

        # infra/logging_sampling.tf samples backend-sent entries below WARNING.
        # Read the load balancer log only for entries the backend did not send
        # and entries at WARNING or above; edge answer statuses come whole from
        # the edge's own pass totals.
        if backend_sent and not is_warning_or_above:
            continue

        is_disconnect = _is_client_disconnect(details)
        if not is_disconnect and not backend_sent:
            bad_details_counts[(status, details)] += 1

        if status is None:
            unanswered_counts[details] += 1
        elif status >= 500:
            failed_counts[(status, details)] += 1
        elif status == 429:
            throttled += 1
        elif status >= 400:
            rejected += 1
        else:
            if not backend_sent:
                cut += 1
            if status not in (200, 202):
                odd += 1

        if lat_parts is None:
            untimed += 1

    failed = [
        {"status": s, "details": d, "n": n}
        for (s, d), n in sorted(
            failed_counts.items(),
            key=lambda item: (item[0][0], item[0][1] is not None, item[0][1] or ""),
        )
    ]
    unanswered = [
        {"details": d, "n": n}
        for d, n in sorted(unanswered_counts.items(), key=lambda item: (item[0] is not None, item[0] or ""))
    ]
    bad_details = [
        {"status": s, "details": d, "n": n}
        for (s, d), n in sorted(
            bad_details_counts.items(),
            key=lambda item: (item[0][0] is not None, item[0][0] or -1, item[0][1] is not None, item[0][1] or ""),
        )
    ]

    return LBSummary(
        failed=failed,
        throttled=throttled,
        rejected=rejected,
        cut=cut,
        slow=slow,
        untimed=untimed,
        unanswered=unanswered,
        odd=odd,
        bad_details=bad_details,
    )


def _is_start_line(line: PassLine) -> bool:
    return (
        not line.last
        and line.passes == 0
        and line.aborted == 0
        and (line.cut is None or line.cut == 0)
        and line.at_ms >= line.started_ms
        and line.at_ms - line.started_ms <= START_LINE_WINDOW_MS
    )


def _parse_pass_line(node: str, match: re.Match[str]) -> PassLine:
    process = match.group("process")
    started_ms = int(match.group("started_ms"))
    last = match.group("last") == "1"
    at_ms = int(match.group("at_ms"))
    if at_ms < started_ms:
        raise Refused(f"process {process} pass total has at_ms {at_ms} before started_ms {started_ms}")
    totals = _loads_strict(match.group("totals"), f"process {process} pass totals")
    if not isinstance(totals, dict):
        raise Refused(f"process {process} pass totals must be a JSON object")
    keys = set(totals.keys())
    if keys not in (PASS_TOTAL_KEYS_WITH_CUT, PASS_TOTAL_KEYS_NO_CUT):
        raise Refused(
            f"process {process} pass totals must have keys {sorted(PASS_TOTAL_KEYS_WITH_CUT)} "
            f"or {sorted(PASS_TOTAL_KEYS_NO_CUT)}"
        )
    passes = _non_neg_int(totals["passes"], f"process {process} passes")
    aborted = _non_neg_int(totals["aborted"], f"process {process} aborted")
    if aborted > passes:
        raise Refused(f"process {process} aborted {aborted} exceeds passes {passes}")
    cut: int | None = None
    if "cut" in totals:
        cut = _non_neg_int(totals["cut"], f"process {process} cut")
        if cut > passes:
            raise Refused(f"process {process} cut {cut} exceeds passes {passes}")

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
        cut=cut,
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
    # Each arrived settle ends once under one mutually exclusive end word
    # (including differs), and WaitSettles waits for every inflight settle
    # before flush(true) writes last=1.
    ended = sum(v for k, v in totals.items() if k != "arrived")
    if ended > arrived:
        raise Refused(f"process {process} settle totals has {ended} ended, more than {arrived} arrived")
    if last and ended != arrived:
        raise Refused(f"process {process} final settle total has {ended} ended for {arrived} arrived")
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
    ordered = sorted(lines, key=lambda ln: (ln.at_ms, ln.last, ln.passes, ln.aborted, ln.cut or 0))
    last_count = sum(1 for ln in ordered if ln.last)
    if last_count > 1:
        raise Refused(f"process {process} wrote last=1 more than once")
    if last_count == 1 and not ordered[-1].last:
        raise Refused(f"process {process} wrote a line after last=1")
    for prev, cur in zip(ordered, ordered[1:], strict=False):
        if cur.passes < prev.passes or cur.aborted < prev.aborted:
            raise Refused(f"process {process} pass totals decreased at {cur.at_ms}")
        d_passes = cur.passes - prev.passes
        d_aborted = cur.aborted - prev.aborted
        if d_aborted > d_passes:
            raise Refused(
                f"process {process} aborted rose by {d_aborted}, more than passes rise {d_passes} at {cur.at_ms}"
            )
        if prev.cut is not None and cur.cut is not None:
            if cur.cut < prev.cut:
                raise Refused(f"process {process} cut decreased at {cur.at_ms}")
            d_cut = cur.cut - prev.cut
            if d_cut > d_passes:
                raise Refused(
                    f"process {process} cut rose by {d_cut}, more than passes rise {d_passes} at {cur.at_ms}"
                )
        for bucket in ADDED_BUCKETS:
            if cur.added[bucket] < prev.added[bucket]:
                raise Refused(f"process {process} added.{bucket} decreased at {cur.at_ms}")
        for code, count in prev.status.items():
            if cur.status.get(code, 0) < count:
                raise Refused(f"process {process} status.{code} decreased at {cur.at_ms}")
        for code, count in cur.status.items():
            d_status = count - prev.status.get(code, 0)
            if d_status > d_passes:
                raise Refused(
                    f"process {process} status.{code} rose by {d_status}, more than passes rise {d_passes} at {cur.at_ms}"
                )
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


def _validate_cross_stream(
    proc: str,
    plines: list[PassLine],
    slines: list[SettleLine],
    *,
    start_ms: int,
    end_ms: int,
) -> None:
    """Hold the cross-stream invariants guaranteed by service.go shutdown order:
    WaitSettles flushes settles total (last=1) after periodic workers stop and
    before FlushPasses flushes settle pass total (last=1)."""
    pnode = plines[0].node
    pstart = plines[0].started_ms
    if slines[0].node != pnode:
        raise Refused(f"process {proc} reports node {slines[0].node!r} in settle totals and {pnode!r} in pass totals")
    for sln in slines:
        if sln.started_ms is not None and sln.started_ms != pstart:
            raise Refused(f"process {proc} started_ms differs between settle totals and pass totals")
        if sln.at_ms < pstart:
            raise Refused(f"process {proc} settle total at_ms {sln.at_ms} is before started_ms {pstart}")

    p_last = plines[-1] if plines[-1].last else None
    s_last = slines[-1] if slines[-1].last else None
    if p_last is not None:
        if slines[-1].at_ms > p_last.at_ms:
            raise Refused(
                f"process {proc} settle total at_ms {slines[-1].at_ms} is after final pass total at_ms {p_last.at_ms}"
            )
        if s_last is None and p_last.at_ms >= start_ms:
            raise Refused(f"process {proc} wrote final pass total without final settle total")
    if s_last is not None:
        for pln in plines:
            if not pln.last and pln.at_ms > s_last.at_ms:
                raise Refused(
                    f"process {proc} wrote non-final pass total at {pln.at_ms} after final settle total at {s_last.at_ms}"
                )
        if p_last is None and s_last.at_ms < end_ms:
            raise Refused(f"process {proc} wrote final settle total before E without final pass total")


def _select_wide_pass_bounds(
    proc: str,
    lines: list[PassLine],
    *,
    started_ms: int,
    start_ms: int,
    end_ms: int,
    end_label: str = "E",
) -> tuple[PassLine | None, PassLine]:
    """Select the wide baseline (None means zero) and close line for a process."""
    last_line = lines[-1] if lines[-1].last else None

    if started_ms >= start_ms:
        base: PassLine | None = None
    else:
        before_s = [ln for ln in lines if ln.at_ms < start_ms]
        if before_s:
            base = before_s[-1]
        elif _is_start_line(lines[0]):
            base = None
        else:
            raise Refused(f"process {proc} has no pass-total wide baseline strictly before S")

    close_after = next((ln for ln in lines if ln.at_ms >= end_ms), None)
    if close_after is not None and close_after.at_ms < end_ms + TWO_MINUTES_MS:
        close = close_after
    elif last_line is not None and last_line.at_ms < end_ms:
        close = last_line
    else:
        raise Refused(
            f"process {proc} has no pass-total close line before {end_label} + 2 minutes "
            f"and no last=1 before {end_label}"
        )

    return base, close


def _select_narrow_bounds(
    proc: str,
    kind: str,
    lines: Sequence[PassLine | SettleLine],
    *,
    started_ms: int,
    start_ms: int,
    end_ms: int,
    end_label: str = "E",
) -> tuple[int | None, int | None]:
    """Select narrow baseline and close indices into lines (None means zero)."""
    last_idx = len(lines) - 1 if lines[-1].last else None

    if started_ms >= start_ms:
        base_idx: int | None = None
    else:
        base_idx = next((i for i, ln in enumerate(lines) if ln.at_ms >= start_ms), None)
        if base_idx is None or lines[base_idx].at_ms >= start_ms + TWO_MINUTES_MS:
            raise Refused(f"process {proc} has no {kind} narrow baseline before S + 2 minutes")

    close_before_idx = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].at_ms < end_ms), None)
    if close_before_idx is not None and lines[close_before_idx].at_ms > end_ms - TWO_MINUTES_MS:
        close_idx: int | None = close_before_idx
    elif last_idx is not None and lines[last_idx].at_ms < end_ms:
        close_idx = last_idx
    elif close_before_idx is None and started_ms > end_ms - TWO_MINUTES_MS:
        # A process started within two minutes before the end may not write its
        # first line until after the end, so zero events are surely in the span.
        close_idx = None
    else:
        raise Refused(
            f"process {proc} has no {kind} narrow close line within 2 minutes before {end_label} "
            f"and no last=1 before {end_label}"
        )

    return base_idx, close_idx


def _sum_pass_totals(
    active_procs: Sequence[str],
    pass_by_proc: dict[str, list[PassLine]],
    *,
    has_cut: bool,
    start_ms: int,
    end_ms: int,
    narrow_start_ms: int,
    narrow_end_ms: int,
    end_label: str = "E",
    narrow_end_label: str | None = None,
) -> SpanTotals:
    """Sum wide [start_ms, end_ms) and narrow [narrow_start_ms, narrow_end_ms) pass deltas."""
    n_end_label = end_label if narrow_end_label is None else narrow_end_label
    total_passes = 0
    total_narrow_passes = 0
    total_aborted = 0
    total_cut = 0
    total_added = {bucket: 0 for bucket in ADDED_BUCKETS}
    total_narrow_added = {bucket: 0 for bucket in ADDED_BUCKETS}
    total_status: Counter[str] = Counter()

    for proc in active_procs:
        lines = pass_by_proc[proc]
        started_ms = lines[0].started_ms
        last_line = lines[-1] if lines[-1].last else None

        wide_base, wide_close = _select_wide_pass_bounds(
            proc,
            lines,
            started_ms=started_ms,
            start_ms=start_ms,
            end_ms=end_ms,
            end_label=end_label,
        )
        # Skip narrow bounds for processes whose whole life lies outside
        # [narrow_start_ms, narrow_end_ms), or when the narrow span is empty.
        if (
            narrow_start_ms < narrow_end_ms
            and started_ms < narrow_end_ms
            and (last_line is None or last_line.at_ms >= narrow_start_ms)
        ):
            narrow_base_idx, narrow_close_idx = _select_narrow_bounds(
                proc,
                "pass-total",
                lines,
                started_ms=started_ms,
                start_ms=narrow_start_ms,
                end_ms=narrow_end_ms,
                end_label=n_end_label,
            )
        else:
            narrow_base_idx, narrow_close_idx = None, None

        base_passes = wide_base.passes if wide_base is not None else 0
        base_aborted = wide_base.aborted if wide_base is not None else 0
        base_added = wide_base.added if wide_base is not None else {bucket: 0 for bucket in ADDED_BUCKETS}
        base_status = wide_base.status if wide_base is not None else {}

        total_passes += wide_close.passes - base_passes
        total_aborted += wide_close.aborted - base_aborted
        if has_cut:
            assert wide_close.cut is not None
            base_cut = wide_base.cut if wide_base is not None else 0
            assert base_cut is not None
            total_cut += wide_close.cut - base_cut
        for bucket in ADDED_BUCKETS:
            total_added[bucket] += wide_close.added[bucket] - base_added[bucket]
        for code in set(wide_close.status) | set(base_status):
            delta = wide_close.status.get(code, 0) - base_status.get(code, 0)
            if delta > 0:
                total_status[code] += delta

        if narrow_close_idx is not None and (narrow_base_idx is None or narrow_close_idx > narrow_base_idx):
            nclose = lines[narrow_close_idx]
            nbase_passes = lines[narrow_base_idx].passes if narrow_base_idx is not None else 0
            nbase_added = (
                lines[narrow_base_idx].added
                if narrow_base_idx is not None
                else {bucket: 0 for bucket in ADDED_BUCKETS}
            )
            total_narrow_passes += nclose.passes - nbase_passes
            for bucket in ADDED_BUCKETS:
                total_narrow_added[bucket] += nclose.added[bucket] - nbase_added[bucket]

    over_25ms = sum(total_added[b] for b in OVER_25MS_BUCKETS)
    over_100ms = sum(total_added[b] for b in OVER_100MS_BUCKETS)
    over_250ms = sum(total_added[b] for b in OVER_250MS_BUCKETS)
    over_1s = total_added["gt_1s"]

    narrow_over_25ms = sum(total_narrow_added[b] for b in OVER_25MS_BUCKETS)
    narrow_over_100ms = sum(total_narrow_added[b] for b in OVER_100MS_BUCKETS)
    narrow_over_250ms = sum(total_narrow_added[b] for b in OVER_250MS_BUCKETS)
    narrow_over_1s = total_narrow_added["gt_1s"]

    return SpanTotals(
        processes=len(active_procs),
        passes=total_passes,
        narrow_passes=total_narrow_passes,
        aborted=total_aborted,
        cut=total_cut if has_cut else None,
        added=total_added,
        narrow_added=total_narrow_added,
        status=dict(sorted(total_status.items())),
        over_25ms=over_25ms,
        over_100ms=over_100ms,
        over_250ms=over_250ms,
        over_1s=over_1s,
        narrow_over_25ms=narrow_over_25ms,
        narrow_over_100ms=narrow_over_100ms,
        narrow_over_250ms=narrow_over_250ms,
        narrow_over_1s=narrow_over_1s,
    )


def _parse_journal_envelope(
    entries: Sequence[dict[str, Any]],
    *,
    label: str,
    min_ts_ns: int,
    max_ts_ns: int,
    allowed_nodes: set[str],
) -> list[tuple[str, int, str, str, str, dict[str, Any]]]:
    """Validate insertId, timestamp bounds, node label, and MESSAGE on journal entries."""
    seen_ids: set[str] = set()
    parsed: list[tuple[str, int, str, str, str, dict[str, Any]]] = []
    for idx, entry in enumerate(entries):
        insert_id = entry.get("insertId")
        if not isinstance(insert_id, str) or not insert_id:
            raise Refused(f"{label} entry {idx} is missing insertId")
        if insert_id in seen_ids:
            raise Refused(f"duplicate {label} insertId {insert_id!r}")
        seen_ids.add(insert_id)

        ts_raw = entry.get("timestamp")
        if not isinstance(ts_raw, str):
            raise Refused(f"{label} entry {idx} is missing timestamp")
        ts_ns = parse_utc_ns(ts_raw)
        if ts_ns < min_ts_ns or ts_ns > max_ts_ns:
            raise Refused(f"{label} entry {idx} timestamp {ts_raw!r} is outside allowed span")

        labels = entry.get("labels")
        if not isinstance(labels, dict):
            raise Refused(f"{label} entry {idx} is missing labels")
        node = labels.get("compute.googleapis.com/resource_name")
        if not isinstance(node, str) or not node:
            raise Refused(f"{label} entry {idx} is missing compute.googleapis.com/resource_name")
        if node not in allowed_nodes:
            raise Refused(f"{label} entry {idx} node {node!r} is not in --nodes")

        payload = entry.get("jsonPayload")
        if not isinstance(payload, dict):
            raise Refused(f"{label} entry {idx} is missing jsonPayload")
        message = payload.get("MESSAGE")
        if not isinstance(message, str):
            raise Refused(f"{label} entry {idx} is missing jsonPayload.MESSAGE")
        parsed.append((insert_id, ts_ns, ts_raw, node, message.rstrip("\r\n"), payload))
    return parsed


def _process_overlaps_span(
    proc: str,
    pass_by_proc: dict[str, list[PassLine]],
    settle_by_proc: dict[str, list[SettleLine]],
    *,
    start_ms: int,
    end_ms: int,
) -> bool:
    """Return True when a process's whole life in the read overlaps [S, E).

    Comparing whole lives (from start to last=1 across both streams) ensures
    that a clean stop whose settles last=1 and pass last=1 straddle S or E
    is treated as one process in both streams rather than a mismatch.
    """
    plines = pass_by_proc.get(proc)
    slines = settle_by_proc.get(proc)
    known_start = (
        plines[0].started_ms
        if plines is not None
        else next((ln.started_ms for ln in slines if ln.started_ms is not None), None)
        if slines is not None
        else None
    )
    if known_start is not None and known_start >= end_ms:
        return False

    p_last = plines[-1].at_ms if (plines is not None and plines[-1].last) else None
    s_last = slines[-1].at_ms if (slines is not None and slines[-1].last) else None
    if plines is not None and slines is not None:
        if p_last is not None and s_last is not None:
            life_end: int | None = max(p_last, s_last)
        elif p_last is not None and p_last < start_ms:
            life_end = p_last
        else:
            life_end = None
    elif plines is not None:
        life_end = p_last
    else:
        life_end = s_last

    return life_end is None or life_end >= start_ms


def _settle_differs_baseline(
    proc: str,
    slines: Sequence[SettleLine],
    *,
    started_ms: int,
    start_ms: int,
    label: str,
) -> int:
    """Return the pre-S differs count (strictly before S, or 0 for new processes)."""
    if started_ms >= start_ms:
        return 0
    before_s = [ln for ln in slines if ln.at_ms < start_ms]
    if before_s:
        return before_s[-1].totals.get("differs", 0)
    if started_ms > start_ms - TWO_MINUTES_MS:
        return 0
    raise Refused(f"process {proc} has no {label} baseline strictly before S")


def _process_replaced_in_tail(
    proc: str,
    node: str,
    last_at_ms: int,
    *,
    end_ms: int,
    pass_by_proc: dict[str, list[PassLine]],
    settle_by_proc: dict[str, list[SettleLine]],
    systemd_start_ns_by_node: dict[str, list[int]] | None = None,
) -> bool:
    """Return True when another process or systemd start appears on node after
    proc's last logged line, showing proc ended without last=1 in the tail."""
    last_ns = last_at_ms * 1_000_000
    end_ns = end_ms * 1_000_000
    if systemd_start_ns_by_node is not None:
        if any(ts_ns >= end_ns and ts_ns > last_ns for ts_ns in systemd_start_ns_by_node.get(node, ())):
            return True
    for other_proc, plines in pass_by_proc.items():
        if (
            other_proc != proc
            and plines[0].node == node
            and plines[0].started_ms >= end_ms
            and plines[0].started_ms > last_at_ms
        ):
            return True
    for other_proc, slines in settle_by_proc.items():
        if (
            other_proc != proc
            and slines[0].node == node
            and slines[-1].at_ms >= end_ms
            and slines[-1].at_ms > last_at_ms
        ):
            return True
    return False


def _select_compare_close_line(
    proc: str,
    slines: Sequence[SettleLine],
    *,
    end_ms: int,
    label: str,
    closing: bool = False,
    replaced_in_tail: bool = False,
) -> SettleLine:
    """Return the first settles total at or after E + 5 minutes, or last=1."""
    close_cutoff_ms = end_ms + FIVE_MINUTES_MS
    last_line = slines[-1] if slines[-1].last else None
    after_5m = next((ln for ln in slines if ln.at_ms >= close_cutoff_ms), None)
    if after_5m is not None:
        return after_5m
    if last_line is not None:
        return last_line
    recovery = (
        "recover as an in-span restart: restart the step from a fresh --start pool "
        "at the first hour boundary at least five minutes after the last start"
    )
    if closing and replaced_in_tail:
        raise Refused(
            f"process {proc} on node {slines[0].node} has no {label} close line at or after "
            f"E + 5 minutes and no last=1; {proc} ended in the closing tail without last=1 "
            f"before writing its comparison close, so this closing read can never complete "
            f"({recovery})"
        )
    if closing:
        raise Refused(
            f"process {proc} has no {label} close line at or after E + 5 minutes and no last=1 "
            f"(if {proc} ended in the closing tail without last=1 before writing its comparison "
            f"close, this closing read can never complete; {recovery})"
        )
    raise Refused(
        f"process {proc} has no {label} close line at or after E + 5 minutes and no last=1"
    )


def _intervening_process(
    node_lines: Sequence[tuple[int, str]],
    *,
    after_ns: int,
    at_or_before_ns: int,
    exclude_proc: str,
) -> str | None:
    """Return another process on the node that logged a pass or settle line
    strictly after after_ns and at or before at_or_before_ns."""
    for line_ns, other_proc in node_lines:
        if other_proc != exclude_proc and after_ns < line_ns <= at_or_before_ns:
            return other_proc
    return None


def _read_way_back_ms(raw_path: str) -> tuple[int, str, Path] | None:
    """Read the way-back confirmation time W0 from PATH when it exists."""
    if not raw_path:
        raise Refused("--way-back path must not be empty")
    if not os.path.lexists(raw_path):
        return None
    wb_path = Path(raw_path)
    try:
        wb_content = wb_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(f"cannot read --way-back {wb_path}: {exc}") from exc
    w0_raw = wb_content.rstrip("\r\n")
    try:
        w0_ms = parse_utc_ms(w0_raw)
    except Refused as exc:
        raise Refused(f"--way-back {wb_path} is {exc}") from exc
    return w0_ms, w0_raw, wb_path


def read_restart_journal(
    entries: Sequence[dict[str, Any]],
    *,
    start_ms: int,
    nodes: Sequence[str],
    release: str,
    restart_journal_start_ms: int | None = None,
    min_restart_ms: int | None = None,
    ramp_min_restart_ms: int | None = None,
) -> dict[str, list[tuple[int, bool]]]:
    """Require at least one systemd start line for --nodes naming release in
    (S - 65m, S - 5m], at or after ramp_min_restart_ms when given, and at or
    after min_restart_ms when given. Return each listed node's systemd start
    timestamps (in ns) in that window, each with whether it names release: a
    process's start is the latest before it, whichever release that names.

    The read itself must begin at or before S - RESTART_JOURNAL_LOOKBACK_MS
    (S - 69m); any entry strictly before restart_journal_start_ms is refused as
    malformed. Entries between restart_journal_start_ms and S - 65m, or after
    S - 5m, are ignored for qualification; any entry on a node not in --nodes or
    that is not systemd's Started fastpath.service line (with UNIT
    fastpath.service and SYSLOG_IDENTIFIER systemd) is refused. Valid systemd
    start lines naming another release, or no release, do not count.
    """
    allowed_nodes = set(nodes)
    expected_release_msg = _systemd_start_message(release)
    start_ns = start_ms * 1_000_000
    max_rj_start_ms = start_ms - RESTART_JOURNAL_LOOKBACK_MS
    eff_rj_start_ms = max_rj_start_ms if restart_journal_start_ms is None else restart_journal_start_ms
    if eff_rj_start_ms > max_rj_start_ms:
        raise Refused(
            f"--restart-journal-start {format_utc_ms(eff_rj_start_ms)!r} is later than required start "
            f"{format_utc_ms(max_rj_start_ms)!r}"
        )
    rj_start_ns = eff_rj_start_ms * 1_000_000
    window_start_ns = start_ns - SIXTY_FIVE_MINUTES_NS
    window_end_ns = start_ns - FIVE_MINUTES_NS
    min_restart_ns = min_restart_ms * 1_000_000 if min_restart_ms is not None else None
    ramp_min_restart_ns = ramp_min_restart_ms * 1_000_000 if ramp_min_restart_ms is not None else None
    seen_ids: set[str] = set()
    starts_by_node: dict[str, list[tuple[int, bool]]] = defaultdict(list)
    in_window_any = 0
    in_window = 0
    in_ramp = 0
    qualifying = 0

    for idx, entry in enumerate(entries):
        insert_id = entry.get("insertId")
        if not isinstance(insert_id, str) or not insert_id:
            raise Refused(f"restart journal entry {idx} is missing insertId")
        if insert_id in seen_ids:
            raise Refused(f"duplicate restart journal insertId {insert_id!r}")
        seen_ids.add(insert_id)

        ts_raw = entry.get("timestamp")
        if not isinstance(ts_raw, str):
            raise Refused(f"restart journal entry {idx} is missing timestamp")
        ts_ns = parse_utc_ns(ts_raw)

        labels = entry.get("labels")
        if not isinstance(labels, dict):
            raise Refused(f"restart journal entry {idx} is missing labels")
        node = labels.get("compute.googleapis.com/resource_name")
        if not isinstance(node, str) or not node:
            raise Refused(f"restart journal entry {idx} is missing compute.googleapis.com/resource_name")
        if node not in allowed_nodes:
            raise Refused(f"restart journal entry {idx} node {node!r} is not in --nodes")

        payload = entry.get("jsonPayload")
        if not isinstance(payload, dict):
            raise Refused(f"restart journal entry {idx} is missing jsonPayload")
        message = payload.get("MESSAGE")
        if not isinstance(message, str):
            raise Refused(f"restart journal entry {idx} is missing jsonPayload.MESSAGE")
        text = message.rstrip("\r\n")
        if not _is_systemd_start(text, payload, require_fields=True):
            raise Refused(
                f"restart journal entry {idx} is not a systemd Started fastpath.service line "
                f"(UNIT={payload.get('UNIT')!r}, SYSLOG_IDENTIFIER={payload.get('SYSLOG_IDENTIFIER')!r}): {text!r}"
            )
        if ts_ns < rj_start_ns:
            raise Refused(
                f"restart journal entry {idx} timestamp {ts_raw!r} is before "
                f"--restart-journal-start {format_utc_ms(eff_rj_start_ms)!r}"
            )

        if window_start_ns < ts_ns <= window_end_ns:
            in_window_any += 1
            names_release = text == expected_release_msg
            starts_by_node[node].append((ts_ns, names_release))
            if names_release:
                in_window += 1
                if ramp_min_restart_ns is None or ts_ns >= ramp_min_restart_ns:
                    in_ramp += 1
                    if min_restart_ns is None or ts_ns >= min_restart_ns:
                        qualifying += 1

    if qualifying == 0:
        w_lo = format_utc_ms(start_ms - SIXTY_FIVE_MINUTES_MS)
        w_hi = format_utc_ms(start_ms - FIVE_MINUTES_MS)
        if in_window > 0:
            if ramp_min_restart_ms is not None and in_ramp == 0:
                raise Refused(
                    f"restart journal Started fastpath.service entries for --nodes naming --release {release!r} in "
                    f"({w_lo}, {w_hi}] are earlier than --ramp apply end plus 5 minutes "
                    f"({format_utc_ms(ramp_min_restart_ms)})"
                )
            if min_restart_ms is not None:
                raise Refused(
                    f"restart journal Started fastpath.service entries for --nodes naming --release {release!r} in "
                    f"({w_lo}, {w_hi}] are earlier than handoff apply end plus 5 minutes "
                    f"({format_utc_ms(min_restart_ms)})"
                )
        if in_window_any > 0:
            raise Refused(
                "restart journal Started fastpath.service entries for --nodes in "
                f"({w_lo}, {w_hi}] do not name --release {release!r}"
            )
        if min_restart_ms is not None and ramp_min_restart_ms is not None:
            raise Refused(
                f"restart journal has no Started fastpath.service entry for --nodes naming --release {release!r} in "
                f"({w_lo}, {w_hi}] at or after --ramp apply end plus 5 minutes "
                f"({format_utc_ms(ramp_min_restart_ms)}) and handoff apply end plus 5 minutes "
                f"({format_utc_ms(min_restart_ms)})"
            )
        if ramp_min_restart_ms is not None:
            raise Refused(
                f"restart journal has no Started fastpath.service entry for --nodes naming --release {release!r} in "
                f"({w_lo}, {w_hi}] at or after --ramp apply end plus 5 minutes "
                f"({format_utc_ms(ramp_min_restart_ms)})"
            )
        if min_restart_ms is not None:
            raise Refused(
                f"restart journal has no Started fastpath.service entry for --nodes naming --release {release!r} in "
                f"({w_lo}, {w_hi}] at or after handoff apply end plus 5 minutes "
                f"({format_utc_ms(min_restart_ms)})"
            )
        raise Refused(
            f"restart journal has no Started fastpath.service entry for --nodes naming --release {release!r} in "
            f"({w_lo}, {w_hi}]"
        )
    return {node: sorted(starts) for node, starts in starts_by_node.items()}


def read_journal(
    entries: Sequence[dict[str, Any]],
    *,
    start_ms: int,
    end_ms: int,
    nodes: Sequence[str],
    journal_start_ms: int | None = None,
    narrow_start_ms: int | None = None,
    narrow_end_ms: int | None = None,
    require_compare_close: bool = False,
    closing: bool = False,
    reject_pre_start_restarts: bool = False,
    reject_pool_restarts: bool = False,
    restart_systemd_starts: dict[str, list[tuple[int, bool]]] | None = None,
    release: str | None = None,
) -> tuple[
    SpanTotals,
    dict[str, list[PassLine]],
    dict[str, list[SettleLine]],
    dict[str, int],
    JournalDiffers,
    dict[str, list[int]],
]:
    """Validate journal totals, check node coverage, systemd starts, and start
    lines, and sum wide and narrow span deltas."""
    allowed_nodes = set(nodes)
    n_start_ms = start_ms if narrow_start_ms is None else narrow_start_ms
    n_end_ms = end_ms if narrow_end_ms is None else narrow_end_ms
    start_ns = start_ms * 1_000_000
    max_j_start_ms = start_ms - JOURNAL_LOOKBACK_MS
    eff_j_start_ms = max_j_start_ms if journal_start_ms is None else journal_start_ms
    if eff_j_start_ms > max_j_start_ms:
        raise Refused(
            f"--journal-start {format_utc_ms(eff_j_start_ms)!r} is later than required start "
            f"{format_utc_ms(max_j_start_ms)!r}"
        )
    min_ts_ns = eff_j_start_ms * 1_000_000
    pre_start_floor_ns = start_ns - FIVE_MINUTES_NS
    tail_ns = SEVEN_MINUTES_NS if require_compare_close else THREE_MINUTES_NS
    tail_ms = SEVEN_MINUTES_MS if require_compare_close else THREE_MINUTES_MS
    max_ts_ns = end_ms * 1_000_000 + tail_ns
    pass_raw: dict[str, list[PassLine]] = defaultdict(list)
    settle_raw: dict[str, list[SettleLine]] = defaultdict(list)
    systemd_starts: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    differs_ids: set[str] = set()

    for idx, (insert_id, ts_ns, ts_raw, node, text, payload) in enumerate(
        _parse_journal_envelope(
            entries,
            label="journal",
            min_ts_ns=min_ts_ns,
            max_ts_ns=max_ts_ns,
            allowed_nodes=allowed_nodes,
        )
    ):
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

        if _is_systemd_start(text, payload, require_fields=False):
            systemd_starts[node].append((ts_ns, ts_raw, text))
            continue

        if SETTLE_DIFFERS_RE.search(text):
            if ts_ns >= start_ns:
                differs_ids.add(insert_id)
            continue

        raise Refused(
            f"journal entry {idx} does not parse as a settle total, pass total, "
            f"systemd start, or settle_differs line: {text!r}"
        )

    if reject_pre_start_restarts:
        for node in nodes:
            for ts_ns, ts_raw, _ in sorted(systemd_starts.get(node, ())):
                if pre_start_floor_ns < ts_ns < start_ns:
                    raise Refused(
                        f"node {node} has a fastpath.service systemd start at {ts_raw!r} "
                        f"between --start minus 5 minutes and --start ({format_utc_ms(start_ms)!r})"
                    )

    cut_flags = {ln.cut is not None for lines in pass_raw.values() for ln in lines}
    if len(cut_flags) > 1:
        raise Refused("journal mixes pass totals with and without cut")
    has_cut = cut_flags == {True}

    pass_by_proc = {p: _validate_pass_series(p, lines) for p, lines in pass_raw.items()}
    settle_by_proc = {p: _validate_settle_series(p, lines) for p, lines in settle_raw.items()}

    # Every process starting within the journal read window must write its
    # all-zero start line within 5 seconds of started_ms.
    start_line_floor_ms = start_ms - FIVE_MINUTES_MS
    for proc, lines in sorted(pass_by_proc.items()):
        if lines[0].started_ms >= start_line_floor_ms and not _is_start_line(lines[0]):
            raise Refused(f"process {proc} is missing its start line within 5 seconds of started_ms")

    # Match systemd's "Started fastpath.service" lines per node against
    # processes starting within the journal read window, within
    # SYSTEMD_START_WINDOW_MS (whole start bound).
    expected_release_msg = _systemd_start_message(release) if release is not None else None
    read_end_ms = end_ms + tail_ms
    matched_sys_ns_by_proc: dict[str, int] = {}
    for node in nodes:
        sys_entries = sorted(
            (ts_ns, ts_ns // 1_000_000, text) for ts_ns, _, text in systemd_starts.get(node, ())
        )
        sys_starts = [ms for _, ms, _ in sys_entries]
        node_lines = sorted(
            [
                (ln.at_ms * 1_000_000, p)
                for p, lines in pass_by_proc.items()
                if lines[0].node == node
                for ln in lines
            ]
            + [
                (sln.at_ms * 1_000_000, p)
                for p, slines in settle_by_proc.items()
                if slines[0].node == node
                for sln in slines
            ]
        )
        proc_starts = sorted(
            (lines[0].started_ms, proc)
            for proc, lines in pass_by_proc.items()
            if lines[0].node == node and lines[0].started_ms >= start_line_floor_ms
        )
        # A leading process started less than SYSTEMD_START_WINDOW_MS after the
        # read begins may have its systemd line before the read, where it
        # cannot be seen, provided no systemd line in the read precedes it.
        # On a --start pool read, that systemd start must appear for the node
        # in --restart-journal naming --release at or before started_ms within
        # SYSTEMD_START_WINDOW_MS, with no other process of that node logging a
        # pass or settle line after that start and at or before started_ms.
        if (
            proc_starts
            and proc_starts[0][0] < start_line_floor_ms + SYSTEMD_START_WINDOW_MS
            and (not sys_starts or proc_starts[0][0] < sys_starts[0])
        ):
            if restart_systemd_starts is None:
                # Its systemd start can lie before the read only if no other
                # process of the node logged a line in the read before it: a
                # start after such a line is in the read and must be seen.
                lead_started_ms, lead_proc = proc_starts[0]
                blocker = _intervening_process(
                    node_lines,
                    after_ns=min_ts_ns - 1,
                    at_or_before_ns=lead_started_ms * 1_000_000,
                    exclude_proc=lead_proc,
                )
                if blocker is not None:
                    raise Refused(
                        f"node {node} process {lead_proc} started_ms {lead_started_ms} "
                        f"has no systemd start in --journal, and process {blocker} "
                        f"has a journal line in the read before it"
                    )
                proc_starts.pop(0)
            else:
                lead_started_ms, lead_proc = proc_starts[0]
                lead_started_ns = lead_started_ms * 1_000_000
                # Its start is the latest at or before it, which must be
                # within the window, precede no other process's lines up to
                # started_ms, and name --release.
                lead_start = max(
                    (start for start in restart_systemd_starts.get(node, ()) if start[0] <= lead_started_ns),
                    default=None,
                )
                if (
                    lead_start is not None
                    and lead_started_ns - lead_start[0] <= SYSTEMD_START_WINDOW_MS * 1_000_000
                ):
                    blocker = _intervening_process(
                        node_lines,
                        after_ns=lead_start[0],
                        at_or_before_ns=lead_started_ns,
                        exclude_proc=lead_proc,
                    )
                    if blocker is not None:
                        raise Refused(
                            f"node {node} process {lead_proc} started_ms {lead_started_ms} "
                            f"cannot match systemd start at {format_utc_ms(lead_start[0] // 1_000_000)!r} "
                            f"in --restart-journal because process {blocker} has a journal line after it"
                        )
                    if lead_start[1]:
                        matched_sys_ns_by_proc[lead_proc] = lead_start[0]
                        proc_starts.pop(0)
                    else:
                        release_note = f" naming --release {release!r}" if release is not None else ""
                        raise Refused(
                            f"node {node} process {lead_proc} started_ms {lead_started_ms} "
                            f"has no matching systemd start{release_note} in --restart-journal within "
                            f"{SYSTEMD_START_WINDOW_MS} ms"
                        )
                else:
                    release_note = f" naming --release {release!r}" if release is not None else ""
                    raise Refused(
                        f"node {node} process {lead_proc} started_ms {lead_started_ms} "
                        f"has no matching systemd start{release_note} in --restart-journal within "
                        f"{SYSTEMD_START_WINDOW_MS} ms"
                    )

        # Match each process to the latest unmatched systemd start line at or
        # before its started_ms within SYSTEMD_START_WINDOW_MS. Scanning
        # processes from latest to earliest always finds a valid 1-to-1
        # matching when one exists, even when two restarts are closer than the
        # startup bound. A candidate start with another process's line after it
        # and at or before started_ms is refused rather than skipped.
        matched_sys: set[int] = set()
        for proc_started_ms, proc in reversed(proc_starts):
            require_release = expected_release_msg is not None and proc_started_ms < start_ms
            match_idx: int | None = None
            for idx in range(len(sys_entries) - 1, -1, -1):
                if idx in matched_sys:
                    continue
                sys_ns, sys_ms, sys_text = sys_entries[idx]
                if sys_ms > proc_started_ms:
                    continue
                if proc_started_ms - sys_ms > SYSTEMD_START_WINDOW_MS:
                    break
                blocker = _intervening_process(
                    node_lines,
                    after_ns=sys_ns,
                    at_or_before_ns=proc_started_ms * 1_000_000,
                    exclude_proc=proc,
                )
                if blocker is not None:
                    raise Refused(
                        f"node {node} process {proc} started_ms {proc_started_ms} cannot match "
                        f"systemd start at {format_utc_ms(sys_ms)!r} because process {blocker} "
                        f"has a journal line after it"
                    )
                if require_release and sys_text != expected_release_msg:
                    break
                match_idx = idx
                break
            if match_idx is None:
                release_note = f" naming --release {release!r}" if require_release else ""
                raise Refused(
                    f"node {node} process {proc} started_ms {proc_started_ms} has no matching "
                    f"systemd start{release_note} within {SYSTEMD_START_WINDOW_MS} ms"
                )
            matched_sys.add(match_idx)
            matched_sys_ns_by_proc[proc] = sys_entries[match_idx][0]

        unmatched_sys = [
            idx
            for idx in range(len(sys_starts))
            if idx not in matched_sys and sys_starts[idx] >= start_line_floor_ms
        ]
        # Mirror the read's start: a trailing systemd start line less than
        # SYSTEMD_START_WINDOW_MS before the read ends, after every process
        # started in the read, need not yet have a process in the read.
        if (
            unmatched_sys
            and unmatched_sys[-1] == len(sys_starts) - 1
            and read_end_ms - sys_starts[unmatched_sys[-1]] < SYSTEMD_START_WINDOW_MS
            and (not proc_starts or sys_starts[unmatched_sys[-1]] > proc_starts[-1][0])
        ):
            unmatched_sys.pop()

        if unmatched_sys:
            raise Refused(
                f"node {node} has {len(unmatched_sys)} unmatched systemd start lines in the read"
            )

    for proc, slines in settle_by_proc.items():
        if proc in pass_by_proc:
            _validate_cross_stream(proc, pass_by_proc[proc], slines, start_ms=start_ms, end_ms=end_ms)

    if reject_pool_restarts:
        for proc, lines in sorted(pass_by_proc.items()):
            if start_ms <= lines[0].started_ms < end_ms:
                raise Refused(
                    f"node {lines[0].node} process {proc} started at "
                    f"{format_utc_ms(lines[0].started_ms)!r} (started_ms={lines[0].started_ms}), "
                    f"within pool span [{format_utc_ms(start_ms)!r}, {format_utc_ms(end_ms)!r})"
                )
        for proc, slines in sorted(settle_by_proc.items()):
            s_start = next((ln.started_ms for ln in slines if ln.started_ms is not None), None)
            if s_start is not None and start_ms <= s_start < end_ms:
                raise Refused(
                    f"node {slines[0].node} process {proc} started at "
                    f"{format_utc_ms(s_start)!r} (started_ms={s_start}), "
                    f"within pool span [{format_utc_ms(start_ms)!r}, {format_utc_ms(end_ms)!r})"
                )

    # A process that died without last=1 before the 5-minute lookback and was
    # already replaced on the same node at or before S - 5 minutes appears in
    # the journal only because the read reaches back by SYSTEMD_START_WINDOW_MS.
    # It had already ended before S - 5 minutes, so exclude it from span totals
    # and coverage while keeping its lines in systemd-start matching above.
    pre_lookback_replaced: set[str] = set()
    for proc in sorted(set(pass_by_proc) | set(settle_by_proc)):
        p_lines = pass_by_proc.get(proc)
        s_lines = settle_by_proc.get(proc)
        if (p_lines is not None and p_lines[-1].last) or (s_lines is not None and s_lines[-1].last):
            continue
        if p_lines is not None:
            p_node = p_lines[0].node
        else:
            assert s_lines is not None
            p_node = s_lines[0].node
        last_at_ms = max(
            [*(ln.at_ms for ln in (p_lines or ())), *(ln.at_ms for ln in (s_lines or ()))]
        )
        if last_at_ms >= start_line_floor_ms:
            continue
        for other_proc, other_lines in pass_by_proc.items():
            if other_proc == proc or other_lines[0].node != p_node:
                continue
            other_started_ms = other_lines[0].started_ms
            if other_started_ms <= last_at_ms:
                continue
            other_sys_ns = matched_sys_ns_by_proc.get(other_proc)
            if other_started_ms < start_line_floor_ms or (
                other_sys_ns is not None and other_sys_ns <= pre_start_floor_ns
            ):
                pre_lookback_replaced.add(proc)
                break

    active_pass_procs: set[str] = set()
    active_settle_procs: set[str] = set()
    for proc in sorted(set(pass_by_proc) | set(settle_by_proc)):
        if proc in pre_lookback_replaced:
            continue
        if not _process_overlaps_span(proc, pass_by_proc, settle_by_proc, start_ms=start_ms, end_ms=end_ms):
            continue
        if proc in pass_by_proc:
            active_pass_procs.add(proc)
        if proc in settle_by_proc:
            active_settle_procs.add(proc)

    if active_pass_procs != active_settle_procs:
        only_pass = sorted(active_pass_procs - active_settle_procs)
        only_settle = sorted(active_settle_procs - active_pass_procs)
        raise Refused(
            f"process sets differ over the span (only in pass totals: {only_pass}, only in settle totals: {only_settle})"
        )

    active_pass_starts: dict[str, int] = {}
    # Every process a node ran around the span, as (start, stop, stopped
    # cleanly): stop is its last=1 line's at_ms, or at least E for one still
    # running. Include processes started at or after E so a clean stop before E
    # followed by a verified start after E within the allowed gap closes the
    # trailing restart gap.
    intervals_by_node: dict[str, list[tuple[int, int, bool]]] = defaultdict(list)
    for proc, lines in pass_by_proc.items():
        if proc in pre_lookback_replaced:
            continue
        if lines[-1].last:
            intervals_by_node[lines[0].node].append((lines[0].started_ms, lines[-1].at_ms, True))
        else:
            intervals_by_node[lines[0].node].append(
                (lines[0].started_ms, max(end_ms, lines[0].started_ms), False)
            )

    sorted_active_procs = sorted(active_pass_procs)
    active_pass_starts = {proc: pass_by_proc[proc][0].started_ms for proc in sorted_active_procs}
    totals = _sum_pass_totals(
        sorted_active_procs,
        pass_by_proc,
        has_cut=has_cut,
        start_ms=start_ms,
        end_ms=end_ms,
        narrow_start_ms=n_start_ms,
        narrow_end_ms=n_end_ms,
    )

    for node in nodes:
        # On --scope hour, a node is covered when its processes leave no gap
        # within [S, E), except for a restart gap of at most 60 seconds
        # beginning at a clean stop (last=1) and ending at the next process's
        # start. On --scope pool, no restart gap is allowed.
        intervals = sorted(intervals_by_node.get(node, ()))
        if not intervals or intervals[0][0] > start_ms:
            first = intervals[0][0] if intervals else end_ms
            raise Refused(f"node {node} has a coverage gap from {start_ms} to {first}")
        covered, clean = intervals[0][1], intervals[0][2]
        for lo, hi, stopped in intervals[1:]:
            if lo > covered and covered < end_ms and lo > start_ms:
                if not (not reject_pool_restarts and clean and lo - covered <= MAX_RESTART_GAP_MS):
                    raise Refused(f"node {node} has a coverage gap from {covered} to {lo}")
            if hi > covered:
                covered, clean = hi, stopped
        if covered < end_ms:
            raise Refused(f"node {node} has a coverage gap from {covered} to {end_ms}")

    systemd_start_ns_by_node: dict[str, list[int]] = {
        node: sorted(ts_ns for ts_ns, _, _ in entries_list)
        for node, entries_list in systemd_starts.items()
    }
    journal_differs_by_proc: dict[str, int] = {}
    for proc, started_ms in sorted(active_pass_starts.items()):
        slines = settle_by_proc[proc]
        base_differs = _settle_differs_baseline(
            proc, slines, started_ms=started_ms, start_ms=start_ms, label="journal settle-total"
        )
        if require_compare_close:
            last_at_ms = max(slines[-1].at_ms, pass_by_proc[proc][-1].at_ms)
            replaced = _process_replaced_in_tail(
                proc,
                slines[0].node,
                last_at_ms,
                end_ms=end_ms,
                pass_by_proc=pass_by_proc,
                settle_by_proc=settle_by_proc,
                systemd_start_ns_by_node=systemd_start_ns_by_node,
            )
            close_line = _select_compare_close_line(
                proc,
                slines,
                end_ms=end_ms,
                label="journal settle-total",
                closing=closing or require_compare_close,
                replaced_in_tail=replaced,
            )
            end_differs = close_line.totals.get("differs", 0)
        else:
            end_differs = slines[-1].totals.get("differs", 0)
        journal_differs_by_proc[proc] = max(0, end_differs - base_differs)

    journal_differs = JournalDiffers(
        per_proc_delta=journal_differs_by_proc,
        differs_ids=frozenset(differs_ids),
    )
    return (
        totals,
        pass_by_proc,
        settle_by_proc,
        active_pass_starts,
        journal_differs,
        systemd_start_ns_by_node,
    )


def _reconcile_settle_reads(
    journal_settles: dict[str, list[SettleLine]],
    compare_settles: dict[str, list[SettleLine]],
) -> None:
    """Refuse when --journal and --compare carry a line for the same process at
    the same at_ms with different totals."""
    for proc, clines in sorted(compare_settles.items()):
        jlines = journal_settles.get(proc)
        if not jlines:
            continue
        j_by_at: dict[int, list[SettleLine]] = defaultdict(list)
        for jln in jlines:
            j_by_at[jln.at_ms].append(jln)
        c_by_at: dict[int, list[SettleLine]] = defaultdict(list)
        for cln in clines:
            c_by_at[cln.at_ms].append(cln)
        for at_ms, clist in c_by_at.items():
            jlist = j_by_at.get(at_ms)
            if not jlist:
                continue
            j_has_both = {ln.last for ln in jlist} == {False, True}
            c_has_both = {ln.last for ln in clist} == {False, True}
            for cln in clist:
                for jln in jlist:
                    if jln.last == cln.last or not (j_has_both and c_has_both):
                        if jln.totals != cln.totals:
                            raise Refused(
                                f"process {proc} settle totals at {at_ms} differ between --journal and --compare"
                            )


def read_compare(
    entries: Sequence[dict[str, Any]],
    *,
    start_ms: int,
    end_ms: int,
    nodes: Sequence[str],
    pass_by_proc: dict[str, list[PassLine]],
    journal_settles: dict[str, list[SettleLine]],
    active_pass_starts: dict[str, int],
    journal_differs: JournalDiffers,
    closing: bool = False,
    systemd_start_ns_by_node: dict[str, list[int]] | None = None,
) -> CompareSummary:
    """Validate comparison journal lines, reconcile overlapping settle totals
    with --journal, and combine differs evidence from both reads through
    E + 5 minutes (or last=1)."""
    allowed_nodes = set(nodes)
    start_ns = start_ms * 1_000_000
    min_ts_ns = start_ns - FIVE_MINUTES_NS
    max_ts_ns = end_ms * 1_000_000 + SEVEN_MINUTES_NS
    settle_raw: dict[str, list[SettleLine]] = defaultdict(list)
    compare_differs_ids: set[str] = set()

    for idx, (insert_id, ts_ns, _ts_raw, node, text, _payload) in enumerate(
        _parse_journal_envelope(
            entries,
            label="compare",
            min_ts_ns=min_ts_ns,
            max_ts_ns=max_ts_ns,
            allowed_nodes=allowed_nodes,
        )
    ):
        settle_match = SETTLES_TOTAL_RE.search(text)
        if settle_match:
            sline = _parse_settle_line(node, settle_match)
            settle_raw[sline.process].append(sline)
            continue

        if SETTLE_DIFFERS_RE.search(text):
            if ts_ns >= start_ns:
                compare_differs_ids.add(insert_id)
            continue

        raise Refused(f"compare entry {idx} does not parse as a settle total or settle_differs line: {text!r}")

    settle_by_proc = {p: _validate_settle_series(p, lines) for p, lines in settle_raw.items()}
    _reconcile_settle_reads(journal_settles, settle_by_proc)

    for proc, slines in settle_by_proc.items():
        if proc in pass_by_proc:
            _validate_cross_stream(proc, pass_by_proc[proc], slines, start_ms=start_ms, end_ms=end_ms)
        if proc not in active_pass_starts:
            slast = slines[-1] if slines[-1].last else None
            if slast is not None and slast.at_ms < start_ms:
                continue
            if proc in pass_by_proc and pass_by_proc[proc][0].started_ms >= end_ms:
                continue
            if (
                proc not in pass_by_proc
                and slines[0].at_ms >= end_ms
                and (slines[0].started_ms is None or slines[0].started_ms >= end_ms)
            ):
                continue
            raise Refused(f"compare journal has active process {proc} missing from --journal")

    missing_procs = sorted(set(active_pass_starts) - set(settle_by_proc))
    if missing_procs:
        raise Refused(f"compare journal is missing active processes: {missing_procs}")

    differs_delta = 0
    for proc, started_ms in sorted(active_pass_starts.items()):
        slines = settle_by_proc[proc]
        base_differs = _settle_differs_baseline(
            proc, slines, started_ms=started_ms, start_ms=start_ms, label="compare"
        )
        last_at_ms = max(
            slines[-1].at_ms,
            pass_by_proc[proc][-1].at_ms if proc in pass_by_proc else slines[-1].at_ms,
        )
        replaced = _process_replaced_in_tail(
            proc,
            slines[0].node,
            last_at_ms,
            end_ms=end_ms,
            pass_by_proc=pass_by_proc,
            settle_by_proc=settle_by_proc,
            systemd_start_ns_by_node=systemd_start_ns_by_node,
        )
        close_line = _select_compare_close_line(
            proc,
            slines,
            end_ms=end_ms,
            label="compare",
            closing=closing,
            replaced_in_tail=replaced,
        )
        cmp_delta = max(0, close_line.totals.get("differs", 0) - base_differs)
        j_delta = journal_differs.per_proc_delta.get(proc, 0)
        differs_delta += max(cmp_delta, j_delta)

    all_differs_ids = journal_differs.differs_ids | compare_differs_ids
    return CompareSummary(
        processes=len(active_pass_starts),
        differs_delta=differs_delta,
        differs_lines=len(all_differs_ids),
    )


def _evaluate_hard(
    edge_lb: LBSummary,
    other_lb: LBSummary,
    totals: SpanTotals,
) -> dict[str, Any]:
    stop_reasons: list[str] = []
    if edge_lb.untimed != 0:
        stop_reasons.append(f"edge_lb has {edge_lb.untimed} untimed entries")
    if edge_lb.odd != 0:
        stop_reasons.append(f"edge_lb has {edge_lb.odd} odd answers below 400")
    edge_bad_failed = [
        item
        for item in edge_lb.failed
        if not (
            item["status"] == 503
            and (item["details"] == BACKEND_SENT or _is_client_disconnect(item["details"]))
        )
    ]
    if edge_bad_failed:
        stop_reasons.append("edge_lb has failures other than backend-sent 503")
    if edge_lb.throttled != 0:
        stop_reasons.append(f"edge_lb has {edge_lb.throttled} throttled entries")
    edge_bad_unanswered = [item for item in edge_lb.unanswered if not _is_client_disconnect(item["details"])]
    if edge_bad_unanswered:
        stop_reasons.append("edge_lb has unanswered entries other than caller disconnects")
    if edge_lb.bad_details:
        stop_reasons.append(
            "edge_lb has entries whose statusDetails is neither response_sent_by_backend nor client_disconnected_*"
        )
    if totals.cut is not None and totals.cut > 0:
        stop_reasons.append(f"wide pass totals cut rose by {totals.cut}")

    if other_lb.untimed != 0:
        stop_reasons.append(f"other_lb has {other_lb.untimed} untimed entries")
    if other_lb.odd != 0:
        stop_reasons.append(f"other_lb has {other_lb.odd} odd answers below 400")
    if any(item["details"] != BACKEND_SENT for item in other_lb.failed):
        stop_reasons.append("other_lb has failures not sent by backend")
    if any(item["details"] != CLIENT_DISCONNECT for item in other_lb.unanswered):
        stop_reasons.append(f"other_lb has unanswered entries other than {CLIENT_DISCONNECT}")

    totals_odd_status = {
        code: count
        for code, count in totals.status.items()
        if count > 0 and code != "none" and int(code) < 400 and int(code) not in (200, 202)
    }
    if totals_odd_status:
        stop_reasons.append(f"totals has statuses below 400 other than 200 and 202: {totals_odd_status}")
    totals_failed_status = {
        code: count
        for code, count in totals.status.items()
        if count > 0 and code != "none" and int(code) >= 500 and int(code) != 503
    }
    if totals_failed_status:
        stop_reasons.append(f"totals has 5xx statuses other than 503: {totals_failed_status}")

    reasons = list(stop_reasons)
    if stop_reasons:
        state = "stop"
    elif totals.cut is None:
        state = "not_met"
        reasons.append("pass totals do not report cut")
    else:
        state = "met"

    return {
        "state": state,
        "reasons": reasons,
        "edge_untimed": edge_lb.untimed,
        "edge_odd": edge_lb.odd,
        "edge_throttled": edge_lb.throttled,
        "edge_failed": edge_lb.failed,
        "edge_unanswered": edge_lb.unanswered,
        "edge_bad_details": edge_lb.bad_details,
        "wide_cut": totals.cut,
        "other_untimed": other_lb.untimed,
        "other_odd": other_lb.odd,
        "other_failed": other_lb.failed,
        "other_unanswered": other_lb.unanswered,
        "totals_odd_status": totals_odd_status,
        "totals_failed_status": totals_failed_status,
    }


def _evaluate_comparison(compare: CompareSummary) -> dict[str, Any]:
    reasons: list[str] = []
    if compare.differs_delta > 0:
        reasons.append(f"compare differs grew by {compare.differs_delta}")
    if compare.differs_lines > 0:
        reasons.append(f"compare has {compare.differs_lines} fastpath.settle_differs lines in span")
    return {
        "state": "stop" if reasons else "met",
        "reasons": reasons,
        "processes": compare.processes,
        "differs_delta": compare.differs_delta,
        "differs_lines": compare.differs_lines,
    }


def _evaluate_pool_gates(weight: int, totals: SpanTotals) -> tuple[dict[str, Any], dict[str, Any]]:
    """Evaluate the added and count gates for a positive-weight pool."""
    no_passes = totals.narrow_passes == 0
    min_passes = COUNT_MINIMUMS[weight]
    count_met = totals.narrow_passes >= min_passes

    # added: conservative bound for met; more than one pass over 1 s misses
    # at once at any count, while the proportional allowances (over 25 ms,
    # 100 ms, and 250 ms) miss only once count is met, using the pool's own
    # wide passes.
    max_25 = totals.narrow_passes // 10
    max_100 = totals.narrow_passes // 100
    max_250 = totals.narrow_passes // 500
    miss_max_25 = totals.passes // 10
    miss_max_100 = totals.passes // 100
    miss_max_250 = totals.passes // 500
    proportional_missed = count_met and (
        totals.narrow_over_25ms > miss_max_25
        or totals.narrow_over_100ms > miss_max_100
        or totals.narrow_over_250ms > miss_max_250
    )
    if (
        not no_passes
        and totals.over_25ms <= max_25
        and totals.over_100ms <= max_100
        and totals.over_250ms <= max_250
        and totals.over_1s <= 1
    ):
        added_state = "met"
    elif totals.narrow_over_1s > 1 or proportional_missed:
        added_state = "missed"
    else:
        added_state = "not_met"
    added_gate = {
        "state": added_state,
        "passes": totals.narrow_passes,
        "wide_passes": totals.passes,
        "over_25ms": totals.over_25ms,
        "narrow_over_25ms": totals.narrow_over_25ms,
        "over_25ms_max": max_25,
        "over_25ms_miss_max": miss_max_25,
        "over_100ms": totals.over_100ms,
        "narrow_over_100ms": totals.narrow_over_100ms,
        "over_100ms_max": max_100,
        "over_100ms_miss_max": miss_max_100,
        "over_250ms": totals.over_250ms,
        "narrow_over_250ms": totals.narrow_over_250ms,
        "over_250ms_max": max_250,
        "over_250ms_miss_max": miss_max_250,
        "over_1s": totals.over_1s,
        "narrow_over_1s": totals.narrow_over_1s,
        "over_1s_max": 1,
    }
    count_gate = {
        "state": "met" if count_met else "not_met",
        "passes": totals.narrow_passes,
        "min_passes": min_passes,
    }
    return added_gate, count_gate


def evaluate(
    *,
    weight: int,
    configured_weight: int,
    start: str,
    end: str,
    scope: str,
    pool_hours: int,
    nodes: Sequence[str],
    edge_lb: LBSummary,
    other_lb: LBSummary,
    totals: SpanTotals,
    journal_differs: JournalDiffers,
    compare: CompareSummary | None = None,
    previous_end: str | None = None,
    closing: bool = False,
    applied: tuple[str, str] | None = None,
    next_applied: tuple[str, str] | None = None,
    handoff: tuple[int, str, str] | None = None,
    ramp: tuple[str, str] | None = None,
    release: str | None = None,
    narrow_start: str | None = None,
    narrow_end: str | None = None,
    hold_totals: SpanTotals | None = None,
    hold_at: str | None = None,
    hold_narrow_end: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Evaluate all gates and compute the report and exit code."""
    gates: dict[str, dict[str, Any]] = {}
    gates["hard"] = _evaluate_hard(edge_lb, other_lb, totals)

    if weight == 0:
        gates["comparison"] = {"state": "skipped"}
    elif compare is not None:
        gates["comparison"] = _evaluate_comparison(compare)
    elif journal_differs.differs_delta > 0 or journal_differs.differs_lines > 0:
        gates["comparison"] = _evaluate_comparison(
            CompareSummary(
                processes=totals.processes,
                differs_delta=journal_differs.differs_delta,
                differs_lines=journal_differs.differs_lines,
            )
        )
    else:
        gates["comparison"] = {"state": "skipped"}

    hold_report: dict[str, Any] | None = None
    if weight == 0 or scope == "hour":
        for name in ("added", "count"):
            gates[name] = {"state": "skipped"}
    else:
        gates["added"], gates["count"] = _evaluate_pool_gates(weight, totals)
        if hold_totals is not None:
            assert hold_at is not None and hold_narrow_end is not None
            hold_added, hold_count = _evaluate_pool_gates(weight, hold_totals)
            hold_states = {hold_added["state"], hold_count["state"]}
            if "missed" in hold_states:
                hold_state = "missed"
            elif "not_met" in hold_states:
                hold_state = "not_met"
            else:
                hold_state = "met"
            hold_report = {
                "at": hold_at,
                "narrow_end": hold_narrow_end,
                "state": hold_state,
                "totals": hold_totals.to_dict(),
                "gates": {
                    "added": hold_added,
                    "count": hold_count,
                },
            }

    states = {gate["state"] for gate in gates.values()}
    if "stop" in states:
        code = 4
    elif hold_report is not None and hold_report["state"] == "missed":
        code = 1
    elif hold_report is not None and hold_report["state"] == "not_met":
        code = 5
    elif "missed" in states:
        code = 1
    elif "not_met" in states:
        if scope == "pool" and weight > 0 and (closing or pool_hours >= HOLD_HOURS):
            code = 5
        else:
            code = 3
    else:
        code = 0

    report: dict[str, Any] = {
        "weight": weight,
        "configured_weight": configured_weight,
        "scope": scope,
        "start": start,
        "end": end,
        "pool_hours": pool_hours,
        "nodes": list(nodes),
        "edge_lb": edge_lb.to_dict(),
        "other_lb": other_lb.to_dict(),
        "totals": totals.to_dict(),
        "gates": gates,
    }
    if closing:
        report["closing"] = True
        report["next_weight"] = configured_weight
    if applied is not None:
        report["applied"] = list(applied)
    if next_applied is not None:
        report["next_applied"] = list(next_applied)
    if handoff is not None:
        report["handoff"] = {"weight": handoff[0], "applied": [handoff[1], handoff[2]]}
    if ramp is not None:
        report["ramp"] = list(ramp)
    if release is not None:
        report["release"] = release
    if narrow_start is not None:
        report["narrow_start"] = narrow_start
    if narrow_end is not None:
        report["narrow_end"] = narrow_end
    if previous_end is not None:
        report["previous_end"] = previous_end
    if hold_report is not None:
        report["hold"] = hold_report
    if compare is not None:
        report["compare"] = compare.to_dict()
    return report, code


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--weight", type=int, choices=VALID_WEIGHTS, required=True)
    parser.add_argument("--configured-weight", type=int, required=True)
    parser.add_argument("--start", default=None)
    parser.add_argument("--end", default=None)
    parser.add_argument("--applied", default=None, metavar="START,END")
    parser.add_argument("--next-applied", default=None, metavar="START,END")
    parser.add_argument("--scope", choices=VALID_SCOPES, required=True)
    parser.add_argument("--closing", action="store_true")
    parser.add_argument("--previous-end", default=None)
    parser.add_argument("--handoff", default=None, metavar="WEIGHT,START,END")
    parser.add_argument("--ramp", default=None, metavar="START,END")
    parser.add_argument("--way-back", default=None, metavar="PATH")
    parser.add_argument("--nodes", required=True)
    parser.add_argument("--edge-lb", action="extend", nargs="+", required=True, metavar="HOUR=FILE")
    parser.add_argument("--other-lb", action="extend", nargs="+", required=True, metavar="HOUR=FILE")
    parser.add_argument("--journal-start", default=None, metavar="TIME")
    parser.add_argument("--journal", action="extend", nargs="+", required=True, metavar="FILE")
    parser.add_argument("--restart-journal", default=None, metavar="FILE")
    parser.add_argument("--restart-journal-start", default=None, metavar="TIME")
    parser.add_argument("--release", default=None, metavar="COMMIT")
    parser.add_argument("--compare", action="extend", nargs="+", default=None, metavar="FILE")
    args = parser.parse_args(argv)

    try:
        if args.closing:
            if args.scope != "pool":
                raise Refused("--closing is only valid for --scope pool")
            if args.weight not in NEXT_WEIGHT:
                raise Refused(f"--closing is not valid for --weight {args.weight}")
            expected_configured = NEXT_WEIGHT[args.weight]
            if args.configured_weight != expected_configured:
                raise Refused(
                    f"--configured-weight {args.configured_weight} does not match "
                    f"next weight {expected_configured} for closing --weight {args.weight}"
                )
        elif args.configured_weight != args.weight:
            raise Refused(
                f"--configured-weight {args.configured_weight} does not match --weight {args.weight}"
            )

        applied_pair: tuple[str, str] | None = None
        next_applied_pair: tuple[str, str] | None = None
        handoff_value: tuple[int, str, str] | None = None
        ramp_pair: tuple[str, str] | None = None
        a0_ms: int | None = None
        a1_ms: int | None = None
        r0_ms: int | None = None
        r1_ms: int | None = None
        r1_raw: str | None = None
        ramp_min_restart_ms: int | None = None
        anchor_start_ms: int | None = None

        if args.scope == "hour":
            if args.applied is not None:
                raise Refused("--applied is only valid for --scope pool")
            if args.next_applied is not None:
                raise Refused("--next-applied is only valid for --closing")
            if args.handoff is not None:
                raise Refused("--handoff is only valid for --scope pool")
            if args.ramp is not None:
                raise Refused("--ramp is only valid for --scope pool")
            if args.restart_journal is not None:
                raise Refused("--restart-journal is only valid with --start on --scope pool")
            if args.restart_journal_start is not None:
                raise Refused("--restart-journal-start is only valid with --start on --scope pool")
            if args.release is not None:
                raise Refused("--release is only valid with --start on --scope pool")
            if args.way_back is None:
                raise Refused("--scope hour requires --way-back")
            if args.start is None or args.end is None:
                raise Refused("--scope hour requires --start and --end")
            start_ms = parse_utc_ms(args.start)
            end_ms = parse_utc_ms(args.end)
            span_ms = end_ms - start_ms
            if span_ms <= 0:
                raise Refused("--end must be after --start")
            if span_ms != HOUR_MS:
                raise Refused("--scope hour requires a span of exactly one hour")
            way_back = _read_way_back_ms(args.way_back)
            if way_back is not None:
                w0_ms, w0_raw, wb_path = way_back
                if start_ms < w0_ms:
                    raise Refused(
                        f"--start {args.start!r} is before --way-back {wb_path} time {w0_raw!r}"
                    )
            wide_start_ms = narrow_start_ms = start_ms
            wide_end_ms = narrow_end_ms = end_ms
            report_start = args.start
            report_end = args.end
            exact_lb_grid = True
        else:
            if args.applied is not None and args.start is not None:
                raise Refused("cannot pass both --start and --applied")
            if args.applied is None and args.start is None:
                raise Refused("--scope pool requires --applied or --start")
            if args.applied is not None and args.weight == 0:
                raise Refused("--applied is only valid at positive weights")
            if args.way_back is None:
                raise Refused(f"--scope pool at --weight {args.weight} requires --way-back")
            way_back = _read_way_back_ms(args.way_back)
            if args.weight == 0:
                if args.ramp is not None:
                    raise Refused("--ramp is only valid at positive weights")
            else:
                if args.ramp is None:
                    raise Refused(f"--scope pool at --weight {args.weight} requires --ramp")
                r0_ms, r1_ms, r0_raw, r1_raw = parse_applied_window(args.ramp, "--ramp")
                ramp_pair = (r0_raw, r1_raw)
                if way_back is not None:
                    w0_ms, w0_raw, wb_path = way_back
                    if r0_ms <= w0_ms:
                        raise Refused(
                            f"--ramp {args.ramp!r} start {r0_raw!r} is not after "
                            f"--way-back {wb_path} time {w0_raw!r}"
                        )

            if args.closing:
                if args.next_applied is None:
                    raise Refused("--closing requires --next-applied")
                if args.end is not None:
                    raise Refused("--closing uses --next-applied, not --end")
                b0_ms, b1_ms, b0_raw, b1_raw = parse_applied_window(args.next_applied, "--next-applied")
                assert r1_ms is not None and r1_raw is not None and args.ramp is not None
                _check_not_before_ramp(
                    b0_ms,
                    r1_ms,
                    flag="--next-applied",
                    raw=args.next_applied,
                    ramp_raw=args.ramp,
                    r1_raw=r1_raw,
                )
                next_applied_pair = (b0_raw, b1_raw)
                narrow_end_ms = b0_ms
                wide_end_ms = b1_ms + WEIGHT_PROPAGATION_MS
                report_end = format_utc_ms(wide_end_ms)
            else:
                if args.next_applied is not None:
                    raise Refused("--next-applied requires --closing")
                if args.end is None:
                    raise Refused("--end is required unless --closing is set")
                end_ms = parse_utc_ms(args.end)
                narrow_end_ms = end_ms
                wide_end_ms = end_ms
                report_end = args.end

            if args.applied is not None:
                if args.restart_journal is not None:
                    raise Refused("--restart-journal is only valid with --start on --scope pool")
                if args.restart_journal_start is not None:
                    raise Refused("--restart-journal-start is only valid with --start on --scope pool")
                if args.release is not None:
                    raise Refused("--release is only valid with --start on --scope pool")
                a0_ms, a1_ms, a0_raw, a1_raw = parse_applied_window(args.applied, "--applied")
                if way_back is not None:
                    w0_ms, w0_raw, wb_path = way_back
                    if a0_ms < w0_ms:
                        raise Refused(
                            f"--applied {args.applied!r} start {a0_raw!r} is before "
                            f"--way-back {wb_path} time {w0_raw!r}"
                        )
                assert r0_ms is not None and r1_ms is not None and r1_raw is not None and args.ramp is not None
                if args.weight == 1:
                    if (a0_ms, a1_ms) != (r0_ms, r1_ms):
                        raise Refused(
                            f"--applied {args.applied!r} at --weight 1 does not match --ramp {args.ramp!r}"
                        )
                else:
                    _check_not_before_ramp(
                        a0_ms,
                        r1_ms,
                        flag="--applied",
                        raw=args.applied,
                        ramp_raw=args.ramp,
                        r1_raw=r1_raw,
                    )
                applied_pair = (a0_raw, a1_raw)
                wide_start_ms = a0_ms
                narrow_start_ms = a1_ms + WEIGHT_PROPAGATION_MS
                report_start = a0_raw
                if args.closing:
                    if narrow_end_ms < a1_ms:
                        raise Refused("--next-applied start must not be before --applied end")
                    if narrow_end_ms <= narrow_start_ms:
                        raise Refused("--next-applied start must be after --applied end plus 5 minutes")
                else:
                    if wide_end_ms <= wide_start_ms:
                        raise Refused("--end must be after --applied start")
                    if narrow_end_ms <= narrow_start_ms:
                        raise Refused("--end must be after --applied end plus 5 minutes")
                exact_lb_grid = False
            else:
                assert args.start is not None
                if args.restart_journal is None:
                    raise Refused("--start on --scope pool requires --restart-journal")
                if args.restart_journal_start is None:
                    raise Refused("--start on --scope pool requires --restart-journal-start")
                if args.release is None:
                    raise Refused("--start on --scope pool requires --release")
                if not RELEASE_RE.fullmatch(args.release):
                    raise Refused(
                        f"--release must be a 40-character lowercase hex commit, got {args.release!r}"
                    )
                if r1_ms is not None:
                    ramp_min_restart_ms = r1_ms + WEIGHT_PROPAGATION_MS
                start_ms = parse_utc_ms(args.start)
                if way_back is not None:
                    w0_ms, w0_raw, wb_path = way_back
                    if start_ms < w0_ms:
                        raise Refused(
                            f"--start {args.start!r} is before --way-back {wb_path} time {w0_raw!r}"
                        )
                anchor_start_ms = start_ms
                wide_start_ms = start_ms
                narrow_start_ms = start_ms
                report_start = args.start
                if args.closing:
                    if narrow_end_ms <= start_ms:
                        raise Refused("--next-applied start must be after --start")
                    exact_lb_grid = False
                else:
                    span_ms = wide_end_ms - wide_start_ms
                    if span_ms <= 0:
                        raise Refused("--end must be after --start")
                    if span_ms % HOUR_MS != 0:
                        raise Refused("span from --start to --end must be a whole number of hours")
                    exact_lb_grid = True

            if args.applied is not None:
                if (args.previous_end is None) != (args.handoff is None):
                    if args.handoff is None:
                        raise Refused("--previous-end on --scope pool requires --handoff")
                    raise Refused("--handoff with --applied requires --previous-end")
                if args.weight in NEXT_WEIGHT.values():
                    if args.previous_end is None:
                        raise Refused(
                            f"--scope pool with --applied at --weight {args.weight} "
                            "requires --previous-end and --handoff"
                        )
                elif args.previous_end is not None:
                    raise Refused(f"--previous-end and --handoff are not valid for --weight {args.weight}")
            else:
                if args.previous_end is not None:
                    raise Refused("--previous-end is not valid with --start on --scope pool")
                if args.weight in NEXT_WEIGHT.values():
                    if args.handoff is None:
                        raise Refused(
                            f"--scope pool with --start at --weight {args.weight} requires --handoff"
                        )
                elif args.handoff is not None:
                    raise Refused(
                        f"--handoff is not valid with --start at --weight {args.weight}"
                    )

            if not args.closing:
                assert args.end is not None
                if not CANONICAL_HOUR_RE.fullmatch(args.end):
                    raise Refused(
                        f"--end {args.end!r} on a non-closing pool read must have the form YYYY-MM-DDTHH:00:00Z"
                    )

        min_restart_ms: int | None = None
        if args.handoff is not None:
            handoff_weight, h0_ms, h1_ms, h0_raw, h1_raw = parse_handoff(args.handoff)
            if handoff_weight != args.weight:
                raise Refused(
                    f"--handoff {args.handoff!r} is for weight {handoff_weight}, "
                    f"not --weight {args.weight}"
                )
            assert r1_ms is not None and r1_raw is not None and args.ramp is not None
            _check_not_before_ramp(
                h0_ms,
                r1_ms,
                flag="--handoff",
                raw=args.handoff,
                ramp_raw=args.ramp,
                r1_raw=r1_raw,
            )
            if args.applied is not None:
                assert a0_ms is not None and a1_ms is not None
                if (a0_ms, a1_ms) != (h0_ms, h1_ms):
                    raise Refused(f"--applied {args.applied!r} does not match --handoff {args.handoff!r}")
            else:
                min_restart_ms = h1_ms + WEIGHT_PROPAGATION_MS
            handoff_value = (handoff_weight, h0_raw, h1_raw)

        pool_hours = (wide_end_ms - wide_start_ms) // HOUR_MS
        if args.previous_end is not None:
            prev_end_ms = parse_utc_ms(args.previous_end)
            if narrow_start_ms != prev_end_ms:
                expected_label = "--start" if args.start is not None else "narrow start (A1 + 5 minutes)"
                raise Refused(
                    f"{expected_label} {format_utc_ms(narrow_start_ms)!r} does not match "
                    f"--previous-end {args.previous_end!r}"
                )
        nodes = parse_nodes(args.nodes)

        if args.weight == 0:
            if args.compare:
                raise Refused("--compare is only valid at positive weights")
        elif args.scope == "hour" and not args.compare:
            raise Refused("--compare is required at positive weights for --scope hour")

        edge_windows = parse_lb_hour_specs(
            args.edge_lb,
            label="edge_lb",
            start_ms=wide_start_ms,
            end_ms=wide_end_ms,
            exact_grid=exact_lb_grid,
            anchor_start_ms=anchor_start_ms,
        )
        other_windows = parse_lb_hour_specs(
            args.other_lb,
            label="other_lb",
            start_ms=wide_start_ms,
            end_ms=wide_end_ms,
            exact_grid=exact_lb_grid,
            anchor_start_ms=anchor_start_ms,
        )
        if [h for h, _ in edge_windows] != [h for h, _ in other_windows]:
            raise Refused("edge_lb and other_lb must cover the exact same hours")

        if args.journal_start is None:
            raise Refused("--journal-start is required")
        journal_start_ms = parse_utc_ms(args.journal_start)
        max_journal_start_ms = wide_start_ms - JOURNAL_LOOKBACK_MS
        if journal_start_ms > max_journal_start_ms:
            raise Refused(
                f"--journal-start {args.journal_start!r} is later than required start "
                f"{format_utc_ms(max_journal_start_ms)!r}"
            )

        restart_systemd_starts: dict[str, list[tuple[int, bool]]] | None = None
        if args.restart_journal is not None:
            assert args.release is not None
            assert args.restart_journal_start is not None
            restart_journal_start_ms = parse_utc_ms(args.restart_journal_start)
            max_restart_journal_start_ms = wide_start_ms - RESTART_JOURNAL_LOOKBACK_MS
            if restart_journal_start_ms > max_restart_journal_start_ms:
                raise Refused(
                    f"--restart-journal-start {args.restart_journal_start!r} is later than required start "
                    f"{format_utc_ms(max_restart_journal_start_ms)!r}"
                )
            restart_systemd_starts = read_restart_journal(
                read_log_files([args.restart_journal]),
                start_ms=wide_start_ms,
                nodes=nodes,
                release=args.release,
                restart_journal_start_ms=restart_journal_start_ms,
                min_restart_ms=min_restart_ms,
                ramp_min_restart_ms=ramp_min_restart_ms,
            )

        now_ns = utc_now_ns()
        edge_ids: set[str] = set()
        other_ids: set[str] = set()
        selected_ids: set[str] = set()
        edge_entries = read_lb_windows(
            edge_windows,
            label="edge_lb",
            expected_backend=EDGE_BACKEND,
            own_backend_ids=edge_ids,
            other_backend_ids=other_ids,
            selected_ids=selected_ids,
            span_start_ms=wide_start_ms,
            span_end_ms=wide_end_ms,
            now_ns=now_ns,
        )
        other_entries = read_lb_windows(
            other_windows,
            label="other_lb",
            expected_backend=OTHER_BACKEND,
            own_backend_ids=other_ids,
            other_backend_ids=edge_ids,
            selected_ids=selected_ids,
            span_start_ms=wide_start_ms,
            span_end_ms=wide_end_ms,
            now_ns=now_ns,
        )
        edge_lb = summarize_lb(edge_entries)
        other_lb = summarize_lb(other_entries)
        (
            totals,
            pass_by_proc,
            journal_settles,
            active_pass_starts,
            journal_differs,
            systemd_start_ns_by_node,
        ) = read_journal(
            read_log_files(args.journal),
            start_ms=wide_start_ms,
            end_ms=wide_end_ms,
            nodes=nodes,
            journal_start_ms=journal_start_ms,
            narrow_start_ms=narrow_start_ms,
            narrow_end_ms=narrow_end_ms,
            require_compare_close=args.closing and not args.compare,
            closing=args.closing,
            reject_pre_start_restarts=args.scope == "pool" and args.start is not None,
            reject_pool_restarts=args.scope == "pool",
            restart_systemd_starts=restart_systemd_starts,
            release=args.release,
        )
        hold_ms: int | None = None
        hold_narrow_end_ms: int | None = None
        hold_totals: SpanTotals | None = None
        if args.scope == "pool" and args.weight > 0 and wide_end_ms > wide_start_ms + HOLD_MS:
            hold_ms = wide_start_ms + HOLD_MS
            hold_narrow_end_ms = min(narrow_end_ms, hold_ms)
            hold_procs = [proc for proc in sorted(active_pass_starts) if active_pass_starts[proc] < hold_ms]
            hold_totals = _sum_pass_totals(
                hold_procs,
                pass_by_proc,
                has_cut=totals.cut is not None,
                start_ms=wide_start_ms,
                end_ms=hold_ms,
                narrow_start_ms=narrow_start_ms,
                narrow_end_ms=hold_narrow_end_ms,
                end_label="H",
                narrow_end_label="B0" if hold_narrow_end_ms < hold_ms else "H",
            )
        compare: CompareSummary | None = None
        if args.compare:
            compare = read_compare(
                read_log_files(args.compare),
                start_ms=wide_start_ms,
                end_ms=wide_end_ms,
                nodes=nodes,
                pass_by_proc=pass_by_proc,
                journal_settles=journal_settles,
                active_pass_starts=active_pass_starts,
                journal_differs=journal_differs,
                closing=args.closing,
                systemd_start_ns_by_node=systemd_start_ns_by_node,
            )
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    has_apply_bounds = applied_pair is not None or next_applied_pair is not None
    report, exit_code = evaluate(
        weight=args.weight,
        configured_weight=args.configured_weight,
        start=report_start,
        end=report_end,
        scope=args.scope,
        pool_hours=pool_hours,
        nodes=nodes,
        edge_lb=edge_lb,
        other_lb=other_lb,
        totals=totals,
        journal_differs=journal_differs,
        compare=compare,
        previous_end=args.previous_end,
        closing=args.closing,
        applied=applied_pair,
        next_applied=next_applied_pair,
        handoff=handoff_value,
        ramp=ramp_pair,
        release=args.release,
        narrow_start=format_utc_ms(narrow_start_ms) if has_apply_bounds else None,
        narrow_end=format_utc_ms(narrow_end_ms) if has_apply_bounds else None,
        hold_totals=hold_totals,
        hold_at=format_utc_ms(hold_ms) if hold_ms is not None else None,
        hold_narrow_end=format_utc_ms(hold_narrow_end_ms) if hold_narrow_end_ms is not None else None,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
