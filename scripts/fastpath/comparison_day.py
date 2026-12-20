#!/usr/bin/env python3
"""Say whether a comparison left nothing out of a day, and what it found
(docs/design/fast-admission-terminals.md, section 8.1, "A day that counts").

Whichever compares writes two lines for each request in the comparison's scope,
as it arrives and as it ends, with its number in that process's count from 1:

    fastpath.comparison_arrived of=<what> process=<hex> number=<n>
    fastpath.comparison_ended of=<what> process=<hex> number=<n> arrived_ms=<epoch> ... end=<word>

This reads them, from files or standard input, with anything before them on their
lines. Have the log of ten minutes before the day to ten minutes after it, each line
once. A request is of the day that it arrived in. For each process that had one,
every number from its first of the day to its last has both lines, once each, and
the first is 1 unless the one before it arrived before the day. A process that was
idle for longer than ten minutes before the day is named with the number whose last
line is wanted too, to add to the logs:

    python3 scripts/fastpath/comparison_day.py --of heartbeat --start 2026-12-28T10:30:00Z LOG...

It prints what it found as JSON, with the authorizations of those counted apart in
the file that --apart names, one a line, whose end in the lease's books is to be
looked at. It exits 1 if a line is missing or written twice, a request differs or
failed, or fewer than a thousand were compared. What else the day needs, that
section says.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fileinput
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

LEAST = 1000
COMPARED = ("same", "differs")
# What ends a request with no comparison and leaves its stream to be looked up in
# the lease's books: step 12's gate asks that of heartbeats.
APART = {"heartbeat": ("no_verdict", "decided", "other_sequence", "not_asked"), "settle": ()}
LINE = re.compile(
    r"fastpath\.comparison_(?P<which>arrived|ended) of=(?P<of>\w+) process=(?P<process>[0-9a-f]+) "
    r"number=(?P<number>\d+)(?: arrived_ms=(?P<at>\d+) authorization_id=(?P<id>\S+)(?: seq=\d+)? end=(?P<end>\S+))?"
)


def read(lines: Iterable[str], of: str) -> dict[str, dict[str, dict[int, list[tuple[int, str, str]]]]]:
    """Each process's lines, by which of the two they are and by number."""
    found: dict[str, dict[str, dict[int, list[tuple[int, str, str]]]]] = defaultdict(
        lambda: {"arrived": defaultdict(list), "ended": defaultdict(list)}
    )
    for line in lines:
        for said in LINE.finditer(line):
            if said["of"] != of or (said["which"] == "ended") != (said["end"] is not None):
                continue
            found[said["process"]][said["which"]][int(said["number"])].append(
                (int(said["at"] or 0), said["id"] or "", said["end"] or "")
            )
    return found


def day(lines: Iterable[str], of: str, start: int, end: int) -> tuple[dict[str, Any], list[str]]:
    """What the day from `start` to `end`, in milliseconds, came to, and the
    authorizations of the requests counted apart."""
    ends: Counter[str] = Counter()
    faults: list[str] = []
    apart: set[str] = set()
    processes = arrived = 0
    for process, said in sorted(read(lines, of).items()):
        at = {number: one[0][0] for number, one in said["ended"].items()}
        before = [number for number, when in at.items() if when < start]
        within = [number for number, when in at.items() if start <= when < end]
        after = [number for number, when in at.items() if when >= end]
        # Requests are numbered as they arrive. So the day's are those after the last
        # from before it, and before the first from after it: one of them with
        # no second line has no time of its own. Two that arrive together can have
        # their numbers the other way round, hence by the day's own too.
        numbers = {*said["arrived"], *said["ended"]} - set(before) - set(after)
        earlier = [n for n in before if not within or n < min(within)]
        lowest = min([*numbers, *after], default=1)
        first = max(earlier) + 1 if earlier else lowest
        if not earlier and lowest > 1:
            faults.append(f"process {process} begins at number {lowest}: the line that ended {lowest - 1} is wanted")
        last = max([*numbers, *within], default=0)
        if after:
            last = max([min(after) - 1, *within])
        if last < first:
            continue
        processes += 1
        for number in range(first, last + 1):
            if number in before or number in after:
                continue
            counts = len(said["arrived"].get(number, ())), len(said["ended"].get(number, ()))
            arrived += 1
            if counts != (1, 1):
                faults.append(f"process {process} number {number}: {counts[0]} arrived, {counts[1]} ended")
            for _, authorization, word in said["ended"].get(number, ())[:1]:
                ends[word] += 1
                if word in APART[of]:
                    apart.add(authorization)
    compared = sum(ends[word] for word in COMPARED)
    wrong = {word: n for word, n in ends.items() if word == "differs" or word.split(".")[0] == "failed"}
    return {
        "of": of, "processes": processes, "arrived": arrived, "compared": compared, "ends": dict(sorted(ends.items())),
        "lines_missing_or_twice": len(faults), "first_of_them": faults[:20], "wrong": wrong, "apart": len(apart),
        "whole": not faults, "counts": not faults and not wrong and compared >= LEAST,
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
    parser.add_argument("logs", nargs="*")
    args = parser.parse_args(argv)
    with fileinput.input(args.logs, encoding="utf-8") as lines:
        found, apart = day(lines, args.of, args.start, args.start + args.hours * 3_600_000)
    if args.apart:
        args.apart.write_text("".join(f"{one}\n" for one in apart), encoding="utf-8")
    print(json.dumps(found, indent=2))
    return 0 if found["counts"] else 1


if __name__ == "__main__":
    sys.exit(main())
