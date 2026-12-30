"""A published price snapshot rides the next rollout; one that waited too long gets its own."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from scripts import price_refresh_alerts
from scripts.deploy import price_snapshot_deploy as check

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/refresh-prices.yml"
STEP_NAME = "Deploy a price snapshot no rollout has carried"
# Pinned by tests/test_refresh_workflow_dispatch.py too: deploy.yml follows main only with track_main.
DEPLOY_DISPATCH = 'gh workflow run deploy.yml --ref main --repo "${GITHUB_REPOSITORY}" -f track_main=true'
DISPATCH_ARGV = ["workflow", "run", "deploy.yml", "--ref", "main", "--repo", "fixture/quill-router",
                 "-f", "track_main=true"]

REPO = "fixture/quill-router"
NOW = 1_794_000_000.0
LIMIT = 4 * 3600
DELIVERED = "d" * 40
MAIN = "a" * 40
SNAPSHOT = "5" * 40
RUN_HEAD = "b" * 40
DELIVERY = ("deploy", "rollout-secondaries", "public-surface-companion", "verify-cloud-complete", "finalize-cloud")
DELIVERED_JOBS = {"jobs": [{"name": f"rollout / {name}", "conclusion": "success"} for name in DELIVERY]}
SKIPPED_ROLLOUT = {"jobs": [{"name": "gate-on-ci", "conclusion": "success"},
                            {"name": "rollout / confirm-current-main", "conclusion": "success"},
                            *[{"name": f"rollout / {name}", "conclusion": "skipped"} for name in DELIVERY]]}

# The gh calls, written out: the tests pin what is asked, not only how often.
# No --branch, --status or --commit: GitHub's filtered listings can be out of date.
RUNS = ["run", "list", "--repo", REPO, "--workflow", "deploy.yml",
        "--limit", "300", "--json", "databaseId,status,conclusion,headSha,headBranch"]
HEAD = ["api", f"repos/{REPO}/commits/main"]


def view(run_id: int) -> list[str]:
    return ["run", "view", str(run_id), "--repo", REPO, "--json", "jobs"]


def compare(base: str, head: str) -> list[str]:
    return ["api", f"repos/{REPO}/compare/{base}...{head}"]


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def commit(sha: str, subject: str, age: float, *, now: float = NOW) -> dict:
    return {"sha": sha, "commit": {"message": f"{subject}\n\nPrice changes:\n(none)\n",
                                   "committer": {"date": iso(now - age)}}}


def snapshot(age: float, sha: str = SNAPSHOT, *, now: float = NOW) -> dict:
    return commit(sha, "[bot] hourly price refresh: 2026-11-06T17:01Z", age, now=now)


CODE = commit("c" * 40, "Shorten the settle budget", 9 * 3600)


def key(args: list[str]) -> str:
    return " ".join(args)


def successful(run_id: int = 31, head: str = DELIVERED, **changes: object) -> dict:
    return {"databaseId": run_id, "status": "completed", "conclusion": "success", "headSha": head,
            "headBranch": "main", **changes}


def world(
    commits: list[dict] | None = None, *, head_runs: list[dict] | None = None,
    active: list[dict] | None = None, lineage: dict[str, str] | None = None,
) -> dict[str, object]:
    """gh's answers: release 31 delivered DELIVERED, and main has `commits` beyond it."""

    commits = [CODE, snapshot(5 * 3600)] if commits is None else commits
    answers: dict[str, object] = {
        key(RUNS): [*(head_runs or []), *(active or []), successful()],
        key(view(31)): DELIVERED_JOBS,
        key(HEAD): {"sha": MAIN},
        key(compare(DELIVERED, MAIN)): {"status": "ahead", "total_commits": len(commits), "commits": commits},
    }
    for run_head, status in (lineage or {}).items():
        answers[key(compare(SNAPSHOT, run_head))] = {"status": status}
    return answers


def active_run(head: str = RUN_HEAD, run_id: int = 77, status: str = "in_progress", branch: str = "main",
               conclusion: str = "") -> dict:
    return {"databaseId": run_id, "status": status, "conclusion": conclusion, "headSha": head, "headBranch": branch}


@dataclass
class Outcome:
    code: int
    stdout: str
    stderr: str
    calls: list[list[str]]
    sleeps: list[float] = field(default_factory=list)


