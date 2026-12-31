"""Has every process of the router written the kinds of settle that it counted in a run of ours?

A process counts them in memory and writes a line once a minute
(src/trusted_router/services/shape_counts.py), in which `more=0` says that all of
its count was in it. So it has written all of a run once it has such a line after
its last settle of the run. One without is still behind, or it ended and lost them.

FILE is the read that docs/runbooks/fastpath-deploy.md gives ("Traffic of our own"):
the router's settles and those lines, each with its time and its process. The exit
code is 0 if every process has written all, 1 if one has not, and 2 for a file that
can't show it."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

LIMIT = 60000  # of the runbook's read, which leaves out the oldest when there are more
_LINE = re.compile(r"INFO trusted_router\.services\.shape_counts metric=settle_shapes more=([01]) counts=\{.+\}")


class Unusable(Exception):
    """What was read can't show it."""


def _time(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise ValueError("a time without its zone")
    return at.astimezone(UTC)


def behind(lines: Sequence[str], start: datetime, end: datetime) -> tuple[int, list[str]]:
    """How many processes settled from `start` to `end`, and what is wrong with each
    that hasn't written all of it."""
    if len(lines) >= LIMIT:
        raise Unusable(f"{LIMIT} lines or more: read a shorter time, or raise the limit here and there")
    settled: dict[str, datetime] = {}
    written: dict[str, list[tuple[datetime, bool]]] = {}
    for number, line in enumerate(lines, 1):
        try:
            when, process, took, text = line.split("\t")
            at = _time(when)
            if not process:
                raise ValueError("no process")
            if text:
                if (said := _LINE.fullmatch(text)) is None:
                    raise ValueError("a broken count")
                written.setdefault(process, []).append((at, said[1] == "0"))
            else:
                done = at + timedelta(seconds=float(took.removesuffix("s")))
                if start <= at <= end:
                    settled[process] = max(done, settled.get(process, done))
        except (ValueError, OverflowError) as error:
            raise Unusable(f"line {number}: {error}") from None
    if not settled:
        raise Unusable("no settle in that time")
    wrong = []
    for process, done in sorted(settled.items()):
        after = sorted(line for line in written.get(process, []) if line[0] > done)
        if not any(whole for _, whole in after):
            wrong.append(f"...{process[-12:]} settled until {done:%H:%M:%S} and " + (
                f"has more to write at {after[-1][0]:%H:%M:%S}" if after else "has written nothing since"))
    return len(settled), wrong


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("file", type=Path)
    parser.add_argument("--start", type=_time, required=True, help="when the run began, such as 2026-12-31T20:00:00Z")
    parser.add_argument("--end", type=_time, required=True, help="when its last settle was over")
    args = parser.parse_args(None if argv is None else list(argv))
    try:
        # A line of the read ends in LF alone, and not where a text of Unicode does.
        processes, wrong = behind([line for line in args.file.read_text().split("\n") if line], args.start, args.end)
    except (OSError, UnicodeError, Unusable) as error:
        print(f"not shown: {error}", file=sys.stderr)
        return 2
    print("\n".join([*wrong, f"{processes} processes settled then, {len(wrong)} of them have not written all"]))
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
