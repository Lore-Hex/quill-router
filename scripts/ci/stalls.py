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
none of those that test_no_real_time.ALLOWED excused at REF. It fails if the
change excuses more than REF did, and names the files whose tests were all
skipped here, for want of a database say, or left out by the default markers:
those it has not tried. The seed also says which file goes first, and with
--minutes N it stops after N: what was not reached is no failure, and the next
round starts with another file.
"""

from __future__ import annotations

import argparse
import ast
import os
import random
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

MOST = 12
# pytest's exit status when it collected without an error and ran no test: the
# default markers leave out every test of the changed files.
NOTHING_RAN = 5
# How a command ends that run() interrupted because its time was up: pytest with
# 2 once it wrote its report, any other as by Ctrl-C. It may also just have
# passed. 1 is not here: whether or not a report says so, something failed.
INTERRUPTED = frozenset({0, 2, NOTHING_RAN, -signal.SIGINT})


class OutOfTime(Exception):
    """The time was up; `status` is how the command ended."""

    def __init__(self, status: int) -> None:
        super().__init__(f"the time was up; the command ended with {status}")
        self.status = status


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, stdout=subprocess.PIPE, text=True)  # noqa: S603, S607


def excuses(source: str) -> dict[str, int]:
    """ALLOWED, as the source of tests/test_no_real_time.py states it."""
    return next(ast.literal_eval(node.value) for node in ast.parse(source).body
                if isinstance(node, ast.AnnAssign) and node.value is not None
                and ast.unparse(node.target) == "ALLOWED")


def allowed(ref: str) -> dict[str, int] | None:
    """ALLOWED at REF; None where that test does not exist yet."""
    shown = _git("show", f"{ref}:tests/test_no_real_time.py")
    return None if shown.returncode else excuses(shown.stdout)


def changed_tests(ref: str, seed: int, excused: dict[str, int]) -> list[str]:
    diff = _git("diff", "-z", "--diff-filter=AM", "--no-renames", "--name-only", ref, "HEAD", "--",
                ":(glob)tests/**/test_*.py")
    diff.check_returncode()
    names = set(filter(None, diff.stdout.split("\0")))
    files = sorted(names - excused.keys())
    if left := sorted(names & excused.keys()):
        print(f"stalls: not run, they still wait in real time: {' '.join(left)}")
    if len(files) > MOST:
        print(f"stalls: {MOST} of the {len(files)} changed test files, chosen by the seed")
    return random.Random(seed).sample(files, min(MOST, len(files)))  # noqa: S311 - which to try, not a secret


def _cases(report: Path) -> list[ET.Element]:
    if not report.exists():  # stopped before pytest had begun
        return []
    return list(ET.parse(report).iter("testcase"))  # noqa: S314 - written by the pytest run of main()


def failed(report: Path) -> bool:
    return any(case.find("failure") is not None or case.find("error") is not None for case in _cases(report))


def never_ran(report: Path, files: list[str]) -> list[str]:
    """The files of which pytest's JUnit report has no test that was not skipped."""
    cases = _cases(report)
    ran = {f"{case.get('classname')}." for case in cases if case.find("skipped") is None}
    modules = {file: file.removesuffix(".py").replace("/", ".") + "." for file in files}
    return [file for file, module in modules.items() if not any(name.startswith(module) for name in ran)]


def run(command: list[str], *, stall: float, every: float, seed: int, seconds: float = float("inf")) -> int:
    chance = random.Random(seed)  # noqa: S311 - when to freeze a test run, not a secret
    end = time.monotonic() + seconds
    child = subprocess.Popen(command, start_new_session=True)  # noqa: S603 - the caller's own command
    try:
        while True:
            if (left := end - time.monotonic()) <= 0:
                # As Ctrl-C does: pytest stops its workers and writes its report.
                child.send_signal(signal.SIGINT)
                raise OutOfTime(child.wait())
            try:
                return child.wait(timeout=min(left, chance.uniform(0.2, 2 * every)))
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGSTOP)
                time.sleep(stall)
                os.killpg(child.pid, signal.SIGCONT)
    except OutOfTime:
        raise
    except BaseException:
        os.killpg(child.pid, signal.SIGCONT)
        os.killpg(child.pid, signal.SIGTERM)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a command while freezing it now and then")
    parser.add_argument("--stall", type=float, default=7.0, help="seconds of each freeze")
    parser.add_argument("--every", type=float, default=7.0, help="mean seconds between freezes")
    parser.add_argument("--seed", type=int, default=random.randrange(1_000_000))  # noqa: S311
    parser.add_argument("--minutes", type=float, default=float("inf"), help="stop after so many")
    parser.add_argument("--changed-since", metavar="REF", help="run the test files changed since REF")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if args.changed_since:
        now = allowed("HEAD") or {}
        before = allowed(args.changed_since)
        if before is None:
            before = now
        if more := sorted(name for name, count in now.items() if count > before.get(name, 0)):
            print(f"::error::test_no_real_time.ALLOWED may only shrink; it grew for {' '.join(more)}")
            return 1
        files = changed_tests(args.changed_since, args.seed, before)
        if not files:
            print("stalls: no changed test file to run")
            return 0
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.xml"
            command = [sys.executable, "-m", "pytest", "-q", "-n", "4", "--dist", "loadgroup", "-rf",
                       "--timeout=0",  # which counts the time frozen too
                       f"--junitxml={report}", *files]
            print(f"stalls: {args.stall:g} s about every {args.every:g} s, --seed {args.seed}", flush=True)
            try:
                status = run(command, stall=args.stall, every=args.every, seed=args.seed, seconds=60 * args.minutes)
            except OutOfTime as late:
                print(f"::notice::stopped after {args.minutes:g} minutes, {len(_cases(report))} tests tried")
                if late.status not in INTERRUPTED:
                    print(f"::error::pytest ended with {late.status}")
                    return 1
                return int(failed(report))
            if status == NOTHING_RAN:
                status = 0
            if status == 0 and (skipped := never_ran(report, files)):
                print(f"::warning::not tried under stalls, every test was skipped or deselected here: {' '.join(skipped)}")
            return status
    if not command:
        parser.error("no command")
    print(f"stalls: {args.stall:g} s about every {args.every:g} s, --seed {args.seed}", flush=True)
    try:
        return run(command, stall=args.stall, every=args.every, seed=args.seed, seconds=60 * args.minutes)
    except OutOfTime as late:
        return late.status


if __name__ == "__main__":
    sys.exit(main())
