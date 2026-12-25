"""Run a command while freezing it now and then, as a busy CI runner does.

GitHub's runners sometimes stop a whole test process for 2 to 7 seconds. A test
that gives something a few real seconds passes everywhere and fails there, once
in a while. Under this command it fails now:

    uv run python scripts/ci/stalls.py -- uv run python -m pytest -q tests/test_x.py

SIGSTOP freezes the command's process group, and SIGCONT wakes it; the wall
clock and every monotonic clock run on meanwhile. A test on a fake clock, or one
whose only real wait is a guard against a hang (tests/patience.py), notices
nothing.

With --changed-since REF it runs the test files that differ from REF, as
.github/workflows/stalls.yml does for a pull request: at most MOST of them, and
none of those that test_no_real_time.ALLOWED still excuses.
"""

from __future__ import annotations

import argparse
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

MOST = 40


def changed_tests(ref: str, seed: int) -> list[str]:
    from tests.test_no_real_time import ALLOWED

    names = subprocess.run(  # noqa: S603 - fixed git command
        ["git", "diff", "--diff-filter=AM", "--no-renames", "--name-only", ref, "HEAD", "--",  # noqa: S607
         ":(glob)tests/**/test_*.py"],
        cwd=ROOT, check=True, stdout=subprocess.PIPE, text=True,
    ).stdout.splitlines()
    excused = sorted(set(names) & ALLOWED.keys())
    files = sorted(set(names) - ALLOWED.keys())
    if excused:
        print(f"stalls: not run, they still wait in real time: {' '.join(excused)}")
    if len(files) > MOST:
        print(f"stalls: {MOST} of the {len(files)} changed test files, chosen by the seed")
        files = sorted(random.Random(seed).sample(files, MOST))  # noqa: S311
    return files


def run(command: list[str], *, stall: float, every: float, seed: int) -> int:
    chance = random.Random(seed)  # noqa: S311 - when to freeze a test run, not a secret
    child = subprocess.Popen(command, start_new_session=True)  # noqa: S603 - the caller's own command
    try:
        while True:
            try:
                return child.wait(timeout=chance.uniform(0.2, 2 * every))
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGSTOP)
                time.sleep(stall)
                os.killpg(child.pid, signal.SIGCONT)
    except BaseException:
        os.killpg(child.pid, signal.SIGCONT)
        os.killpg(child.pid, signal.SIGTERM)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a command while freezing it now and then")
    parser.add_argument("--stall", type=float, default=7.0, help="seconds of each freeze")
    parser.add_argument("--every", type=float, default=7.0, help="mean seconds between freezes")
    parser.add_argument("--seed", type=int, default=random.randrange(1_000_000))  # noqa: S311
    parser.add_argument("--changed-since", metavar="REF", help="run the test files changed since REF")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if args.changed_since:
        sys.path.insert(0, str(ROOT))
        files = changed_tests(args.changed_since, args.seed)
        if not files:
            print("stalls: no changed test file to run")
            return 0
        command = [sys.executable, "-m", "pytest", "-q", "-n", "4", "--dist", "loadgroup", "-rf", *files]
    if not command:
        parser.error("no command")
    print(f"stalls: {args.stall:g} s about every {args.every:g} s, --seed {args.seed}", flush=True)
    return run(command, stall=args.stall, every=args.every, seed=args.seed)


if __name__ == "__main__":
    sys.exit(main())
