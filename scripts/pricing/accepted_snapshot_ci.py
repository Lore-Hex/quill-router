"""Wait for an accepted price snapshot's own exact-SHA ci.yml run.

The hourly refresh (.github/workflows/refresh-prices.yml) may publish a
data-only snapshot on the strength of its CI run on an earlier main: the
snapshot commit is carried onto main's newer head and pushed at once instead
of starting a new 20-minute CI run that main's next merge would cancel again
(the publication step's comment lists the rules). The carried SHA itself
has had no CI run yet, so right after the push the step dispatches one on the
refresh branch, and this step waits for it:

* deploy.yml's gate-on-ci never deploys a SHA without a green push or
  dispatch ci.yml run of that exact SHA, so this run is what lets the
  snapshot roll out at all;
* a red run means main holds a combination of code and data that fails its
  tests. Nothing deploys it, but every later commit inherits it, so this step
  fails the refresh run loudly (the refresh-failed alert fires) and says how
  to revert.

One rerun of only the failed jobs absorbs a single flaky shard, or one cut
off at its time limit, as the snapshot's own CI poll does. The run is found
by the refresh branch and the exact SHA, then polled by id.

    python3 -m scripts.pricing.accepted_snapshot_ci --repo OWNER/NAME --sha SHA --branch BRANCH \
        [--job-started UPTIME_SECONDS --deadline-minutes MINUTES]

With --deadline-minutes (the refresh job's own time limit, less room for the
steps after this one, counted from --job-started), the wait stops by then as
it does at TIMEOUT_SECONDS: the run is cancelled and the refresh fails,
before the job's timeout could cut the wait off and leave the run going.
Every gh call is bounded to GH_TIMEOUT_SECONDS, so the wait ends at most two
of them after the deadline: one started just before it, then the cancel. (A
rerun still being looked for then is waited for first; its search ends by
the deadline, see below.)

No wall clock is read: one can step back or forward. The job's start comes
in as the machine's uptime then (/proc/uptime, CLOCK_BOOTTIME, which never
steps; the workflow's first step records it), so the time left is read once
against the same clock, and from there every limit is measured on
time.monotonic within this process. An uptime that cannot be read leaves no
time: the wait stops at once, as at the deadline.

Every rerun is looked for until FIND_SECONDS after its request returned,
however the request ended: one that fails or times out may still have
reached GitHub, and one that succeeded can still list its attempt late. It
is waited for (and cancelled at the time limit) if it shows up; if it does
not, the refresh fails, the run cancelled once more in case the rerun starts
late. A rerun is requested only while the request and that search both end
before the time limit (RERUN_RESERVE_SECONDS): GitHub refuses to cancel a run
whose latest attempt has completed, so a limit reached while the failed
attempt was still the latest could not stop a rerun that started after it.
For the same reason the time limit waits while the search goes on: a
request that returns a little past its bound can end the search seconds
after the limit.

Exit 0 when the run concluded success, 1 otherwise. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

CI_WORKFLOW = "ci.yml"
POLL_SECONDS: float = 15
# The accepted SHA is on main, so its run is the complete matrix, unless the
# commit under it has passed its own (.github/workflows/ci.yml): 31 minutes
# at the median and 55 at most on 2026-12-21/25; a rerun of one shard about 12 more.
TIMEOUT_SECONDS: float = 90 * 60
# The dispatch was made just before this step: a run not listed by then never will be.
# A requested rerun is looked for as long.
FIND_SECONDS: float = 10 * 60
# The bound on each gh call: a stalled one fails instead of holding the wait.
GH_TIMEOUT_SECONDS: float = 120
# The time a rerun needs left before the time limit: its request, then the
# search for its attempt.
RERUN_RESERVE_SECONDS: float = GH_TIMEOUT_SECONDS + FIND_SECONDS
RUN_FIELDS = "databaseId,headSha,status,conclusion,attempt"
# What one rerun may still turn green. A run with a job past its time limit
# concludes "cancelled"; the rerun restarts the jobs that were cut off.
RERUN_CONCLUSIONS = {"failure", "cancelled", "timed_out"}

# The pause and the clock (patched in tests).
_sleep = time.sleep
_now = time.monotonic
# The job's uptime clock; REFRESH_UPTIME_FILE stands in for it in tests.
UPTIME_FILE = "/proc/uptime"


def _uptime() -> float | None:
    """The machine's uptime in seconds (CLOCK_BOOTTIME), as the workflow's
    first step read it for the job's start; None if it cannot be read."""
    try:
        return float(Path(os.environ.get("REFRESH_UPTIME_FILE") or UPTIME_FILE).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def job_time_left(job_started: float | None, limit_seconds: float) -> float:
    """Seconds left of the refresh job's LIMIT_SECONDS, counted on the uptime
    clock from JOB_STARTED (from now when it is unknown). The time since the
    start is never below 0; an uptime that cannot be read leaves none."""
    now = _uptime()
    if now is None:
        print("accepted_snapshot_ci: could not read the uptime clock; no time is left", file=sys.stderr)
        return 0.0
    return limit_seconds - max(0.0, now - (now if job_started is None else job_started))


def _gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed gh invocation; arguments are a SHA, a run id and names
        ["gh", *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=GH_TIMEOUT_SECONDS,
        check=False,
    )


def _gh_json(args: Sequence[str]) -> object | None:
    """One gh read parsed as JSON; None (reason on stderr) for any failure."""

    try:
        result = _gh(args)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"accepted_snapshot_ci: gh {args[0]} failed: {exc}", file=sys.stderr)
        return None
    if result.returncode != 0:
        print(f"accepted_snapshot_ci: gh {args[0]} failed: {result.stderr.strip()[:300]}", file=sys.stderr)
        return None
    try:
        return json.loads(result.stdout or "null")
    except json.JSONDecodeError:
        print(f"accepted_snapshot_ci: gh {args[0]} answered with something other than JSON", file=sys.stderr)
        return None


