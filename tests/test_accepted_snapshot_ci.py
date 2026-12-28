"""The refresh's wait for an accepted snapshot's own exact-SHA CI run."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from scripts.pricing import accepted_snapshot_ci as check

REPO = "fixture/quill-router"
SHA = "a" * 40
BRANCH = "automation/price-refresh-42"
# The wall clock when the wait starts. The wait never reads it: tests step it
# to show that.
EPOCH = 1_800_000_000.0
# Wall-clock steps forward and back of an hour and of three hours.
WALL_STEPS = (3600, -3600, 10800, -10800)


def run(status: str, conclusion: str | None = None, attempt: int = 1, sha: str = SHA, run_id: int = 7) -> dict:
    return {"databaseId": run_id, "headSha": sha, "status": status, "conclusion": conclusion, "attempt": attempt}


class FakeGh:
    """Answers each list/view with the next scripted run (repeating the last); records every call."""

    def __init__(self, answers: list[object], *, rerun_ok: bool = True, view_seconds: float = 0,
                 rerun_seconds: float = 0) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []
        self.rerun_ok = rerun_ok
        # How long each `run view`, and the `run rerun`, take on the fake clock.
        self.view_seconds = view_seconds
        self.rerun_seconds = rerun_seconds
        self.clock = 0.0
        # The run as last answered, and the cancels refused.
        self.last: dict | None = None
        self.rejected: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        import json

        args = list(args)
        self.calls.append(args)
        if args[:2] == ["run", "cancel"] and self.last is not None and self.last["status"] == "completed":
            # GitHub refuses to cancel a run whose latest attempt has
            # completed, as one still reports the failed attempt until its
            # rerun starts.
            self.rejected.append(args)
            return subprocess.CompletedProcess(args, 1, "", "Cannot cancel a workflow run that is completed")
        if args[:2] in (["run", "rerun"], ["run", "cancel"]):
            if args[1] == "rerun":
                self.clock += self.rerun_seconds
            ok = self.rerun_ok or args[1] == "cancel"
            return subprocess.CompletedProcess(args, 0 if ok else 1, "", "" if ok else "boom")
        assert args[:2] in (["run", "list"], ["run", "view"]), args
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, dict):
            self.last = answer
        if args[1] == "list":
            assert args[args.index("--branch") + 1] == BRANCH
            assert args[args.index("--event") + 1] == "workflow_dispatch"
            assert args[args.index("--workflow") + 1] == "ci.yml"
            answer = [] if answer is None else [run("completed", "success", sha="b" * 40, run_id=3), answer]
        else:
            self.clock += self.view_seconds
            if answer is None:
                return subprocess.CompletedProcess(args, 1, "", "api error")
        return subprocess.CompletedProcess(args, 0, json.dumps(answer), "")

    def sleep(self, seconds: float) -> None:
        self.clock += seconds


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch):
    def install(answers: list[object], **kwargs: float) -> FakeGh:
        fake = FakeGh(answers, **kwargs)
        monkeypatch.setattr(check, "_gh", fake)
        monkeypatch.setattr(check, "_sleep", fake.sleep)
        monkeypatch.setattr(check, "_now", lambda: fake.clock)
        return fake
    return install


def verbs(fake: FakeGh) -> list[str]:
    return [" ".join(call[:2]) for call in fake.calls]


def test_waits_for_the_exact_sha_run_to_succeed(gh, capsys: pytest.CaptureFixture[str]) -> None:
    fake = gh([None, run("queued"), run("in_progress"), run("completed", "success")])
    assert check.main(["--repo", REPO, "--sha", SHA, "--branch", BRANCH]) == 0
    # Found by listing, then polled by id; the other SHA's green run never counts.
    assert verbs(fake) == ["run list", "run list", "run view", "run view"]
    assert fake.calls[-1][2] == "7"
    assert "passed its own CI run 7" in capsys.readouterr().out


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_a_red_run_fails_loudly_with_the_revert(gh, capsys: pytest.CaptureFixture[str], conclusion: str) -> None:
    # One rerun of the failed jobs, which ends the same way.
    fake = gh([run("completed", conclusion), run("completed", conclusion), run("completed", conclusion, attempt=2)])
    assert check.wait(REPO, SHA, BRANCH) == 1
    out = capsys.readouterr().out
    assert "::error title=Accepted snapshot CI::" in out
    assert f"git revert --no-edit {SHA}" in out
    assert verbs(fake).count("run rerun") == 1


def test_a_conclusion_no_rerun_can_mend_fails_at_once(gh, capsys: pytest.CaptureFixture[str]) -> None:
    fake = gh([run("completed", "startup_failure")])
    assert check.wait(REPO, SHA, BRANCH) == 1
    out = capsys.readouterr().out
    assert "::error title=Accepted snapshot CI::" in out
    assert f"git revert --no-edit {SHA}" in out
    assert "run rerun" not in verbs(fake)


# A run with a job past its time limit concludes "cancelled".
@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_a_single_flaky_failure_is_rerun_once(gh, conclusion: str) -> None:
    fake = gh([run("completed", conclusion), run("completed", conclusion),
               run("in_progress", attempt=2), run("completed", "success", attempt=2)])
    assert check.wait(REPO, SHA, BRANCH) == 0
    reruns = [call for call in fake.calls if call[:2] == ["run", "rerun"]]
    assert reruns == [["run", "rerun", "7", "--failed", "--repo", REPO]]


def test_the_failed_attempt_is_not_read_as_the_rerun(gh) -> None:
    # Just after the rerun request, the view still shows attempt 1's failure.
    fake = gh([run("completed", "failure"), run("completed", "failure"), run("completed", "failure"),
               run("completed", "success", attempt=2)])
    assert check.wait(REPO, SHA, BRANCH) == 0
    assert verbs(fake).count("run rerun") == 1


@pytest.mark.parametrize("rerun_ok", [False, True])
def test_a_rerun_that_never_appears_is_looked_for_find_seconds(
    gh, capsys: pytest.CaptureFixture[str], rerun_ok: bool,
) -> None:
    # The request failed or timed out, or even succeeded, and no rerun shows
    # up: it is looked for FIND_SECONDS, then the refresh fails, the run
    # cancelled once more in case the rerun starts late. GitHub refuses that
    # cancel while the failed attempt is the latest.
    fake = gh([run("completed", "failure")], rerun_ok=rerun_ok)
    assert check.wait(REPO, SHA, BRANCH) == 1
    assert verbs(fake).count("run rerun") == 1
    assert fake.calls[-1] == ["run", "cancel", "7", "--repo", REPO]
    assert fake.rejected == [fake.calls[-1]]
    assert check.FIND_SECONDS <= fake.clock < check.FIND_SECONDS + 2 * check.POLL_SECONDS
    out = capsys.readouterr().out
    assert ("looking for its rerun in case it started" in out) is not rerun_ok
    assert "no rerun appeared within 10 minutes of the request" in out and f"git revert --no-edit {SHA}" in out


def delayed_rerun(views: int) -> list[object]:
    """The failure, then VIEWS more views of it after the rerun request (the
    rerun's attempt not listed yet), then the rerun running."""
    return [run("completed", "failure")] * (1 + views) + [run("in_progress", attempt=2)]


@pytest.mark.parametrize("rerun_ok", [True, False])
@pytest.mark.parametrize("limit", ["deadline", "timeout"])
def test_no_rerun_is_requested_unless_its_search_fits_before_the_time_limit(
    gh, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], rerun_ok: bool, limit: str,
) -> None:
    # The failure is read with a second less than the request's bound and
    # FIND_SECONDS left. A rerun requested now, its attempt listed late,
    # would still be looked for at the limit: the cancel of the failed
    # attempt would be refused and the rerun, once it started, left going.
    # So none is requested.
    fake = gh(delayed_rerun(60), rerun_ok=rerun_ok)
    if limit == "timeout":
        monkeypatch.setattr(check, "TIMEOUT_SECONDS", check.RERUN_RESERVE_SECONDS - 1)
    deadline = check.RERUN_RESERVE_SECONDS - 1 if limit == "deadline" else None
    assert check.wait(REPO, SHA, BRANCH, deadline=deadline) == 1
    assert "run rerun" not in verbs(fake)
    assert fake.rejected == []
    out = capsys.readouterr().out
    assert "failed, with no time left to rerun it and look for the rerun" in out
    assert f"git revert --no-edit {SHA}" in out