@pytest.fixture
def decide(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Run main() against a table of gh answers; a call outside the table fails the test."""

    def run(answers: dict[str, object], *, first: dict[str, list[object]] | None = None) -> Outcome:
        # What a call answers before the table does; None is no answer.
        before = copy.deepcopy(first or {})
        calls: list[list[str]] = []
        sleeps: list[float] = []

        def fake_gh_json(args: list[str], deadline: float | None = None) -> object | None:
            calls.append(list(args))
            asked = key(args)
            if before.get(asked):
                return before[asked].pop(0)
            assert asked in answers, f"unexpected gh call: {asked}"
            return copy.deepcopy(answers[asked])

        monkeypatch.setattr(check, "_gh_json", fake_gh_json)
        monkeypatch.setattr(check, "_now", lambda: NOW)
        monkeypatch.setattr(check, "_sleep", sleeps.append)
        code = check.main(["--repo", REPO])
        captured = capsys.readouterr()
        return Outcome(code, captured.out, captured.err, calls, sleeps)

    return run


def reads(*opened: int) -> list[list[str]]:
    """The calls up to the compare; OPENED are successful runs that turned out to deliver nothing."""

    return [HEAD, RUNS, *[view(run_id) for run_id in opened], view(31), compare(DELIVERED, MAIN)]


TO_COMPARE = reads()
# The runs are listed again before the rules that ask what is in flight.
TO_ACTIVE = [*TO_COMPARE, RUNS]


def assert_waits(outcome: Outcome, calls: list[list[str]]) -> None:
    assert (outcome.code, outcome.stdout) == (0, "wait\n"), outcome.stderr
    assert outcome.calls == calls
    assert "price_snapshot_deploy: wait: " in outcome.stderr


def assert_dispatches(outcome: Outcome, calls: list[list[str]]) -> None:
    assert (outcome.code, outcome.stdout) == (0, "dispatch\n"), outcome.stderr
    assert outcome.calls == calls
    assert "price_snapshot_deploy: dispatch: " in outcome.stderr


def assert_unknown(outcome: Outcome) -> None:
    assert outcome.code == 1, outcome.stderr
    assert outcome.stdout == "", "an unknown answer must put nothing on stdout"
    assert "price_snapshot_deploy: unknown: " in outcome.stderr
    assert "price_snapshot_deploy: stuck: " not in outcome.stderr


def assert_stuck(outcome: Outcome, calls: list[list[str]]) -> None:
    assert outcome.code == 1, outcome.stderr
    assert outcome.stdout == "", "a stuck snapshot must put nothing on stdout"
    assert outcome.calls == calls
    assert "price_snapshot_deploy: stuck: " in outcome.stderr
    assert "price_snapshot_deploy: unknown: " not in outcome.stderr


def test_the_limit_is_four_hours_and_the_helpers_are_the_superseded_check_s() -> None:
    from scripts.deploy import superseded_deploy

    assert check.SNAPSHOT_MAX_WAIT_SECONDS == LIMIT
    assert check.GH_RETRY_SECONDS == (5, 15, 40)
    assert check.delivered is superseded_deploy.delivered
    assert check._epoch is superseded_deploy._epoch
    assert check._gh_json is superseded_deploy._gh_json
    assert (check.DEPLOY_WORKFLOW, check.MAIN_BRANCH) == ("deploy.yml", "main")


def test_waits_when_main_is_the_delivered_release(decide) -> None:
    answers = {
        key(RUNS): [successful()],
        key(view(31)): DELIVERED_JOBS,
        key(HEAD): {"sha": DELIVERED},
        key(compare(DELIVERED, DELIVERED)): {"status": "identical", "total_commits": 0, "commits": []},
    }
    assert_waits(decide(answers), [HEAD, RUNS, view(31), compare(DELIVERED, DELIVERED)])


def test_waits_when_no_undelivered_commit_is_a_snapshot(decide) -> None:
    commits = [
        CODE,
        # Only the subject's start names a snapshot: not a body line, not a revert of one.
        commit("e" * 40, "Explain the refresh\n\n[bot] hourly price refresh: 2026-11-06T17:01Z", 8 * 3600),
        commit("f" * 40, 'Revert "[bot] hourly price refresh: 2026-11-06T17:01Z"', 7 * 3600),
    ]
    outcome = decide(world(commits))
    assert_waits(outcome, TO_COMPARE)
    assert "none of the 3 commit(s)" in outcome.stderr


def test_waits_for_a_young_snapshot(decide) -> None:
    outcome = decide(world([CODE, snapshot(3600)]))
    assert_waits(outcome, TO_COMPARE)
    assert f"snapshot {SNAPSHOT[:9]} has waited 1.0 h (limit 4 h)" in outcome.stderr


def test_the_limit_itself_dispatches_and_one_second_less_waits(decide) -> None:
    assert_dispatches(decide(world([CODE, snapshot(LIMIT)])), TO_ACTIVE)
    assert_waits(decide(world([CODE, snapshot(LIMIT - 1)])), TO_COMPARE)


def test_dispatches_for_an_old_snapshot_no_run_carries(decide) -> None:
    outcome = decide(world())
    assert_dispatches(outcome, TO_ACTIVE)
    assert f"snapshot {SNAPSHOT[:9]} has waited 5.0 h" in outcome.stderr


def head_run(status: str, conclusion: str | None = None, run_id: int = 88) -> dict:
    return {"databaseId": run_id, "status": status, "conclusion": conclusion, "headSha": MAIN, "headBranch": "main"}


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting", "requested", "pending"])
def test_waits_while_a_deploy_run_of_main_s_head_is_in_flight(decide, status: str) -> None:
    outcome = decide(world(head_runs=[head_run(status)]))
    assert_waits(outcome, TO_ACTIVE)
    assert f"a deploy run of main's head {MAIN[:9]} is in flight (88 {status} -)" in outcome.stderr


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "success", "skipped", "timed_out"])
def test_is_stuck_when_every_deploy_run_of_main_s_head_completed(decide, conclusion: str) -> None:
    # A deploy of this head was tried and delivered nothing. No second
    # dispatch (one per main head), and no quiet wait either: the step fails.
    answers = world(head_runs=[head_run("completed", conclusion)])
    calls = TO_ACTIVE
    if conclusion == "success":  # opened in search of the delivered release: its rollout was skipped
        answers[key(view(88))] = SKIPPED_ROLLOUT
        calls = [*reads(88), RUNS]
    outcome = decide(answers)
    assert_stuck(outcome, calls)
    assert f"snapshot {SNAPSHOT[:9]} has waited 5.0 h (limit 4 h), no active deploy run carries it" in outcome.stderr
    assert (f"every deploy run of main's head {MAIN[:9]} completed (88 completed {conclusion}) "
            "without becoming the delivered release") in outcome.stderr


@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
def test_an_older_run_that_carries_the_snapshot_comes_before_stuck(decide, conclusion: str) -> None:
    # Main's head had its run and it delivered nothing, but the rollout of an
    # earlier commit that has the snapshot is still going: that one ships it.
    done = [head_run("completed", conclusion)]
    for status in ("ahead", "identical"):
        outcome = decide(world(head_runs=done, active=[active_run()], lineage={RUN_HEAD: status}))
        assert_waits(outcome, [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD)])
        assert f"an active deploy run of {RUN_HEAD[:9]} carries it" in outcome.stderr
    for status in ("behind", "diverged"):
        outcome = decide(world(head_runs=done, active=[active_run()], lineage={RUN_HEAD: status}))
        assert_stuck(outcome, [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD)])


def test_one_run_in_flight_among_completed_ones_is_the_carrier(decide) -> None:
    for runs in ([head_run("completed", "failure", 87), head_run("queued")],
                 [head_run("in_progress"), head_run("completed", "cancelled", 87)]):
        assert_waits(decide(world(head_runs=runs)), TO_ACTIVE)
    outcome = decide(world(head_runs=[head_run("completed", "failure", 87), head_run("completed", "cancelled")]))
    assert_stuck(outcome, TO_ACTIVE)
    assert "(88 completed cancelled, 87 completed failure)" in outcome.stderr


def test_a_young_snapshot_waits_whatever_became_of_main_s_head(decide) -> None:
    # Stuck is only for a snapshot past the limit: before it, the runs of main's head are not read.
    assert_waits(decide(world([CODE, snapshot(LIMIT - 1)], head_runs=[head_run("completed", "failure")])), TO_COMPARE)


@pytest.mark.parametrize("status", ["ahead", "identical"])
def test_waits_when_an_active_run_carries_the_snapshot(decide, status: str) -> None:
    outcome = decide(world(active=[active_run()], lineage={RUN_HEAD: status}))
    assert_waits(outcome, [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD)])
    assert f"an active deploy run of {RUN_HEAD[:9]} carries it" in outcome.stderr


@pytest.mark.parametrize("status", ["behind", "diverged"])
def test_dispatches_when_the_active_run_is_of_a_commit_without_the_snapshot(decide, status: str) -> None:
    outcome = decide(world(active=[active_run()], lineage={RUN_HEAD: status}))
    assert_dispatches(outcome, [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD)])


def test_only_runs_on_main_that_have_not_completed_are_carriers_and_each_commit_is_asked_once(decide) -> None:
    other = "9" * 40
    active = [
        active_run("1" * 40, 79, status="completed", conclusion="failure"),  # done: carries nothing any more
        active_run("2" * 40, 78, branch="hotfix"),  # not a rollout of main
        active_run(RUN_HEAD, 77, status="queued"),
        active_run(RUN_HEAD, 76, status="in_progress"),  # the same commit again
        active_run(other, 75, status="waiting"),
    ]
    outcome = decide(world(active=active, lineage={RUN_HEAD: "behind", other: "ahead"}))
    assert_waits(outcome, [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD), compare(SNAPSHOT, other)])
    outcome = decide(world(active=active, lineage={RUN_HEAD: "behind", other: "diverged"}))
    assert_dispatches(outcome, [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD), compare(SNAPSHOT, other)])


def test_the_older_of_two_waiting_snapshots_decides(decide) -> None:
    older = "0" * 40
    # Listed second, so position cannot stand in for the committer date.
    commits = [snapshot(3600), snapshot(5 * 3600, older), CODE]
    answers = world(commits, active=[active_run()])
    answers[key(compare(older, RUN_HEAD))] = {"status": "behind"}
    outcome = decide(answers)
    assert_dispatches(outcome, [*TO_ACTIVE, compare(older, RUN_HEAD)])
    assert f"snapshot {older[:9]} has waited 5.0 h" in outcome.stderr
    # Both young: the older one is still inside the limit.
    assert_waits(decide(world([snapshot(3600), snapshot(LIMIT - 1, older), CODE])), TO_COMPARE)


def test_a_successful_run_whose_rollout_was_skipped_is_not_the_delivered_release(decide) -> None:
    skipped = "7" * 40
    answers = world()
    answers[key(RUNS)] = [successful(41, skipped), successful(), successful(21, "8" * 40)]
    answers[key(view(41))] = SKIPPED_ROLLOUT
    outcome = decide(answers)
    # The compare starts at run 31's commit, and run 21 is never read.
    assert_dispatches(outcome, [*reads(41), RUNS])


def test_only_a_successful_run_on_main_can_be_the_delivered_release(decide) -> None:
    answers = world()
    # None of these is opened: a view outside the table fails the test.
    answers[key(RUNS)] = [successful(61, status="completed", conclusion="failure"),
                          successful(62, conclusion="cancelled"),
                          successful(63, headBranch="hotfix"), successful()]
    assert_dispatches(decide(answers), TO_ACTIVE)


def test_the_search_for_a_delivered_release_opens_at_most_twenty_successful_runs(decide) -> None:
    answers = world()
    newer = [successful(run_id, "7" * 40) for run_id in range(119, 100, -1)]
    answers |= {key(view(run["databaseId"])): SKIPPED_ROLLOUT for run in newer}
    views = [view(run["databaseId"]) for run in newer]
    failed = [successful(200 + n, "7" * 40, conclusion="failure") for n in range(30)]
    answers[key(RUNS)] = [*failed, *newer, successful()]  # the 20th successful run delivered
    assert_dispatches(decide(answers), [*reads(*[run["databaseId"] for run in newer]), RUNS])
    answers |= {key(RUNS): [successful(120, "7" * 40), *newer, successful()], key(view(120)): SKIPPED_ROLLOUT}
    outcome = decide(answers)
    assert_unknown(outcome)
    assert outcome.calls == [HEAD, RUNS, view(120), *views]
    assert "none of the 20 newest successful deploy runs on main delivered a rollout" in outcome.stderr


ALL_CALLS = [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD)]
CALL_IDS = ["main-head", "runs", "run-view", "compare", "runs-again", "lineage"]
WAITS = [5, 15, 40]


def reaches_every_call() -> dict[str, object]:
    return world(active=[active_run()], lineage={RUN_HEAD: "behind"})


def faulty(call: int, faults: list[object]) -> dict[str, list[object]]:
    """ALL_CALLS[call] answers FAULTS first; the same call made earlier in the rule is answered."""

    asked = ALL_CALLS[call]
    return {key(asked): [reaches_every_call()[key(asked)]] * ALL_CALLS[:call].count(asked) + faults}


@pytest.mark.parametrize("failing", range(len(ALL_CALLS)), ids=CALL_IDS)
def test_each_gh_call_that_never_answers_is_unknown(decide, failing: int) -> None:
    assert_dispatches(decide(reaches_every_call()), ALL_CALLS)
    outcome = decide(reaches_every_call(), first=faulty(failing, [None] * 4))
    assert_unknown(outcome)
    # Asked four times over a minute, and nothing after it.
    assert outcome.calls == [*ALL_CALLS[:failing], *[ALL_CALLS[failing]] * 4]
    assert outcome.sleeps == WAITS
    assert "gave no answer in 4 attempts" in outcome.stderr


@pytest.mark.parametrize("failing", range(len(ALL_CALLS)), ids=CALL_IDS)
def test_a_gh_call_that_answers_on_its_fourth_attempt_is_used(decide, failing: int) -> None:
    outcome = decide(reaches_every_call(), first=faulty(failing, [None] * 3))
    assert_dispatches(outcome, [*ALL_CALLS[:failing], *[ALL_CALLS[failing]] * 4, *ALL_CALLS[failing + 1:]])
    assert outcome.sleeps == WAITS


LISTINGS = [n for n, call in enumerate(ALL_CALLS) if call == RUNS]


@pytest.mark.parametrize("faults", [[[]], [[], None, []]], ids=["empty", "empty-and-failed"])
@pytest.mark.parametrize("listing", LISTINGS)
def test_an_empty_listing_of_deploy_runs_is_asked_again(decide, listing: int, faults: list) -> None:
    # Refresh run 52783013540 (2026-12-30): GitHub listed none of 2,468
    # successful deploys, and the one empty answer failed the whole refresh.
    assert len(LISTINGS) == 2
    outcome = decide(reaches_every_call(), first=faulty(listing, faults))
    assert_dispatches(outcome, [*ALL_CALLS[:listing], *[RUNS] * len(faults), *ALL_CALLS[listing:]])
    assert outcome.sleeps == WAITS[:len(faults)]


@pytest.mark.parametrize("listing", LISTINGS)
def test_a_listing_of_deploy_runs_that_stays_empty_is_unknown(decide, listing: int) -> None:
    outcome = decide(reaches_every_call(), first=faulty(listing, [[]] * 4))
    assert_unknown(outcome)
    assert outcome.calls == [*ALL_CALLS[:listing], *[RUNS] * 4]
    assert outcome.sleeps == WAITS
    assert "gh run list listed nothing in 4 attempts" in outcome.stderr


@pytest.mark.parametrize("shown_by", ["first", "second"])
@pytest.mark.parametrize("fast", [False, True], ids=["past-the-limit", "protective"])
def test_a_rollout_that_only_one_of_the_two_listings_shows_holds_the_dispatch_back(
    decide, shown_by: str, fast: bool,
) -> None:
    # Only the first: the second is out of date (as at 15:46Z on 2026-12-30).
    # Only the second: a push started it while the first run was being opened.
    def answers(active: list[dict]) -> dict[str, object]:
        if fast:
            return fast_world([history_file(HOLD)], active=active)
        return world(active=active, lineage={RUN_HEAD: "ahead"})

    without, shown = answers([]), answers([active_run()])
    first, second = (shown, without) if shown_by == "first" else (without, shown)
    outcome = decide(shown | {key(RUNS): second[key(RUNS)]}, first={key(RUNS): [first[key(RUNS)]]})
    assert_waits(outcome, TO_ACTIVE if fast else [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD)])
    assert_dispatches(decide(without), FAST if fast else TO_ACTIVE)


@pytest.mark.parametrize("conclusion", ["success", "failure"])
@pytest.mark.parametrize("of_main_s_head", [False, True])
def test_a_rollout_that_ends_while_the_check_runs_waits_for_the_next_check(
    decide, conclusion: str, of_main_s_head: bool,
) -> None:
    # It may have delivered the snapshot after the delivered release was read.
    # (Or the second listing is out of date and shows a rerun's first attempt.)
    head = MAIN if of_main_s_head else RUN_HEAD
    lineage = {} if of_main_s_head else {RUN_HEAD: "ahead"}
    before = world(active=[active_run(head)], lineage=lineage)
    after = world(active=[active_run(head, status="completed", conclusion=conclusion)], lineage=lineage)
    outcome = decide(after, first={key(RUNS): [before[key(RUNS)]]})
    assert_waits(outcome, TO_ACTIVE if of_main_s_head else [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD)])


def test_a_run_that_starts_between_the_listings_takes_its_new_state(decide) -> None:
    # A failed run that is rerun: completed in the first listing, in flight in the second.
    before = world(active=[active_run(status="completed", conclusion="failure")])
    after = world(active=[active_run()], lineage={RUN_HEAD: "ahead"})
    outcome = decide(after, first={key(RUNS): [before[key(RUNS)]]})
    assert_waits(outcome, [*TO_ACTIVE, compare(SNAPSHOT, RUN_HEAD)])


def test_a_gh_call_that_answers_at_once_never_pauses(decide) -> None:
    assert decide(reaches_every_call()).sleeps == []


def changed(call: list[str], answer: object) -> dict[str, object]:
    answers = reaches_every_call()
    assert key(call) in answers
    answers[key(call)] = answer
    return answers


def compared(**changes: object) -> dict[str, object]:
    answer = {"status": "ahead", "total_commits": 2, "commits": [CODE, snapshot(5 * 3600)], **changes}
    return changed(compare(DELIVERED, MAIN), answer)


def with_snapshot(entry: dict) -> dict[str, object]:
    return compared(commits=[CODE, entry])


def snapshot_with(**commit_fields: object) -> dict:
    entry = snapshot(5 * 3600)
    entry["commit"].update(commit_fields)
    return entry


UNKNOWNS: dict[str, dict[str, object]] = {
    "the deploy runs are not a list": changed(RUNS, {"message": "Not Found"}),
    "a deploy run is not an object": changed(RUNS, [successful(), 77]),
    # A row the rule cannot place is never skipped, wherever it is listed.
    **{f"a deploy run's {name} is {value!r}": changed(RUNS, [successful(88, MAIN, **{name: value}), successful()])
       for name in ("databaseId", "status", "conclusion", "headBranch", "headSha") for value in (None, "", True)},
    "an old deploy run has no commit": changed(RUNS, [successful(), successful(21, headSha=None)]),
    "a run in flight has no branch": changed(RUNS, [active_run(branch=""), successful()]),
    "no successful run": changed(RUNS, [successful(conclusion="failure")]),
    "no successful run delivered": changed(view(31), SKIPPED_ROLLOUT),
    "a successful run without an id": changed(RUNS, [successful(databaseId=None)]),
    "jobs are not a list": changed(view(31), {"jobs": None}),
    "run view is not an object": changed(view(31), []),
    "delivered sha is short": changed(RUNS, [successful(head=DELIVERED[:9])]),
    "delivered sha is upper case": changed(RUNS, [successful(head="D" * 40)]),
    "delivered sha is 41 digits": changed(RUNS, [successful(head="d" * 41)]),
    "delivered sha has a trailing newline": changed(RUNS, [successful(head=DELIVERED + "\n")]),
    "delivered sha is missing": changed(RUNS, [successful(headSha=None)]),
    "main's head is not an object": changed(HEAD, [MAIN]),
    "main's head has no sha": changed(HEAD, {"commit": {}}),
    "main's head sha is a branch name": changed(HEAD, {"sha": "main"}),
    "the compare is not an object": changed(compare(DELIVERED, MAIN), []),
    "main is behind the delivered release": compared(status="behind"),
    "main diverged from the delivered release": compared(status="diverged"),
    "the compare has no status": compared(status=None),
    "the commit list is truncated": compared(total_commits=3),
    "the commit list is longer than the count": compared(total_commits=1),
    "the commit count is missing": compared(total_commits=None),
    "the commit list is missing": compared(commits=None),
    "ahead without commits": compared(total_commits=0, commits=[]),
    "a commit is not an object": compared(commits=[CODE, "5" * 40]),
    "a commit has no message": compared(commits=[{"sha": "c" * 40, "commit": {"committer": {"date": iso(NOW)}}},
                                                 snapshot(5 * 3600)]),
    "a commit has no commit object": compared(commits=[{"sha": "c" * 40}, snapshot(5 * 3600)]),
    "the snapshot's date is not a time": with_snapshot(snapshot_with(committer={"date": "yesterday"})),
    "the snapshot's date is null": with_snapshot(snapshot_with(committer={"date": None})),
    "the snapshot has no committer": with_snapshot(snapshot_with(committer=None)),
    "the snapshot's sha is short": with_snapshot({**snapshot(5 * 3600), "sha": SNAPSHOT[:12]}),
    "the snapshot's sha is missing": with_snapshot({"commit": snapshot(5 * 3600)["commit"]}),
    "an active run's sha is short": changed(RUNS, [active_run(RUN_HEAD[:7]), successful()]),
    "the lineage compare is not an object": changed(compare(SNAPSHOT, RUN_HEAD), []),
    "the lineage compare has no status": changed(compare(SNAPSHOT, RUN_HEAD), {}),
    "the lineage compare has a new status": changed(compare(SNAPSHOT, RUN_HEAD), {"status": "unrelated"}),
}


@pytest.mark.parametrize("case", sorted(UNKNOWNS))
def test_an_answer_the_rule_cannot_read_is_unknown(decide, case: str) -> None:
    outcome = decide(UNKNOWNS[case])
    assert_unknown(outcome)
    assert outcome.sleeps == [], "an answer that arrived is not asked again"


def test_the_unknown_table_differs_from_a_decision_by_one_answer(decide) -> None:
    # The base every row of UNKNOWNS changes decides: each row is unknown for its own change alone.
    assert_dispatches(decide(reaches_every_call()), ALL_CALLS)
    assert_dispatches(decide(compared()), ALL_CALLS)
    assert_dispatches(decide(with_snapshot(snapshot_with())), ALL_CALLS)


def test_a_malformed_commit_that_is_not_a_snapshot_still_needs_only_its_message(decide) -> None:
    # Ids and dates are read from snapshots alone; other commits' fields decide nothing.
    code = {"sha": "short", "commit": {"message": "Shorten the settle budget", "committer": None}}
    assert_dispatches(decide(compared(commits=[code, snapshot(5 * 3600)])), ALL_CALLS)


def _steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["refresh"]["steps"]


def _publication_script() -> str:
    (step,) = [step for step in _steps() if step.get("id") == "publication"]
    return step["run"]


def test_the_subject_prefix_is_the_one_the_refresh_commits_with() -> None:
    script = _publication_script()
    lines = [line.strip() for line in script.splitlines()]
    message = "/tmp/commit-msg.txt"  # noqa: S108 - the workflow's own scratch path, only read as text
    assert lines.count(f"git commit -F {message}") == 1
    assert sum(line.startswith("git commit ") for line in lines) == 1, "every snapshot commit uses that message"
    end = lines.index(f"}} > {message}")
    start = max(i for i, line in enumerate(lines[:end]) if line == "{")
    # The block's first line is the subject.
    assert lines[start + 1] == f'echo "{check.SNAPSHOT_SUBJECT_PREFIX}: ${{TIMESTAMP}}"'
    # A snapshot carried onto a newer main keeps the whole message.
    assert 'git show -s --format=%B HEAD | git commit-tree "${tree}" -p "${target}"' in script


def test_the_deploy_step_is_the_refresh_job_s_last_and_runs_after_failures() -> None:
    steps = _steps()
    step = steps[-1]
    assert step["name"] == STEP_NAME
    assert [s.get("name") for s in steps].count(STEP_NAME) == 1
    # Not `always()`: a cancelled run dispatches nothing. Not the default
    # either: an earlier failed step must not stop the check.
    assert step["if"] == "${{ !cancelled() }}"
    assert step["env"] == {"GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}
    assert set(step) == {"name", "if", "env", "run"}
    script = step["run"]
    assert script.startswith("set -euo pipefail\n")
    assert 'decision=$(python3 -m scripts.deploy.price_snapshot_deploy --repo "${GITHUB_REPOSITORY}")' in script
    assert script.count(DEPLOY_DISPATCH) == 1
    workflow = WORKFLOW.read_text()
    assert workflow.count("gh workflow run deploy.yml") == 1, "only the last step dispatches deploy.yml"
    assert "actions: write" in workflow
    assert "gh workflow run deploy.yml" not in _publication_script()


def test_a_failed_deploy_step_is_a_named_alert_stage() -> None:
    assert price_refresh_alerts.STAGES[STEP_NAME] == "deploy_dispatch"
    steps = [{"name": "Commit, verify, and push if changed", "number": 27, "conclusion": "success",
              "started_at": iso(NOW), "completed_at": iso(NOW)},
             {"name": STEP_NAME, "number": 31, "conclusion": "failure",
              "started_at": iso(NOW), "completed_at": iso(NOW)}]
    run = {"id": 100, "run_attempt": 1, "head_sha": "a" * 40, "path": ".github/workflows/refresh-prices.yml",
           "head_branch": "main", "repository": {"full_name": price_refresh_alerts.REPOSITORY},
           "event": "schedule", "conclusion": "failure"}
    details = price_refresh_alerts.failed_run(run, [{"steps": steps}])
    assert details is not None
    assert (details["stage"], details["step_number"]) == ("deploy_dispatch", 31)


@dataclass
class StepRun:
    code: int
    output: str
    python: list[list[str]]
    gh: list[list[str]]


def _logged(path: Path) -> list[list[str]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _stub(path: Path, body: str) -> None:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o700)


def _run_step(tmp_path: Path, env: dict[str, str]) -> StepRun:
    bash = shutil.which("bash")
    assert bash, "the workflow step needs bash"
    result = subprocess.run(  # noqa: S603 - actual workflow shell, only python3 and gh are stand-ins
        [bash, "--noprofile", "--norc", "-c", _steps()[-1]["run"]],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
        # The step's only external commands are python3 and gh. Nothing else is
        # on PATH, so no real gh or python3 of this machine can answer.
        env={"PATH": str(tmp_path / "bin"), "GITHUB_REPOSITORY": REPO, "PYTHONDONTWRITEBYTECODE": "1", **env},
    )
    return StepRun(result.returncode, result.stdout + result.stderr,
                   _logged(tmp_path / "python3.jsonl"), _logged(tmp_path / "gh.jsonl"))


RECORD = (
    "import json, os, sys\n"
    "def record(name):\n"
    "    with open(os.path.join(os.environ['STUB_DIR'], name + '.jsonl'), 'a') as log:\n"
    "        log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
)


def _step_with_stubs(tmp_path: Path, printed: str, python_exit: int = 0, gh_exit: int = 0) -> StepRun:
    """The step's own shell, with a python3 that prints `printed` and a gh that only records."""

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir / "python3", RECORD + "record('python3')\n"
          "sys.stdout.write(os.environ['STUB_PRINTS'])\nsys.exit(int(os.environ['STUB_PYTHON_EXIT']))\n")
    _stub(bin_dir / "gh", RECORD + "record('gh')\nsys.exit(int(os.environ['STUB_GH_EXIT']))\n")
    return _run_step(tmp_path, {"STUB_DIR": str(tmp_path), "STUB_PRINTS": printed,
                                "STUB_PYTHON_EXIT": str(python_exit), "STUB_GH_EXIT": str(gh_exit)})