def _gh_ok(args: Sequence[str]) -> bool:
    try:
        result = _gh(args)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"accepted_snapshot_ci: gh {' '.join(args[:2])} failed: {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(f"accepted_snapshot_ci: gh {' '.join(args[:2])} failed: {result.stderr.strip()[:300]}",
              file=sys.stderr)
    return result.returncode == 0


def find_run(repo: str, branch: str, sha: str) -> dict | None:
    """The dispatched ci.yml run of exactly SHA on BRANCH, newest first; None when not listed (yet)."""

    runs = _gh_json(["run", "list", "--repo", repo, "--workflow", CI_WORKFLOW, "--branch", branch,
                     "--event", "workflow_dispatch", "--json", RUN_FIELDS])
    if not isinstance(runs, list):
        return None
    return next((run for run in runs if isinstance(run, dict) and run.get("headSha") == sha), None)


def view_run(repo: str, run_id: int) -> dict | None:
    run = _gh_json(["run", "view", str(run_id), "--repo", repo, "--json", RUN_FIELDS])
    return run if isinstance(run, dict) else None


def revert_hint(sha: str) -> str:
    return (f"main holds accepted snapshot {sha}, whose own CI run did not pass. deploy.yml deploys "
            f"neither it nor any later commit until main is green again. If the snapshot's data is "
            f"the cause, revert it: git revert --no-edit {sha}")


