"""Reads what closes off a counted day, or a size of a step, out of lines taken
from the logs (docs/design/fast-admission-terminals.md, section 8, step 7 and
section 8.1; docs/runbooks/fastpath-deploy.md, "Closing off a day, or a size").

    close_off.py windows --from S --through R [--day-end E] [--of N] [--too-large N] FILE
    close_off.py held-back --from S --to E [--short N] [--need N] FILE

`windows` reads the record comparer's lines, one for each ten minutes of
settles, each with the time of its log entry before a tab:

    gcloud logging read ... --format='value(timestamp,jsonPayload.MESSAGE)'

Every window from the one S is in to the one R is in counts. Each counts once,
by the last of its lines that say `complete=true`, and one with no such line
is missing. What is wrong is summed over them all; what there is, the settles
compared and those timed, over those before `--day-end` alone. A record that
Python sent short was not compared, and there may be none but those that a
service named as too large: `--too-large` says how many were.

`held-back` reads the lines of the routers' `settle_held_back` totals. A
process writes its totals whole each minute, so what it counted between two of
its lines is their difference. For each process that is from its first line at
or after S to its last before E, which leaves out what it counted before
the one and after the other: the sum is no more than was held back in that
time, and a line that the read lost only lowers it.

A line that begins as one of the kind asked for and is not one whole, or says
what cannot be, refuses the read (exit 2): nothing is summed around it. Exit 1
is a read that was made and does not pass; 0 is one that does.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections.abc import Iterable, Sequence
from typing import Any

WINDOW_SECONDS = 600
WINDOW_MARK = "fastpath record compare: window_start="
# fastpath/internal/auditor/compare.go, CompareSummaryLine: its fields, in order.
COUNTS = (
    "settles", "compared", "equal", "differing", "diff_fields", "harmless", "harmless_names",
    "record_missing", "row_missing", "short", "reaps", "refunds", "releases", "timed", "untimed",
    "over_30s", "over_2m", "p99_ms", "max_ms", "short_timed", "short_over_30s", "short_load", "untold",
)  # fmt: skip
WORDS = ("diff_fields", "harmless_names")
INSTANT = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
WINDOW_LINE = re.compile(
    rf"fastpath record compare: window_start=(?P<window_start>{INSTANT}) window_end=(?P<window_end>{INSTANT}) "
    + " ".join(rf"{name}=(?P<{name}>\S+)" if name in WORDS else rf"{name}=(?P<{name}>\d+)" for name in COUNTS)
    + r" complete=(?P<complete>true|false)"
)
ENTRY_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z")
# What is wrong, wherever in the windows that count it is.
WRONG = ("differing", "record_missing", "row_missing", "untimed", "over_2m")
# A difference that any of a window's lines has is one to explain, though a
# later line has it no more.
ANY_LINE = ("differing", "record_missing", "row_missing")

HELD_BACK_MARK = "metric=settle_held_back"
# src/trusted_router/services/shape_counts.py, RunningTotals.flush.
HELD_BACK_LINE = re.compile(
    r"INFO trusted_router\.services\.shape_counts metric=settle_held_back process=(?P<process>[0-9a-f]{16}) "
    r"last=(?P<last>[01]) at_ms=(?P<at_ms>\d{1,15}) totals=(?P<totals>\{.*\})"
)
HELD_BACK_NAME = "step=8"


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
        if not tab or not ENTRY_TIME.fullmatch(entry):
            raise Refused(f"line {number}: no time of its log entry before a tab")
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
        if fields["timed"] + fields["untimed"] != fields["settles"]:
            raise Refused(f"line {number}: timed and untimed are not its settles")
        if fields["short_load"] > fields["short"] or fields["short_timed"] > fields["timed"]:
            raise Refused(f"line {number}: more of a part than of its whole")
        if fields["short_over_30s"] > min(fields["over_30s"], fields["short_timed"]):
            raise Refused(f"line {number}: more of a part than of its whole")
        if fields["complete"] and (
            fields["settles"]
            != fields["compared"] + fields["record_missing"] + fields["row_missing"] + fields["short"]
            or fields["compared"] != fields["equal"] + fields["harmless"] + fields["differing"]
        ):
            raise Refused(f"line {number}: a complete window whose counts do not add up")
        # The entry's time orders a window's lines: a fraction of any length
        # sorts as text once it is filled to nine digits.
        whole, _, fraction = entry[:-1].partition(".")
        windows.setdefault(start, []).append((f"{whole}.{fraction:0<9}", fields))
    return windows


def close_windows(
    windows: dict[dt.datetime, list[tuple[str, dict[str, Any]]]],
    *,
    start: dt.datetime,
    through: dt.datetime,
    day_end: dt.datetime | None = None,
    of: int | None = None,
    too_large: int = 0,
) -> dict[str, Any]:
    if through < start:
        raise Refused("--through is before --from")
    if day_end is not None and not start < day_end <= through:
        raise Refused("--day-end is not after --from and at or before --through")
    numbers = [name for name in COUNTS if name not in WORDS]
    sums = dict.fromkeys(numbers, 0)
    in_day = dict.fromkeys(("settles", "compared", "timed", "short_timed"), 0)
    missing: list[str] = []
    explain: list[dict[str, Any]] = []
    counted = 0
    at = window_of(start)
    last = window_of(through)
    while at <= last:
        counted += 1
        lines = sorted(windows.get(at, []), key=lambda line: line[0])
        complete = [fields for _, fields in lines if fields["complete"]]
        for name in ANY_LINE:
            most = max((fields[name] for _, fields in lines), default=0)
            if most:
                explain.append({"window": _stamp(at), "field": name, "most": most})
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
    late = sums["over_30s"] - sums["short_over_30s"]
    python_short = sums["short"] - sums["short_load"]
    whole = of if of is not None else in_day["timed"] - in_day["short_timed"]
    faults = [f"{len(missing)} windows have no complete line"] if missing else []
    faults += [f"{name}={sums[name]}" for name in WRONG if sums[name]]
    faults += [f"{len(explain)} differences in a line of a window to explain"] if explain else []
    if too_large > python_short:
        raise Refused(f"--too-large is {too_large}, and Python sent {python_short} short")
    if python_short > too_large:
        faults.append(
            f"short is {python_short} more than short_load"
            + (f", of which {too_large} were too large" if too_large else "")
        )
    if whole <= 0:
        faults.append("nothing to take the share that was ready in time of")
    elif late * 100 > whole:
        faults.append(f"{late} of {whole} were ready after 30 seconds: more than a hundredth")
    return {
        "from": _stamp(window_of(start)),
        "through": _stamp(last),
        "windows": counted,
        "missing": missing,
        "sums": sums,
        "in_day": in_day,
        "late": late,
        "of": whole,
        "python_short": python_short,
        "explain": explain,
        "faults": faults,
    }


def read_held_back(lines: Iterable[str]) -> dict[str, list[tuple[int, bool, dict[str, int]]]]:
    """Each process's lines, as (its time, whether its last, its totals), by time."""
    processes: dict[str, set[tuple[int, bool, str]]] = {}
    for number, raw in enumerate(lines, 1):
        line = raw.rstrip("\n")
        if HELD_BACK_MARK not in line:
            continue
        found = HELD_BACK_LINE.fullmatch(line)
        if not found:
            raise Refused(f"line {number}: not one whole line of the totals")
        try:
            totals = json.loads(found["totals"])
        except ValueError as exc:
            raise Refused(f"line {number}: totals that are not JSON") from exc
        if not isinstance(totals, dict) or not all(
            type(count) is int and count >= 0 for count in totals.values()
        ):
            raise Refused(f"line {number}: totals that are not counts by name")
        # As text, so that the same line read twice is one.
        processes.setdefault(found["process"], set()).add(
            (int(found["at_ms"]), found["last"] == "1", json.dumps(totals, sort_keys=True))
        )
    out: dict[str, list[tuple[int, bool, dict[str, int]]]] = {}
    for process, seen in processes.items():
        # By time, and two of one millisecond by how much they have: the
        # totals only grow, so that is the order they were written in.
        ordered = sorted(
            ((at, last, json.loads(text)) for at, last, text in seen),
            key=lambda line: (line[0], sum(line[2].values())),
        )
        for (_, _, before), (_, _, after) in zip(ordered, ordered[1:], strict=False):
            if any(after.get(name, 0) < count for name, count in before.items()):
                raise Refused(f"process {process}: totals that fall")
        out[process] = ordered
    return out