ASKED = [["-m", "scripts.deploy.price_snapshot_deploy", "--repo", REPO]]


def test_the_step_dispatches_deploy_on_dispatch(tmp_path: Path) -> None:
    run = _step_with_stubs(tmp_path, "dispatch\n")
    assert run.code == 0, run.output
    assert run.python == ASKED
    assert run.gh == [DISPATCH_ARGV]
    assert "dispatched deploy.yml for a waiting snapshot" in run.output


def test_the_step_fails_when_the_dispatch_fails(tmp_path: Path) -> None:
    run = _step_with_stubs(tmp_path, "dispatch\n", gh_exit=1)
    assert run.code != 0, run.output
    assert run.gh == [DISPATCH_ARGV]
    assert "dispatched deploy.yml" not in run.output


def test_the_step_runs_no_gh_command_on_wait(tmp_path: Path) -> None:
    run = _step_with_stubs(tmp_path, "wait\n")
    assert run.code == 0, run.output
    assert run.python == ASKED
    assert run.gh == []
    assert "no deploy dispatched" in run.output


@pytest.mark.parametrize("printed, python_exit", [
    ("", 0),  # nothing decided
    ("", 1),  # the check's unknown
    ("dispatch\n", 1),  # a failed check decides nothing, whatever it printed
    ("wait\n", 1),
    ("maybe\n", 0),
    ("dispatch\nwait\n", 0),
    ("dispatch now\n", 0),
    ("Dispatch\n", 0),
])
def test_the_step_fails_without_a_gh_command_on_anything_else(tmp_path: Path, printed: str, python_exit: int) -> None:
    run = _step_with_stubs(tmp_path, printed, python_exit)
    assert run.code != 0, run.output
    assert run.python == ASKED
    assert run.gh == []