def wait(repo: str, sha: str, branch: str, deadline: float | None = None) -> int:
    """Wait for the run, until TIMEOUT_SECONDS or DEADLINE (a time on _now's
    clock), whichever comes first."""
    start = _now()
    run_id: int | None = None
    rerun_attempt: int | None = None
    # Until when the requested rerun is looked for; None once it shows up.
    rerun_unconfirmed_until: float | None = None
    while True:
        elapsed = _now() - start
        out_of_time = deadline is not None and _now() >= deadline
        if run_id is None:
            if elapsed >= FIND_SECONDS or out_of_time:
                print(f"::error title=Accepted snapshot CI::no ci.yml run of {sha} on {branch} appeared"
                      f"{' before the refresh job ran out of time' if out_of_time else ''}; " + revert_hint(sha))
                return 1
            run = find_run(repo, branch, sha)
        else:
            # While a rerun is looked for, only its search ends the wait. It
            # ends by the time limit (RERUN_RESERVE_SECONDS), or seconds
            # after; the limit is never what cuts it off.
            if rerun_unconfirmed_until is not None:
                if _now() >= rerun_unconfirmed_until:
                    print(f"::error title=Accepted snapshot CI::could not rerun the failed jobs of ci run {run_id}: "
                          f"no rerun appeared within {FIND_SECONDS / 60:g} minutes of the request; "
                          + revert_hint(sha))
                    _gh_ok(["run", "cancel", str(run_id), "--repo", repo])
                    return 1
            elif elapsed >= TIMEOUT_SECONDS or out_of_time:
                limit = "the refresh job's time limit" if out_of_time else f"{TIMEOUT_SECONDS / 60:g} minutes"
                print(f"::error title=Accepted snapshot CI::ci run {run_id} of {sha} did not finish in "
                      f"{limit}; cancelling it. " + revert_hint(sha))
                _gh_ok(["run", "cancel", str(run_id), "--repo", repo])
                return 1
            run = view_run(repo, run_id)
            if run is not None and run.get("headSha") != sha:
                print(f"::error title=Accepted snapshot CI::ci run {run_id} no longer reports {sha}")
                return 1
        if run is not None:
            run_id = int(run["databaseId"])
            attempt = int(run.get("attempt") or 1)
            status, conclusion = run.get("status"), run.get("conclusion")
            print(f"  ci run {run_id} attempt {attempt}: status={status} conclusion={conclusion or '<pending>'}")
            if rerun_attempt is not None and attempt >= rerun_attempt:
                rerun_unconfirmed_until = None
            if status == "completed" and (rerun_attempt is None or attempt >= rerun_attempt):
                if conclusion == "success":
                    print(f"accepted snapshot {sha} passed its own CI run {run_id}")
                    return 0
                if conclusion in RERUN_CONCLUSIONS and rerun_attempt is None:
                    # Read again: the view above took its time. A rerun whose
                    # request and search would not end before the time limit
                    # is not started.
                    if (_now() - start + RERUN_RESERVE_SECONDS > TIMEOUT_SECONDS
                            or (deadline is not None and _now() + RERUN_RESERVE_SECONDS > deadline)):
                        print(f"::error title=Accepted snapshot CI::ci run {run_id} attempt {attempt} failed, "
                              "with no time left to rerun it and look for the rerun; " + revert_hint(sha))
                        return 1
                    print(f"::warning title=Accepted snapshot CI rerun::ci run {run_id} attempt {attempt} "
                          "failed; rerunning its failed jobs once")
                    if not _gh_ok(["run", "rerun", str(run_id), "--failed", "--repo", repo]):
                        print(f"::warning title=Accepted snapshot CI rerun::the rerun request for ci run {run_id} "
                              "failed or timed out; looking for its rerun in case it started")
                    # However the request ended (one that failed may have
                    # reached GitHub first), its rerun is looked for.
                    rerun_unconfirmed_until = _now() + FIND_SECONDS
                    rerun_attempt = attempt + 1
                else:
                    print(f"::error title=Accepted snapshot CI::ci run {run_id} concluded '{conclusion}'; "
                          + revert_hint(sha))
                    return 1
        # No sleep when the next pass ends the wait at once: the search for
        # a rerun is over, or (with none going on) the time is up.
        if rerun_unconfirmed_until is not None:
            ends = _now() >= rerun_unconfirmed_until
        else:
            ends = _now() - start >= TIMEOUT_SECONDS or (deadline is not None and _now() >= deadline)
        if not ends:
            _sleep(POLL_SECONDS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--job-started", default="",
                        help="the machine's uptime in seconds when the refresh job began (empty: now)")
    parser.add_argument("--deadline-minutes", type=float, default=None,
                        help="minutes after --job-started by which to stop waiting, cancelling the run")
    args = parser.parse_args(argv)
    deadline = None
    if args.deadline_minutes is not None:
        try:
            job_started = float(args.job_started) if args.job_started else None
        except ValueError:
            job_started = None
        deadline = _now() + job_time_left(job_started, args.deadline_minutes * 60)
    return wait(args.repo, args.sha, args.branch, deadline)


if __name__ == "__main__":
    raise SystemExit(main())