def close_held_back(
    processes: dict[str, list[tuple[int, bool, dict[str, int]]]],
    *,
    start: dt.datetime,
    end: dt.datetime,
    short: int = 0,
    need: int = 10,
    name: str = HELD_BACK_NAME,
) -> dict[str, Any]:
    if end <= start:
        raise Refused("--to is not after --from")
    if short < 0 or need < 0:
        raise Refused("--short and --need are counts")
    first_ms, last_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    held = counted = 0
    for lines in processes.values():
        # A line's time is cut to the millisecond, so one of the end's own
        # millisecond may be of after it.
        within = [totals for at, _, totals in lines if first_ms <= at < last_ms]
        if len(within) >= 2:
            counted += 1
            held += within[-1].get(name, 0) - within[0].get(name, 0)
    compared = held - short
    faults = [] if compared >= need else [f"{compared} held back and compared at least, of {need} needed"]
    return {
        "from": _stamp(start),
        "to": _stamp(end),
        "processes": len(processes),
        "counted_processes": counted,
        "held_back_at_least": held,
        "short": short,
        "compared_at_least": compared,
        "need": need,
        "faults": faults,
    }


def _count(text: str) -> int:
    if not re.fullmatch(r"\d{1,12}", text):
        raise argparse.ArgumentTypeError(f"not a count: {text!r}")
    return int(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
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
    held.add_argument("--need", type=_count, default=10)
    held.add_argument("file")
    args = parser.parse_args(argv)
    try:
        with open(args.file, encoding="utf-8", errors="strict") as fh:
            lines = fh.read().split("\n")
        if args.command == "windows":
            result = close_windows(
                read_windows(lines),
                start=instant(args.start),
                through=instant(args.through),
                day_end=instant(args.day_end) if args.day_end else None,
                of=args.of,
                too_large=args.too_large,
            )
        else:
            result = close_held_back(
                read_held_back(lines),
                start=instant(args.start),
                end=instant(args.to),
                short=args.short,
                need=args.need,
            )
    except (Refused, OSError, UnicodeDecodeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return 1 if result["faults"] else 0


if __name__ == "__main__":
    sys.exit(main())