def _step_with_the_real_check(tmp_path: Path, answers: dict[str, object]) -> StepRun:
    """The step end to end: its shell, the real module under this interpreter, and a gh answering from a table."""

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "answers.json").write_text(json.dumps(answers))
    _stub(bin_dir / "python3", f"import os, sys\nos.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n")
    _stub(bin_dir / "gh", RECORD + "record('gh')\n"
          "if sys.argv[1:3] == ['workflow', 'run']:\n    sys.exit(0)\n"
          "answers = json.load(open(os.path.join(os.environ['STUB_DIR'], 'answers.json')))\n"
          "asked = ' '.join(sys.argv[1:])\n"
          "if asked not in answers:\n    sys.exit('unexpected gh call: ' + asked)\n"
          "print(json.dumps(answers[asked]))\n")
    return _run_step(tmp_path, {"STUB_DIR": str(tmp_path)})


def test_the_step_end_to_end_dispatches_for_a_snapshot_that_waited_too_long(tmp_path: Path) -> None:
    now = time.time()
    run = _step_with_the_real_check(tmp_path, world([CODE, snapshot(LIMIT + 600, now=now)]))
    assert run.code == 0, run.output
    assert run.gh == [*TO_ACTIVE, DISPATCH_ARGV]
    assert "price_snapshot_deploy: dispatch: " in run.output