def test_a_rerun_search_that_ends_past_the_deadline_is_not_cut_off(gh, capsys: pytest.CaptureFixture[str]) -> None:
    # The rerun is requested with exactly its reserve left, and the request
    # returns 5 seconds past its bound (a slow kill), so the search ends 5
    # seconds after the deadline. The rerun lists in those seconds. The deadline waits for the search: the rerun is
    # found, then cancelled, which GitHub accepts. Cut off at the deadline,
    # the wait cancelled the failed attempt, refused as completed, and the
    # rerun was left going.
    fake = gh([run("completed", "failure")] * 30 + [run("in_progress", attempt=2)],
              rerun_seconds=check.GH_TIMEOUT_SECONDS + 5, view_seconds=5)
    assert check.wait(REPO, SHA, BRANCH, deadline=check.RERUN_RESERVE_SECONDS) == 1
    assert verbs(fake).count("run rerun") == 1
    assert fake.calls[-1] == ["run", "cancel", "7", "--repo", REPO]
    assert fake.rejected == []
    # The rerun was read after the deadline, inside its search.
    assert check.RERUN_RESERVE_SECONDS <= fake.clock < check.RERUN_RESERVE_SECONDS + 5 + check.POLL_SECONDS
    assert "did not finish in the refresh job's time limit" in capsys.readouterr().out


