#!/usr/bin/env python3
"""Say whether a comparison left nothing out of a day, and what it found
(docs/design/fast-admission-terminals.md, section 8.1, "A day that counts").

Each process that compares counts every request in the comparison's scope as it
arrives, and by one word as it ends, and writes its totals since it started, whole,
once a minute, and with last=1 once its last request has ended:

    metric=<what> process=<hex> last=<0|1> at_ms=<epoch> totals={"arrived":<n>,"<word>":<n>,...}

Those counted apart, by a reason that leaves the request to be looked up, have a line
of their own, numbered among their process's of that word:

    fastpath.heartbeat_rules_apart process=<hex> end=<word> number=<n> authorization_id=<id> ...
    fastpath.settle_apart process=<hex> end=<word> number=<n> authorization_id=<id>

This reads both, from files or standard input, with anything before them on their
lines. Have the log of ten minutes before the day to ten minutes after it:

    python3 scripts/fastpath/comparison_day.py --of heartbeat --start 2026-12-28T10:30:00Z LOG...

A process's day is the difference between its last line from before the day and the
first from after it by which everything that arrived had ended, or its line with
last=1. Of that, only what ended between two of its lines from within the day counts
towards the thousand. One whose lines stop without either was ended by force, and is
named: look up in the platform's log what ended it. If that is nothing that a request
compared did, say so with --explained and the process; five at most. An instance that
started and has no line at all is another of these, and nothing here can name it.

It prints what it found as JSON, with the authorizations of those counted apart in
the file that --apart names, one a line. It exits 1 if something is not accounted
for, a request differs or failed, or fewer than a thousand were compared. What else
the day needs, that section says.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fileinput
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

LEAST = 1000
FORCED = 5
# Every ten minutes of the day, each process that serves reports (section 8.1).
SILENT = 600_000
COMPARED = ("same", "differs")
METRIC = {"heartbeat": "heartbeat_rules", "settle": "edge_settles"}
APART_LINE = {"heartbeat": "fastpath.heartbeat_rules_apart", "settle": "fastpath.settle_apart"}
# The words that have a line each. Of a word with a reason after a dot, what is before it.
APART = {
    "heartbeat": ("no_verdict", "decided", "other_sequence", "not_asked"),
    "settle": ("undecided", "unanswered", "lost", "expired", "no_verdict", "gap", "failed"),
}
TOTALS = re.compile(r"metric=(\w+) process=([0-9a-f]+) last=([01]) at_ms=(\d+) totals=(\{[^{}]*\})")
ONE_APART = re.compile(r"(fastpath\.\w+_apart) process=([0-9a-f]+) end=(\S+) number=(\d+) authorization_id=(\S+)")


class Line(NamedTuple):
    """A process's totals as it wrote them."""

    at: int
    last: bool
    totals: dict[str, int]

    @property
    def open(self) -> int:
        """How many had arrived and not ended."""
        return 2 * self.totals.get("arrived", 0) - sum(self.totals.values())


def read(lines: Iterable[str], of: str) -> tuple[dict[str, list[Line]], dict[tuple[str, str], dict[int, str]]]:
    """Each process's totals in order, and the authorizations counted apart by
    process, word and number."""
    said: dict[str, set[tuple[int, bool, str]]] = defaultdict(set)
    apart: dict[tuple[str, str], dict[int, str]] = defaultdict(dict)
    for text in lines:
        for metric, process, last, at, totals in TOTALS.findall(text):
            if metric == METRIC[of]:
                said[process].add((int(at), last == "1", totals))
        for which, process, word, number, authorization in ONE_APART.findall(text):
            if which == APART_LINE[of]:
                apart[process, word][int(number)] = authorization
    return {
        process: sorted((Line(at, last, json.loads(totals)) for at, last, totals in found), key=lambda one: (one.at, one.last))
        for process, found in said.items()
    }, apart


def of_the_day(lines: list[Line], start: int, end: int) -> tuple[dict[str, int], Line, bool]:
    """What a process had before its day, the line that its day ends with, and
    whether that one has everything."""
    before = [line.totals for line in lines if line.at <= start]
    for line in lines:
        if not line.open and (line.last or line.at >= end):
            return (before[-1] if before else {}), line, True
    return (before[-1] if before else {}), lines[-1], False


def surely_within(lines: list[Line], start: int, end: int) -> int:
    """How many comparisons of the day's own requests ended between the first and the
    last of its lines within the day: those in flight by the first are left out,
    since they may have arrived before."""
    within = [line for line in lines if start <= line.at <= end]
    if not within:
        return 0
    first, last = within[0], within[-1]
    return max(0, sum(last.totals.get(word, 0) - first.totals.get(word, 0) for word in COMPARED) - first.open)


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
    lines: Iterable[str], of: str, start: int, end: int, explained: Sequence[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    """What the day from `start` to `end`, in milliseconds, came to, and the
    authorizations of the requests counted apart."""
    ends: Counter[str] = Counter()
    faults: list[str] = []
    apart: set[str] = set()
    forced: dict[str, int] = {}
    processes = arrived = compared = 0
    totals, numbered = read(lines, of)
    for process, said in sorted(totals.items()):
        had, close, whole = of_the_day(said, start, end)
        if close.at < start:
            continue
        if close.open:
            faults.append(f"process {process} has {close.open} at {close.at} that arrived and did not end")
        if not whole and close.at < end:
            forced[process] = close.at
        faults += faults_of(process, said, start, end)
        compared += surely_within(said, start, end)
        came = {word: n - had.get(word, 0) for word, n in close.totals.items() if n > had.get(word, 0)}
        arrived += came.pop("arrived", 0)
        processes += bool(came)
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
    for process, word in sorted(numbered):
        if process not in totals:
            faults.append(f"process {process} has a line of {word} and no totals")
    if len(forced) > FORCED:
        faults.append(f"{len(forced)} processes were ended by force, more than {FORCED}")
    unexplained = {process: at for process, at in forced.items() if process not in explained}
    wrong = {word: n for word, n in ends.items() if word == "differs" or word.split(".")[0] == "failed"}
    whole = not faults and not unexplained
    return {
        "of": of, "processes": processes, "arrived": arrived, "compared": compared, "ends": dict(sorted(ends.items())),
        "faults": len(faults), "first_of_them": faults[:20], "ended_by_force": forced, "unexplained": sorted(unexplained), "wrong": wrong,
        "apart": len(apart), "whole": whole, "counts": whole and not wrong and compared >= LEAST,
    }, sorted(apart)


def milliseconds(text: str) -> int:
    at = dt.datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise argparse.ArgumentTypeError("a time needs its zone")
    return int(at.timestamp() * 1000)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--of", choices=sorted(APART), required=True)
    parser.add_argument("--start", type=milliseconds, required=True)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--apart", type=Path)
    parser.add_argument("--explained", action="append", default=[], metavar="PROCESS")
    parser.add_argument("logs", nargs="*")
    args = parser.parse_args(argv)
    with fileinput.input(args.logs, encoding="utf-8") as lines:
        found, apart = day(lines, args.of, args.start, args.start + args.hours * 3_600_000, args.explained)
    if args.apart:
        args.apart.write_text("".join(f"{one}\n" for one in apart), encoding="utf-8")
    print(json.dumps(found, indent=2))
    return 0 if found["counts"] else 1


if __name__ == "__main__":
    sys.exit(main())