def test_the_step_end_to_end_waits_for_a_young_snapshot(tmp_path: Path) -> None:
    now = time.time()
    run = _step_with_the_real_check(tmp_path, world([CODE, snapshot(LIMIT - 600, now=now)]))
    assert run.code == 0, run.output
    assert run.gh == TO_COMPARE
    assert "price_snapshot_deploy: wait: " in run.output


def test_the_step_end_to_end_fails_without_a_dispatch_on_an_unknown(tmp_path: Path) -> None:
    answers = world()
    answers[key(HEAD)] = {"sha": "main"}
    run = _step_with_the_real_check(tmp_path, answers)
    assert run.code != 0, run.output
    assert run.gh == [HEAD]
    assert "price_snapshot_deploy: unknown: main's head is not a 40-hex commit id" in run.output


# The fast path: a snapshot that only takes routes away (a hold, a removal, a
# retirement in effect) is dispatched at once instead of after four hours.

HISTORY = "src/trusted_router/data/model_changes.jsonl"
YOUNG = 3600  # well inside the limit


def ci_runs(sha: str = MAIN) -> list[str]:
    # No --limit, as deploy.yml's gate-on-ci (tests/test_deploy_ci_gate.py pins both).
    return ["run", "list", "--repo", REPO, "--workflow", "ci.yml", "--commit", sha,
            "--json", "databaseId,status,conclusion,event"]