@pytest.mark.parametrize("rerun_ok", [True, False])
def test_a_rerun_requested_in_time_is_cancelled_cleanly_at_the_deadline(gh, rerun_ok: bool) -> None:
    # A minute more than the reserve is left: the rerun is requested. Its
    # attempt lists 5 minutes on, inside the search, and is still running at
    # the deadline, which cancels it: a running attempt GitHub cancels.
    fake = gh(delayed_rerun(20), rerun_ok=rerun_ok)
    assert check.wait(REPO, SHA, BRANCH, deadline=check.RERUN_RESERVE_SECONDS + 60) == 1
    assert verbs(fake).count("run rerun") == 1
    assert fake.calls[-1] == ["run", "cancel", "7", "--repo", REPO]
    assert fake.rejected == []
    assert fake.clock >= check.RERUN_RESERVE_SECONDS + 60


@pytest.mark.parametrize("rerun", ["success", "deadline"])
def test_a_failed_rerun_request_whose_rerun_started_is_waited_for(gh, rerun: str) -> None:
    # The request timed out after GitHub had started the rerun: attempt 2
    # shows up. It is waited for like any rerun, and cancelled at the time
    # limit, never left going.
    if rerun == "success":
        fake = gh([run("completed", "failure"), run("completed", "failure"), run("in_progress", attempt=2),
                   run("completed", "success", attempt=2)], rerun_ok=False)
        assert check.wait(REPO, SHA, BRANCH) == 0
        assert "run cancel" not in verbs(fake)
    else:
        fake = gh([run("completed", "failure"), run("in_progress", attempt=2)], rerun_ok=False)
        # Well past FIND_SECONDS: the rerun showed up, so only the deadline ends the wait.
        assert check.wait(REPO, SHA, BRANCH, deadline=3 * check.FIND_SECONDS) == 1
        assert fake.calls[-1] == ["run", "cancel", "7", "--repo", REPO]
        assert fake.clock >= 3 * check.FIND_SECONDS
    assert verbs(fake).count("run rerun") == 1


def test_the_wait_ends_two_gh_calls_after_the_deadline_at_most(gh) -> None:
    # A view that takes its whole bound starts just before the deadline. The
    # run is then cancelled at once, not after another poll's pause.
    fake = gh([run("in_progress")], view_seconds=check.GH_TIMEOUT_SECONDS - 1)
    assert check.wait(REPO, SHA, BRANCH, deadline=check.POLL_SECONDS + 1) == 1
    assert fake.calls[-1] == ["run", "cancel", "7", "--repo", REPO]
    assert fake.clock == check.POLL_SECONDS + check.GH_TIMEOUT_SECONDS - 1


@pytest.mark.parametrize("limit", ["deadline", "timeout"])
def test_a_failure_seen_after_the_time_is_up_is_not_rerun(
    gh, capsys: pytest.CaptureFixture[str], limit: str,
) -> None:
    # The time was not up when the poll began, but the view that read the
    # failure took past the refresh job's deadline (or TIMEOUT_SECONDS):
    # a rerun then could not be waited for, so none is started.
    deadline = 60 if limit == "deadline" else None
    view_seconds = 120 if limit == "deadline" else check.TIMEOUT_SECONDS
    fake = gh([run("in_progress"), run("completed", "failure")], view_seconds=view_seconds)
    assert check.wait(REPO, SHA, BRANCH, deadline=deadline) == 1
    assert "run rerun" not in verbs(fake)
    out = capsys.readouterr().out
    assert "failed, with no time left to rerun it" in out and f"git revert --no-edit {SHA}" in out


def test_a_run_that_never_appears_fails(gh, capsys: pytest.CaptureFixture[str]) -> None:
    fake = gh([None])
    assert check.wait(REPO, SHA, BRANCH) == 1
    assert fake.clock >= check.FIND_SECONDS
    assert "no ci.yml run of" in capsys.readouterr().out


def test_a_run_that_never_finishes_is_cancelled(gh) -> None:
    fake = gh([run("in_progress")])
    assert check.wait(REPO, SHA, BRANCH) == 1
    assert fake.calls[-1] == ["run", "cancel", "7", "--repo", REPO]
    assert fake.clock >= check.TIMEOUT_SECONDS


def uptime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str | None) -> None:
    """The job's uptime clock (REFRESH_UPTIME_FILE) reads TEXT, in
    /proc/uptime's form; None: it cannot be read."""
    path = tmp_path / "uptime"
    if text is not None:
        path.write_text(text)
    monkeypatch.setenv("REFRESH_UPTIME_FILE", str(path))


