"""Divide the test suite among CI's shards by file.

pytest-split divides a suite after pytest has collected it, so every worker of
every shard imported all 1,500 test files to run its few: four of a shard's 17
to 25 minutes (runs 51728338257 and 51731346471, 2026-12-25). It also spread one
file's tests over the shards, and each of them then built the same costly
fixture: three shards scanned the whole repository for one test each.

Here a shard is a list of files, chosen before pytest starts, and it collects
only those (`--ci-file`). Each file is in exactly one shard, except a file too heavy for one
(HEAVIEST), which is divided by test among several: pytest gets
`--ci-part FILE=K/N`, and shard_plugin.py keeps part K. Files and tests are
placed by their recorded weights (.test_durations), the heaviest first, each in
the lightest place. A stale or missing weight costs balance, never a test: the
files come from the tree and the tests from pytest's collection.

Command line (ci.yml writes its one line of output to $GITHUB_ENV):

    python3 scripts/ci/shard_files.py --shard 3/20 --weights .test_durations
        [--without-heavy] [--under DIR] [--except FILE] [FILE ...]

scripts/ci/shard_plugin.py, a pytest plugin, reads the options that line holds.
"""

from __future__ import annotations

import argparse
import math
import os.path
import statistics
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.merge_shard_durations import read_durations
from scripts.ci.shard_common import WORKERS, cost, fraction

# The share of a shard one piece of a file may fill. Half leaves the greedy
# placement room to even the shards out.
HEAVIEST = 0.5
# Seconds a file costs whatever its tests take: importing it in each worker.
PER_FILE = 1.0
# Test-seconds a shard of a selection holds: every worker for four minutes,
# about what a shard of the whole suite does.
SHARD_SECONDS = WORKERS * 240.0


@dataclass(frozen=True)
class Piece:
    """A whole file (1 of 1), or part `part` of the `parts` it is divided into."""

    path: str
    part: int
    parts: int
    weight: float


def file_weights(files: Iterable[str], durations: Mapping[str, float]) -> dict[str, float]:
    known: dict[str, float] = {}
    for nodeid, seconds in durations.items():
        path = nodeid.split("::", 1)[0]
        known[path] = known.get(path, 0.0) + cost(nodeid, seconds)
    files = list(files)
    usual = statistics.median([known[path] for path in files if path in known] or [1.0])
    return {path: known.get(path, usual) + PER_FILE for path in files}


def parts_of(pieces: float, tests: int, shards: int) -> int:
    """How many parts a file has that weighs as much as `pieces` of the
    heaviest. Parts for most of the shards are parts for all of them: no other
    file could fill the shards that got none. No more parts than tests: the
    rest would hold none."""
    parts = math.ceil(pieces)
    return max(1, min(shards if parts > shards / 2 else parts, tests))


def plan(files: Sequence[str], durations: Mapping[str, float], shards: int) -> list[list[Piece]]:
    """The pieces of each shard, at least one each: without --ci-file, pytest
    would run the whole suite. Every file is in the plan whole, once: in one
    shard, or as all its parts in as many different shards."""
    if len(set(files)) != len(files) or not files:
        raise ValueError("the shards need at least one test file, and each only once")
    weights = file_weights(files, durations)
    tests = Counter(nodeid.split("::", 1)[0] for nodeid in durations)
    most = max(sum(weights.values()) / shards * HEAVIEST, 1.0)
    pieces = [Piece(path, part, parts, weight / parts)
              for path, weight in weights.items()
              for parts in [parts_of(weight / most, tests[path], shards)]
              for part in range(1, parts + 1)]
    placed: list[list[Piece]] = [[] for _ in range(shards)]
    loads = [0.0] * shards
    for piece in sorted(pieces, key=lambda piece: (-piece.weight, piece.path, piece.part)):
        at = min((index for index in range(shards) if all(other.path != piece.path for other in placed[index])),
                 key=lambda index: (loads[index], index))
        placed[at].append(piece)
        loads[at] += piece.weight
    if not all(placed):
        # Few files, and records of too few tests to divide them by: lost, or
        # from before the tests were written. Every shard takes a part of
        # every file then, which needs no record. A part may hold no test:
        # shard_plugin.py lets such a shard pass.
        return [[Piece(path, part, shards, weights[path] / shards) for path in files] for part in range(1, shards + 1)]
    return placed


def shards_for(files: Sequence[str], durations: Mapping[str, float], most: int) -> int:
    """How many shards a selection of test files needs: enough for its weight,
    and never more than it has files to fill."""
    weight = sum(file_weights(files, durations).values())
    return max(1, min(most, len(files), math.ceil(weight / SHARD_SECONDS)))


def arguments(pieces: Iterable[Piece], shard: tuple[int, int], weights: str) -> list[str]:
    """pytest's arguments for one shard: options that name its files, and the
    directory that holds them. For a file given as an argument of its own,
    pytest lists the file's directory again. With 1,500 files in tests/ that
    took a third of a second each time, 20 seconds in every worker of a shard
    of 64 files."""
    pieces = sorted(pieces, key=lambda piece: piece.path)
    return [f"--ci-shard={shard[0]}/{shard[1]}", f"--ci-weights={weights}",
            *(f"--ci-part={piece.path}={piece.part}/{piece.parts}" for piece in pieces if piece.parts > 1),
            *(f"--ci-file={piece.path}" for piece in pieces),
            os.path.commonpath([os.path.dirname(piece.path) for piece in pieces])]


def main(argv: list[str] | None = None) -> int:
    from scripts.ci.commit_scope import HEAVY_TESTS, SAFE_PATH, test_files

    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--shard", type=fraction, required=True, metavar="K/N")
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--without-heavy", action="store_true", help="leave out the files test-heavy runs")
    parser.add_argument("--under", default="tests", metavar="DIR", help="take the default files from DIR")
    parser.add_argument("--except", dest="without", action="append", default=[], metavar="FILE",
                        help="leave out FILE, which must exist")
    parser.add_argument("files", nargs="*", help="default: every test file under DIR")
    args = parser.parse_args(argv)
    if linked := [found for at, names, _ in os.walk(args.under) for name in names
                  if os.path.islink(found := os.path.join(at, name))]:
        # pytest goes into them, test_files() does not.
        print(f"::error title=Test shards::directories that are links: {linked}", file=sys.stderr)
        return 1
    files = args.files or [path for path in test_files(Path(".")) if path.startswith(f"{args.under}/")]
    left_out = {*args.without, *(HEAVY_TESTS if args.without_heavy else ())}
    if stale := [path for path in args.without if path not in files]:
        print(f"::error title=Test shards::--except names files that are not there: {stale}", file=sys.stderr)
        return 1
    files = [path for path in files if path not in left_out]
    unsafe = [path for path in files if not SAFE_PATH.fullmatch(path)]
    absent = [path for path in files if not Path(path).is_file()]
    if unsafe or absent or not files:
        print(f"::error title=Test shards::no test files, or unusable ones: {unsafe or absent}", file=sys.stderr)
        return 1
    pieces = plan(files, read_durations(args.weights), args.shard[1])[args.shard[0] - 1]
    print(" ".join(arguments(pieces, args.shard, args.weights.as_posix())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