GREEN = [{"databaseId": 501, "status": "completed", "conclusion": "success", "event": "workflow_dispatch"}]
FAST = [*TO_ACTIVE, ci_runs()]


def event(kind: str, model: str = "google/gemma-3-27b-it", *, endpoint: str | None = "google/gemma-3-27b-it@nextbit-eu/prepaid",
          at: float = NOW - YOUNG, effective: float | None = None, event_id: str | None = None,
          before: object = None) -> dict:
    row: dict[str, object] = {"type": kind, "model": model, "before": before, "after": None,
                              "effective_at": iso(at if effective is None else effective),
                              "recorded_at": iso(at), "source": "catalog",
                              "id": event_id or f"{kind}-{model}-{endpoint}-{at}"}
    if endpoint is not None:
        row["endpoint"] = endpoint
    return row


def history_file(*events: dict, removed: tuple[dict, ...] = ()) -> dict:
    lines = [f"-{json.dumps(e, sort_keys=True)}" for e in removed] + [f"+{json.dumps(e, sort_keys=True)}" for e in events]
    return {"filename": HISTORY, "status": "modified", "patch": "@@ -3184,0 +3185,2 @@\n" + "\n".join(lines)}


PRICES_FILE = {"filename": "src/trusted_router/data/openrouter_snapshot.json", "status": "modified",
               "patch": '@@ -1 +1 @@\n-  "prompt": "0.1"\n+  "prompt": "0.2"'}