def step_the_wall_clock(monkeypatch: pytest.MonkeyPatch, fake: FakeGh, wall: int | None) -> None:
    """The wall clock moves with the fake clock, and steps by WALL seconds
    once the wait has begun."""
    if wall is not None:
        monkeypatch.setattr(time, "time", lambda: EPOCH + fake.clock + (wall if fake.clock > 0 else 0))


@pytest.mark.parametrize("wall", [None, *WALL_STEPS])
def test_the_refresh_jobs_deadline_stops_the_wait_and_cancels_the_run(
    gh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], wall: int | None,
) -> None:
    # The job began 315 minutes and half a second ago on its uptime clock, so
    # its 345-minute limit comes before TIMEOUT_SECONDS: the run is cancelled
    # by id then, not left going when the job's timeout kills it. The wall
    # clock stepping meanwhile changes nothing.
    fake = gh([run("in_progress")])
    uptime(monkeypatch, tmp_path, "20000.50 77777.70\n")
    step_the_wall_clock(monkeypatch, fake, wall)
    assert check.main(["--repo", REPO, "--sha", SHA, "--branch", BRANCH,
                       "--job-started", str(20000 - 315 * 60), "--deadline-minutes", "345"]) == 1
    assert fake.calls[-1] == ["run", "cancel", "7", "--repo", REPO]
    assert fake.clock == 30 * 60 < check.TIMEOUT_SECONDS
    assert "did not finish in the refresh job's time limit; cancelling it" in capsys.readouterr().out


@pytest.mark.parametrize("started, stops", [
    # A start the uptime clock has not reached (it cannot be) counts as no
    # time gone: the whole limit is left, never more.
    (21000, 5 * 60),
    # Without a recorded start, the limit counts from now.
    ("", 5 * 60),
    ("not a number", 5 * 60),
    # 200 seconds gone: the poll at or after the 100 left stops it.
    (19800, 105),
])
def test_the_time_left_is_the_limit_less_the_jobs_elapsed_uptime(
    gh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, started: int | str, stops: int,
) -> None:
    fake = gh([run("in_progress")])
    uptime(monkeypatch, tmp_path, "20000.00 1.00\n")
    assert check.main(["--repo", REPO, "--sha", SHA, "--branch", BRANCH,
                       "--job-started", str(started), "--deadline-minutes", "5"]) == 1
    assert fake.calls[-1] == ["run", "cancel", "7", "--repo", REPO]
    assert fake.clock == stops


@pytest.mark.parametrize("text", [None, "", "unreadable\n"])
def test_an_unreadable_uptime_clock_leaves_no_time(
    gh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str | None,
) -> None:
    # The wait stops at once, as at the deadline, rather than wait with no
    # clock to stop it.
    fake = gh([None])
    uptime(monkeypatch, tmp_path, text)
    assert check.main(["--repo", REPO, "--sha", SHA, "--branch", BRANCH,
                       "--job-started", "20000", "--deadline-minutes", "345"]) == 1
    assert fake.clock == 0
    captured = capsys.readouterr()
    assert "before the refresh job ran out of time" in captured.out
    assert "could not read the uptime clock" in captured.err


def test_the_wait_reads_no_wall_clock() -> None:
    # Every limit is measured on time.monotonic, or on the uptime clock for
    # the job's start; a wall clock can step back or forward.
    source = Path(check.__file__).read_text()
    for wall in ("time.time", "time_ns", "datetime", "gmtime", "localtime"):
        assert wall not in source, wall
    assert check._now is time.monotonic


def test_a_deadline_before_the_run_appears_fails_at_the_deadline(gh, capsys: pytest.CaptureFixture[str]) -> None:
    fake = gh([None])
    assert check.wait(REPO, SHA, BRANCH, deadline=5 * 60) == 1
    assert 5 * 60 <= fake.clock < 5 * 60 + check.POLL_SECONDS < check.FIND_SECONDS
    assert "before the refresh job ran out of time" in capsys.readouterr().out


def test_a_later_deadline_changes_nothing(gh) -> None:
    fake = gh([run("in_progress")] * 3 + [run("completed", "success")])
    assert check.wait(REPO, SHA, BRANCH, deadline=check.TIMEOUT_SECONDS) == 0
    assert "run cancel" not in verbs(fake)


def test_a_view_of_another_sha_fails(gh) -> None:
    gh([run("in_progress"), run("in_progress", sha="c" * 40)])
    assert check.wait(REPO, SHA, BRANCH) == 1


def test_a_failed_view_is_asked_again(gh) -> None:
    fake = gh([run("in_progress"), None, run("completed", "success")])
    assert check.wait(REPO, SHA, BRANCH) == 0
    assert verbs(fake) == ["run list", "run view", "run view"]