def fast_world(files: list[dict], *, age: float = YOUNG, ci: object = None, head_runs: list[dict] | None = None,
               active: list[dict] | None = None) -> dict[str, object]:
    commits = [CODE, snapshot(age)]
    answers = world(commits, head_runs=head_runs, active=active)
    answers[key(compare(DELIVERED, MAIN))] = {"status": "ahead", "total_commits": len(commits),
                                              "commits": commits, "files": files}
    answers[key(ci_runs())] = GREEN if ci is None else ci
    return answers


HOLD = event("endpoint_removed")


def test_a_hold_only_snapshot_dispatches_at_once(decide) -> None:
    outcome = decide(fast_world([PRICES_FILE, history_file(HOLD)]))
    assert_dispatches(outcome, FAST)
    assert f"snapshot {SNAPSHOT[:9]} has waited 1.0 h (limit 4 h); protective " in outcome.stderr
    assert "google/gemma-3-27b-it@nextbit-eu/prepaid removed" in outcome.stderr
    assert "fast path" in outcome.stderr


def test_a_removed_model_is_protective(decide) -> None:
    removed = event("model_removed", "mistralai/mistral-large-4-1t-a52b", endpoint=None)
    outcome = decide(fast_world([history_file(removed)]))
    assert_dispatches(outcome, FAST)
    assert "mistralai/mistral-large-4-1t-a52b removed" in outcome.stderr


def test_a_price_only_snapshot_waits_for_the_limit(decide) -> None:
    price = event("pricing_schedule_changed", endpoint=None)
    for files in ([PRICES_FILE], [PRICES_FILE, history_file(price)]):
        outcome = decide(fast_world(files))
        assert_waits(outcome, TO_COMPARE)
        assert "not protective" in outcome.stderr
    # At the limit the old rule dispatches it, without the fast path's CI read.
    assert_dispatches(decide(fast_world([PRICES_FILE], age=LIMIT)), TO_ACTIVE)


def test_a_mixed_snapshot_dispatches_at_once(decide) -> None:
    mixed = history_file(event("endpoint_added", "z-ai/glm-5.4", endpoint="z-ai/glm-5.4@crusoe/prepaid"),
                         event("pricing_schedule_changed", endpoint=None),
                         event("privacy_tier_changed", endpoint=None), HOLD)
    assert_dispatches(decide(fast_world([PRICES_FILE, mixed])), FAST)


def test_re_admitting_or_adding_a_route_waits(decide) -> None:
    added = event("endpoint_added")
    model = event("model_added", "z-ai/glm-5.3", endpoint=None)
    changed_route = event("endpoint_changed")
    for history in (history_file(added), history_file(model), history_file(changed_route)):
        assert_waits(decide(fast_world([history])), TO_COMPARE)


def test_a_removal_the_range_nets_out_waits(decide) -> None:
    # Held, then re-admitted before any rollout: production never saw a change.
    flap = history_file(event("endpoint_removed", at=NOW - 3 * 3600), event("endpoint_added", at=NOW - YOUNG))
    # Added after the delivered release and removed again: production never had it.
    brief = history_file(event("endpoint_added", at=NOW - 3 * 3600), event("endpoint_removed", at=NOW - YOUNG))
    for history in (flap, brief):
        assert_waits(decide(fast_world([history])), TO_COMPARE)
    # Re-admitted, then held again: the hold is what production lacks.
    again = history_file(event("endpoint_removed", at=NOW - 3 * 3600), event("endpoint_added", at=NOW - 2 * 3600),
                         event("endpoint_removed", at=NOW - YOUNG))
    assert_dispatches(decide(fast_world([again])), FAST)


def test_the_history_s_line_order_does_not_stand_in_for_its_time(decide) -> None:
    # The re-admission is recorded later although it is listed first.
    flap = history_file(event("endpoint_added", at=NOW - YOUNG), event("endpoint_removed", at=NOW - 3 * 3600))
    assert_waits(decide(fast_world([flap])), TO_COMPARE)


def test_a_retirement_in_effect_is_protective_and_a_future_or_cancelled_one_is_not(decide) -> None:
    due = event("retirement_scheduled", "qwen/qwen3-32b", endpoint=None, effective=NOW - 60, event_id="r1")
    outcome = decide(fast_world([history_file(due)]))
    assert_dispatches(outcome, FAST)
    assert "retirement of qwen/qwen3-32b in effect" in outcome.stderr
    future = event("retirement_scheduled", "qwen/qwen3-32b", endpoint=None, effective=NOW + 3600, event_id="r2")
    assert_waits(decide(fast_world([history_file(future)])), TO_COMPARE)
    cancel = event("schedule_cancelled", "qwen/qwen3-32b", endpoint=None, before={"id": "r1"})
    assert_waits(decide(fast_world([history_file(due, cancel)])), TO_COMPARE)


def test_a_history_line_the_range_only_moved_is_not_a_new_removal(decide) -> None:
    assert_waits(decide(fast_world([history_file(HOLD, removed=(HOLD,))])), TO_COMPARE)


@pytest.mark.parametrize("files", [
    None,  # no file list
    [{"filename": HISTORY, "status": "modified"}],  # the patch was too large to include
    [{"filename": HISTORY, "status": "modified", "patch": "@@ -1 +1 @@\n+not json"}],
    [{"filename": HISTORY, "status": "modified", "patch": "@@ -1 +1 @@\n+[1, 2]"}],
    [{"filename": f"src/f{n}.json", "status": "modified"} for n in range(300)],  # truncated, history may be beyond
    ["src/trusted_router/data/model_changes.jsonl"],
], ids=["no-files", "no-patch", "not-json", "not-an-event", "300-files", "file-not-an-object"])
def test_a_range_the_check_cannot_classify_keeps_the_four_hour_rule(decide, files: list | None) -> None:
    answers = fast_world([])
    if files is None:
        del answers[key(compare(DELIVERED, MAIN))]["files"]  # type: ignore[attr-defined]
    else:
        answers[key(compare(DELIVERED, MAIN))]["files"] = files  # type: ignore[index]
    outcome = decide(answers)
    assert_waits(outcome, TO_COMPARE)
    assert "cannot classify it as protective" in outcome.stderr


def test_no_fast_dispatch_while_any_deploy_run_on_main_is_in_flight(decide) -> None:
    # Rate limit: hourly protective snapshots coalesce behind the rollout in flight, whatever its commit.
    for run in (active_run(), active_run("1" * 40, 70, status="queued"), active_run(DELIVERED, 71, status="waiting")):
        outcome = decide(fast_world([history_file(HOLD)], active=[run]))
        assert_waits(outcome, TO_ACTIVE)
        assert "coalesces into the next rollout" in outcome.stderr
    # A completed run, or a run of another branch, holds nothing back.
    done = [active_run(status="completed", conclusion="failure"), active_run("2" * 40, 72, branch="hotfix")]
    assert_dispatches(decide(fast_world([history_file(HOLD)], active=done)), FAST)


def test_no_fast_dispatch_while_a_deploy_run_of_main_s_head_is_in_flight(decide) -> None:
    outcome = decide(fast_world([history_file(HOLD)], head_runs=[head_run("in_progress")]))
    assert_waits(outcome, TO_ACTIVE)
    assert "is in flight (88 in_progress -): it carries it" in outcome.stderr


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "success"])
def test_the_fast_path_keeps_one_dispatch_per_head(decide, conclusion: str) -> None:
    # Main's head already had its deploy: no second one, now or at the limit (stuck, as before).
    def answers(age: float) -> dict[str, object]:
        table = fast_world([history_file(HOLD)], age=age, head_runs=[head_run("completed", conclusion)])
        return table | {key(view(88)): SKIPPED_ROLLOUT}

    calls = [*reads(88), RUNS] if conclusion == "success" else TO_ACTIVE
    outcome = decide(answers(YOUNG))
    assert_waits(outcome, calls)
    assert "already had its one automatic deploy" in outcome.stderr
    assert_stuck(decide(answers(LIMIT)), calls)


@pytest.mark.parametrize("runs", [
    [],
    [{"databaseId": 501, "status": "in_progress", "conclusion": None, "event": "workflow_dispatch"}],
    [{"databaseId": 501, "status": "queued", "conclusion": None, "event": "push"}],
    [{"databaseId": 501, "status": "completed", "conclusion": "failure", "event": "push"}],
    [{"databaseId": 501, "status": "completed", "conclusion": "cancelled", "event": "workflow_dispatch"}],
    # Only push and dispatch runs gate a deploy.
    [{"databaseId": 501, "status": "completed", "conclusion": "success", "event": "pull_request"}],
    # The gate reads the newest gated run: an older green one does not count.
    [{"databaseId": 502, "status": "completed", "conclusion": "failure", "event": "workflow_dispatch"},
     {"databaseId": 501, "status": "completed", "conclusion": "success", "event": "workflow_dispatch"}],
], ids=["none", "in-progress", "queued", "failed", "cancelled", "pull-request-only", "newest-failed"])
def test_no_fast_dispatch_before_ci_is_green_on_main_s_head(decide, runs: list[dict]) -> None:
    outcome = decide(fast_world([history_file(HOLD)], ci=runs))
    assert_waits(outcome, FAST)
    assert "no dispatch before CI is green on the same commit" in outcome.stderr


def test_ci_green_reads_the_newest_gated_run(decide) -> None:
    runs = [{"databaseId": 503, "status": "completed", "conclusion": "failure", "event": "pull_request"},
            {"databaseId": 502, "status": "completed", "conclusion": "success", "event": "push"},
            {"databaseId": 501, "status": "completed", "conclusion": "failure", "event": "workflow_dispatch"}]
    outcome = decide(fast_world([history_file(HOLD)], ci=runs))
    assert_dispatches(outcome, FAST)
    assert f"ci.yml run 502 of main's head {MAIN[:9]} is completed success" in outcome.stderr


@pytest.mark.parametrize("runs", [{"message": "Not Found"}, [501]], ids=["not-a-list", "not-runs"])
def test_unreadable_ci_runs_are_unknown(decide, runs: object) -> None:
    assert_unknown(decide(fast_world([history_file(HOLD)], ci=runs)))


def test_a_ci_read_that_never_answers_is_unknown(decide) -> None:
    outcome = decide(fast_world([history_file(HOLD)]), first={key(ci_runs()): [None] * 4})
    assert_unknown(outcome)
    assert outcome.calls == [*TO_ACTIVE, *[ci_runs()] * 4]


def test_the_step_end_to_end_dispatches_a_young_protective_snapshot(tmp_path: Path) -> None:
    now = time.time()
    answers = fast_world([PRICES_FILE, history_file(event("endpoint_removed", at=now - YOUNG))])
    commits = [CODE, snapshot(YOUNG, now=now)]
    answers[key(compare(DELIVERED, MAIN))] = {"status": "ahead", "total_commits": 2, "commits": commits,
                                              "files": [PRICES_FILE, history_file(event("endpoint_removed",
                                                                                        at=now - YOUNG))]}
    run = _step_with_the_real_check(tmp_path, answers)
    assert run.code == 0, run.output
    assert run.gh == [*FAST, DISPATCH_ARGV]
    assert "fast path" in run.output
