import json
import math
import os
import re
import shlex
import shutil
import subprocess
import textwrap
import time
import tomllib
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import pytest
import yaml

from scripts.deploy.price_snapshot_deploy import SNAPSHOT_SUBJECT_PREFIX
from scripts.pricing import accepted_snapshot_ci
from scripts.pricing.refresh_inputs import QUARANTINE_INPUTS, checked_inputs, refresh_inputs
from tests.patience import HANG

ROOT = Path(__file__).resolve().parents[1]
REFRESH_INPUTS = refresh_inputs()
CHECKED_INPUTS = checked_inputs()
DEPLOY_DISPATCH = 'gh workflow run deploy.yml --ref main --repo "${GITHUB_REPOSITORY}" -f track_main=true'
# External commands in the extracted step. Shell builtins/functions (echo,
# test/[ /[[, trap, cleanup_branch, etc.) need no executable. The allowlisted
# PATH also makes a newly introduced, unlisted command fail rather than escape.
PARSER = "scripts/pricing/parsers/fixture.py"
PUBLICATION_COMMANDS = {
    "bash": "real", "git": "wrapped", "jq": "real", "cat": "real",
    "date": "wrapped", "seq": "real", "mktemp": "real", "grep": "real", "gh": "fake", "sleep": "fake",
    "uv": "fake", "timeout": "real",
}


def test_routing_evidence_refresh_uses_catalog_publication_gates():
    workflow = yaml.safe_load((ROOT / ".github/workflows/refresh-prices.yml").read_text())
    steps = workflow["jobs"]["refresh"]["steps"]
    evidence = next(step for step in steps if step.get("id") == "routing_evidence")
    publication = next(step for step in steps if step.get("name") == "Commit, verify, and push if changed")
    assert evidence["continue-on-error"] is True
    assert "update_provider_throughput_rank.py --write --min-age-hours 24" in evidence["run"]
    assert steps.index(evidence) < steps.index(publication)
    assert "src/trusted_router/data/provider_routing_evidence.json" in publication["run"]
    assert any(step.get("if") == "steps.routing_evidence.outcome == 'failure'"
               and "GITHUB_STEP_SUMMARY" in step.get("run", "") for step in steps)


def publication_prerequisites() -> dict[str, str]:
    commands = {
        name: shutil.which(name) for name, kind in PUBLICATION_COMMANDS.items() if kind != "fake"
    }
    missing = [name for name, path in commands.items() if path is None]
    if missing:
        reason = f"Price-refresh publication tests require on PATH: {', '.join(missing)}"
        if any(os.environ.get(name, "").lower() not in {"", "0", "false"}
               for name in ("GITHUB_ACTIONS", "CI")):
            pytest.fail(reason)
        pytest.skip(reason)
    return {name: path for name, path in commands.items() if path is not None}


@pytest.fixture
def publication_script() -> str:
    workflow = yaml.safe_load((ROOT / ".github/workflows/refresh-prices.yml").read_text())
    steps = [
        step for job in workflow["jobs"].values() for step in job.get("steps", [])
        if step.get("name") == "Commit, verify, and push if changed"
    ]
    assert len(steps) == 1, "Expected exactly one price-refresh publication step"
    script = steps[0].get("run")
    assert isinstance(script, str) and script.strip(), "Publication step has no run script"
    return script


def remove_publication_guard(script: str, guard: str) -> str:
    """Negative controls change only the in-memory script, never the workflow."""
    if guard == "conclusion":
        before, after = 'if [ "${conclusion}" = "success" ]; then', "if true; then"
    elif guard in {"completion", "accept_pending"}:
        before, after = 'if [ "${status}" = "completed" ]; then', "if true; then"
        if guard == "accept_pending":
            script = remove_publication_guard(script, "conclusion")
    elif guard == "late_bridge":
        # Post the statuses after publish_snapshot's main push.
        start = script.index('ci_url="${GITHUB_SERVER_URL}')
        end = script.index("push_log=$(mktemp)", start)
        bridge = script[start:end]
        script = script[:start] + script[end:]
        after_push = script.index("# The push outcome is the caller's to act on.")
        return script[:after_push] + bridge + script[after_push:]
    elif guard == "head_sha":
        before, after = r'map(select(.headSha == \"${SNAPSHOT_SHA}\"))', "."
    elif guard == "main_moved":
        # Only disable the pre-push guard; retain the push-race recovery guard.
        before, after = 'if [ "${main_sha}" = "${PUBLISH_BASE}" ]; then', "if true; then"
    elif guard == "poll_workflow":
        before, after = "--workflow ci.yml \\", "--workflow deploy.yml \\"
    elif guard == "poll_event":
        before, after = "--event workflow_dispatch \\", "--event push \\"
    elif guard == "unverified_commit":
        before = 'ci_url="${GITHUB_SERVER_URL}'
        after = ('git commit --allow-empty -m "Never ran CI"\n'
                 'SNAPSHOT_SHA=$(git rev-parse HEAD)\n' + before)
    elif guard == "unverified_commit_before_dispatch":
        before = "if ! timeout -k 10 120 gh workflow run ci.yml \\\n"
        after = 'git commit --allow-empty -m "Never ran CI"\n' + before
    elif guard == "poll_by_listing":
        # Keep re-reading the branch listing after the run was found.
        before = 'if [ -n "${ci_run_id}" ]; then\n      # Once the listing has found the run'
        after = 'if false; then\n      # Once the listing has found the run'
    elif guard == "skip_branch_push":
        before = 'timeout -k 10 120 git push --force origin "HEAD:refs/heads/${BRANCH}"'
        after = f"if false; then {before}; fi"
    elif guard == "deploy_dispatch":
        # Put back the deploy dispatch publication made after its main push.
        before = "# GITHUB_TOKEN pushes do not start"
        after = f"{DEPLOY_DISPATCH}\n{before}"
    elif guard == "stale_attempt":
        # Read the failed attempt, still visible just after the rerun request,
        # as the rerun's own answer.
        before = 'if [ -n "${ci_rerun_attempt}" ] && [ "${attempt}" -lt "${ci_rerun_attempt}" ]; then'
        after = "if false; then"
    elif guard == "unbounded_rerun":
        before = 'if [ -n "${ci_red}" ] && [ -z "${ci_rerun_attempt}" ]; then'
        after = 'if [ -n "${ci_red}" ]; then'
    elif guard == "input_check":
        # Carry a snapshot whatever main changed.
        before = 'if ! git diff --quiet "${REFRESH_BASE}" "${target}" -- "${refresh_inputs[@]}"; then'
        after = "if false; then"
    elif guard == "checked_inputs_unchecked":
        # Carry over a checked input's change without the model-change check.
        before, after = 'if ! model_changes_hold "${carried}"; then', "if false; then"
    elif guard == "base_is_the_dispatch_sha":
        # Measure main's changes from the run's creation, as before.
        before, after = "REFRESH_BASE=$(git rev-parse HEAD^)", 'REFRESH_BASE="${GITHUB_SHA}"'
    elif guard == "no_push_retry":
        # The single-attempt main push that GitHub's lagging hook defeated.
        before, after = "for push_try in 1 2 3 4; do", "for push_try in 4; do"
    elif guard == "retry_any_rejection":
        # Retry every protection rejection, not only absent required checks.
        start = script.index('if [ "${push_try}" -ge 4 ] || \\')
        end = script.index("; then", script.index("(is|are) expected", start))
        before, after = script[start:end], 'if [ "${push_try}" -ge 4 ]'
    elif guard == "accept_red_main":
        # Build on main whatever its own CI concluded.
        before = 'if [ "${parent_ci}" != green ] && [ "${parent_ci}" != pending ]; then'
        after = "if false; then"
    elif guard == "accept_parser":
        # Accept a snapshot that changes a self-healed parser.
        before, after = 'if [ -z "${snapshot_data_only}" ]; then', "if false; then"
    elif guard == "no_accepted_ci":
        # Leave the accepted SHA without its own exact-SHA CI run.
        before = ('if timeout -k 10 120 gh workflow run ci.yml --ref "${BRANCH}" --repo "${GITHUB_REPOSITORY}" '
                  '-f scope=paths; then')
        after = "if true; then"
    elif guard == "reproduce_unreset_tree":
        # Reproduce on the working tree as the refresh left it, not the tested SHA's.
        before, after = "git reset -q --hard HEAD || return 1", ":"
    elif guard == "reproduce_free":
        # Let the reproduction's time cost the round's poll budget nothing.
        before = 'ci_poll_limit=$(( ci_poll_limit - $(since "${reproduce_started}") / 15 ))'
        after = ":"
    elif guard == "reproduce_tree_left":
        # Leave the tree as the reproduction left it.
        before, after = 'git reset -q --hard "${SNAPSHOT_SHA}" || restored=""', ":"
    elif guard == "reproduce_restore_not_fatal":
        # A tree that cannot be put back answers "not reproduced", as before.
        before = 'stopping without publishing"\n    exit 1'
        after = 'stopping without publishing"\n    return 1'
    elif guard == "no_dispatch_deadline":
        # Dispatch a CI run however late it is.
        before = 'if [ "$(elapsed)" -ge "${CI_WAIT_DEADLINE}" ]; then\n    queue_recompute'
        after = 'if false; then\n    queue_recompute'
    elif guard == "deadline_checked_before_push":
        # Check the dispatch deadline before the branch push, as before.
        push = 'timeout -k 10 120 git push --force origin "HEAD:refs/heads/${BRANCH}"\n'
        check = ('if [ "$(elapsed)" -ge "${CI_WAIT_DEADLINE}" ]; then\n'
                 '    queue_recompute "no time remains to wait for an exact-SHA CI run"\n'
                 '    exit 0\n'
                 '  fi\n')
        between = ("  # A CI run dispatched now could not be waited for: no time remains.\n"
                   "  # Checked just before the dispatch, after the push took its time.\n  ")
        before, after = push + between + check, check + "  " + push
    elif guard == "discovery_from_the_deadline":
        # Look for an unlisted run until minute 220, however late its dispatch returned.
        before = 'if [ "$(since "${dispatched_at}")" -ge $(( 10 * 60 )) ]; then\n        ci_wait_limit="the refresh\'s'
        after = 'if [ "$(elapsed)" -ge $(( CI_WAIT_DEADLINE + 10 * 60 )) ]; then\n        ci_wait_limit="the refresh\'s'
    elif guard == "deadline_drops_discovery":
        # Stop at the CI wait deadline before the dispatched run is found.
        before = 'if [ -n "${ci_run_id}" ]; then\n        ci_wait_limit='
        after = 'if true; then\n        ci_wait_limit='
    elif guard == "reproduce_tree_unchecked":
        # Trust the reset to have put the snapshot's files back.
        before = '! tree_status=$(git status --porcelain --untracked-files=no) || [ -n "${tree_status}" ]; then'
        after = "false; then"
    elif guard == "reproduce_status_unchecked":
        # Read the status without checking that it ran, as before.
        before = '! tree_status=$(git status --porcelain --untracked-files=no) || [ -n "${tree_status}" ]; then'
        after = '[ -n "$(git status --porcelain --untracked-files=no)" ]; then'
    elif guard == "reproduce_head_unchecked":
        # Trust the reset to have put HEAD back on the snapshot.
        before = '! head=$(git rev-parse HEAD) || [ "${head}" != "${SNAPSHOT_SHA}" ]; then'
        after = "false; then"
    elif guard == "reproduce_leftover_status_unchecked":
        # Read the status of the published-only files without checking that it ran.
        before = ('! leftover=$(git status --porcelain --untracked-files=all --ignored -- "${published_only[@]}") || \\\n'
                  '       [ -n "${leftover}" ]; then')
        after = '[ -n "$(git status --porcelain --untracked-files=all --ignored -- "${published_only[@]}")" ]; then'
    elif guard == "reproduce_leftovers_kept":
        # Leave untracked whatever a cut-off read-tree wrote.
        before, after = 'if [ "${#published_only[@]}" -gt 0 ]; then\n    git clean', "if false; then\n    git clean"
    elif guard == "reproduce_without_time":
        # Reproduce (and rerun) a failure however late it is read.
        before = "if ! ci_time_left; then\n            echo \"::warning title=Snapshot CI not rerun::"
        after = before.replace("if ! ci_time_left;", "if false;")
    elif guard == "rerun_without_time":
        # Rerun after the reproduction however much time it took.
        before = "if ! rerun_time_left; then\n                echo \"::warning title=Snapshot CI not rerun::"
        after = before.replace("if ! rerun_time_left;", "if false;")
    elif guard == "rerun_window_unreserved":
        # Rerun whenever a reproduction may start, as before: the search for
        # the rerun then outlasts the deadline or the poll budget.
        before = ('[ $(( $(elapsed) + 130 + 10 * 60 )) -le "${CI_WAIT_DEADLINE}" ] && \\\n'
                  '    [ $(( poll + 40 )) -le "${ci_poll_limit}" ]')
        after = '[ "$(elapsed)" -lt "${CI_WAIT_DEADLINE}" ] && [ "${poll}" -lt "${ci_poll_limit}" ]'
    elif guard == "unchecked_dispatch":
        # A plain dispatch, as before: one that fails stops the step, its run
        # (if it started) left going.
        before = "if ! timeout -k 10 120 gh workflow run ci.yml \\\n"
        after = "gh workflow run ci.yml \\\n"
        assert script.count("-f scope=paths; then\n    dispatch_failed=1") == 1
        script = script.replace("-f scope=paths; then\n    dispatch_failed=1",
                                "-f scope=paths\n  if false; then\n    dispatch_failed=1")
    elif guard == "failed_dispatch_search_unbounded":
        # Look for the run of a failed dispatch as long as for any other.
        before = 'if [ -n "${dispatch_failed}" ] && [ -z "${ci_run_id}" ]'
        after = 'if false && [ -z "${ci_run_id}" ]'
    elif guard == "no_landed_check":
        # Read a push cut off after it landed as a race, as before.
        before = 'if git merge-base --is-ancestor "${SNAPSHOT_SHA}" origin/main; then'
        after = "if false; then"
    elif guard == "landed_only_at_the_head":
        # Count a cut-off push as landed only while main is still the
        # snapshot, as before: a merge on top made it a race.
        before = 'if git merge-base --is-ancestor "${SNAPSHOT_SHA}" origin/main; then'
        after = 'if [ "$(git rev-parse origin/main)" = "${SNAPSHOT_SHA}" ]; then'
    elif guard == "rerun_never_looked_for":
        # A rerun request that fails cancels the run at once, as before.
        before = 'looking for its rerun in case it started"\n                fi\n'
        after = ('looking for its rerun in case it started"\n'
                 'timeout -k 5 25 gh run cancel "${ci_run_id}" --repo "${GITHUB_REPOSITORY}" || true\n'
                 'echo "could not rerun the failed jobs of ci run ${ci_run_id}"\nexit 1\nfi\n')
    elif guard == "rerun_window_only_on_failure":
        # Look for the rerun only when its request failed, as before: one
        # that succeeded but never lists its attempt is waited out.
        before = ('looking for its rerun in case it started"\n                fi\n'
                  '                ci_rerun_requested_at=$(uptime_now)\n')
        after = ('looking for its rerun in case it started"\n'
                 '                  ci_rerun_requested_at=$(uptime_now)\n                fi\n')
    elif guard == "rerun_search_needs_a_read":
        # End the search for the rerun only on a poll that read the run, as
        # before: polls that fail keep it going.
        start = script.index('if [ -n "${ci_rerun_requested_at}" ] && [ "$(since')
        end = script.index("exit 1\n    fi\n", start) + len("exit 1\n    fi\n")
        check = script[start:end]
        script = script[:start] + script[end:]
        before = "# The loop's first check ends the search for the rerun.\n"
        after = before + check
    elif guard == "rerun_looked_for_forever":
        # Look for a requested rerun until the round's time ends.
        before = ('if [ -n "${ci_rerun_requested_at}" ] && '
                  '[ "$(since "${ci_rerun_requested_at}")" -ge $(( 10 * 60 )) ]; then')
        after = "if false; then"
    elif guard == "no_publish_deadline":
        # Start the exact publication however late the run passed.
        before = 'if ! publish_time_left; then\n    queue_recompute "no time remains to publish'
        after = 'if false; then\n    queue_recompute "no time remains to publish'
    elif guard == "no_accept_deadline":
        # Start an acceptance try however late it is.
        before = 'if ! publish_time_left; then\n      queue_recompute "no time remains to accept'
        after = 'if false; then\n      queue_recompute "no time remains to accept'
    elif guard == "round_deadline_from_publication":
        # Count the round deadline from publication, as before the job's start was recorded.
        before = "ROUND_START_DEADLINE=$(( 156 * 60 ))"
        after = "ROUND_START_DEADLINE=$(( $(elapsed) + 150 * 60 ))"
    elif guard == "no_ci_wait_deadline":
        # Wait out every round's 480 polls whatever the time.
        before = ('if [ $(( poll % 4 )) -eq 1 ] && [ -z "${ci_rerun_requested_at}" ] && '
                  '[ "$(elapsed)" -ge "${CI_WAIT_DEADLINE}" ]; then')
        after = "if false; then"
    elif guard == "rerun_search_cut_by_deadline":
        # End the wait at the time limit while a rerun is still looked for.
        before = '[ -z "${ci_rerun_requested_at}" ] && [ "$(elapsed)" -ge "${CI_WAIT_DEADLINE}" ]'
        after = '[ "$(elapsed)" -ge "${CI_WAIT_DEADLINE}" ]'
    else:
        raise AssertionError(f"Unknown mutation: {guard}")
    assert script.count(before) == 1, f"Mutation target missing or ambiguous: {guard}"
    return script.replace(before, after, 1)


# The machine's uptime, in seconds, when a test's publication step begins.
FAKE_UPTIME0 = 100_000

# Wall-clock steps forward and back of an hour and of three hours. The
# step's limits read only the uptime clock, so none may change what they
# decide, whenever the step comes.
WALL_STEPS = (3600, -3600, 10800, -10800)


def stepped(point: int | str, wall: int | None) -> tuple[int | str, int] | None:
    """A run's wall_step: WALL seconds at POINT, or none."""
    return None if wall is None else (point, wall)

# The wall-clock limit of a wait of hundreds of polls. Each poll
# runs about a dozen short processes (the step's jq, timeout and git, the
# fake gh and sleep) and no real sleep: about 15 seconds for 182 polls and
# 40 for 480 on an idle machine, about 45 for 480 beside three other test
# workers, and many times that on a loaded machine (240 seconds once cut off
# the 182-poll wait). The limit stays under pytest's own 600-second timeout
# (pyproject.toml), so a hang still fails the test, with the step's output.
# Every other run keeps 60 seconds.
LONG_WAIT_SECONDS = 540


def test_the_long_wait_limit_stays_under_pytests_own_timeout() -> None:
    options = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    # Room for the fixture's setup and the test's own checks after the wait.
    assert LONG_WAIT_SECONDS + 30 <= int(options["timeout"])


@dataclass
class PublicationRepo:
    root: Path
    env: dict[str, str]
    script: str
    base: str = ""
    previous: str = ""
    moved: str = ""

    @property
    def clone(self) -> Path:
        return self.root / "clone"

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(  # noqa: S603 -- isolated local repositories; file protocol only
            [str(self.root / "bin/git"), *args], cwd=cwd or self.clone,
            env=self.env, text=True, capture_output=True, timeout=HANG,
        )
        assert result.returncode == 0, f"git {args}: {result.stdout}{result.stderr}"
        return result.stdout.strip()

    @property
    def main(self) -> str:
        return self.git("rev-parse", "refs/heads/main", cwd=self.root / "origin.git")

    @property
    def dispatched_sha(self) -> str:
        shas = self.dispatched_shas
        assert len(shas) == 1, "Expected one resolved CI dispatch"
        return shas[0]

    @property
    def dispatched_shas(self) -> list[str]:
        dispatches = [event for event in self.events if event[0] == "ci-dispatch"]
        assert all(event[1] == "automation/price-refresh-42" for event in dispatches)
        return [event[2] for event in dispatches]

    @property
    def calls(self) -> list[list[str]]:
        return [event[1:] for event in self.events if event[0] == "gh"]

    @property
    def events(self) -> list[list[str]]:
        log = self.root / "events.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    @property
    def dispatches(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["workflow", "run"]]

    def dispatch(self, workflow: str, ref: str) -> list[str]:
        call = ["workflow", "run", workflow, "--ref", ref, "--repo", self.env["GITHUB_REPOSITORY"]]
        # The publication gate asks ci.yml for scope=paths: without it a
        # dispatch runs the complete matrix, data-only commits included.
        return call + (["-f", "scope=paths"] if workflow == "ci.yml" else [])

    def run(
        self, *, conclusion: str = "success", wrong_sha: bool = False,
        move_main: str | None = None, changed: bool = True, mutation: str | None = None,
        advance_main: dict[str, object] | None = None, premove: str | None = None,
        inputs: bool = True,
        checked: bool = True,
        quarantined: bool = False,
        lifted: bool = False,
        model_changes: str | None = None,
        run_states: list[tuple[str, str | None] | tuple[str, str | None, int]] | None = None,
        status_fault: str | None = None,
        status_missing_reads: int = 0,
        polls: list[list[dict[str, object]]] | None = None,
        rerun_fault: str | None = None,
        rerun_seconds: int = 0,
        protection_rejects: int = 0,
        protection_message: str | None = None,
        protection_moves_main: bool = False,
        parser_change: bool = False,
        main_ci: list[dict[str, object]] | None = None,
        failed_jobs: list[str] | None = None,
        base_retry: dict[str, object] | None = None,
        main_ci_fault: str | None = None,
        listing_moves_main: bool = False,
        poll_move: tuple[int, str] | None = None,
        reproduce: str | None = None,
        reproduce_seconds: int = 0,
        reproduce_leaves_published: bool = False,
        reproduce_moves_head: bool = False,
        reset_fault: str | None = None,
        started_minutes_ago: int | None = None,
        dispatch_seconds: int = 0,
        branch_push_seconds: int = 0,
        dispatch_faults: list[str | None] | None = None,
        git_status_fails: str | None = None,
        main_push_cut_off: str | None = None,
        reproduce_leaves_untracked: bool = False,
        clean_noop: bool = False,
        snapshot_renames: tuple[str, str] | None = None,
        poll_faults: list[int | str] | None = None,
        wall_step: tuple[int | str, int] | None = None,
        uptime_fault: int | None = None,
        main_push_seconds: int = 0,
        wall_seconds: float = 60,
    ) -> subprocess.CompletedProcess[str]:
        if changed:
            snapshot = self.clone / "src/trusted_router/data/openrouter_snapshot.json"
            snapshot.write_text('{"generated": true}\n')
            self.git("add", str(snapshot))
        if snapshot_renames is not None:
            # The snapshot commit also renames a published file: the old
            # path is one only the published tree has.
            self.git("mv", "--", *snapshot_renames)
        # A self-healed parser in the same snapshot.
        if parser_change:
            (self.clone / PARSER).write_text('{"healed": true}\n')
            self.git("add", PARSER)
        states = run_states if run_states is not None else [("completed", conclusion)]
        # `polls` is the listing at each poll, verbatim; otherwise one run per poll.
        # A third element is the run attempt; gh reports 1 before any rerun.
        scenario: dict[str, object] = {"polls": polls if polls is not None else [[{
            "databaseId": 1234, "headSha": self.base if wrong_sha else "$DISPATCHED_SHA",
            "status": state[0], "conclusion": state[1], **({"attempt": state[2]} if len(state) == 3 else {}),
        }] for state in states]}
        if rerun_fault:
            scenario["rerun_fault"] = rerun_fault
        if rerun_seconds:
            # A rerun request that moves the fake clock on by this much.
            scenario["rerun_seconds"] = rerun_seconds
        if reproduce is not None:
            # The offline reproduction of a failed run (fake uv): fails,
            # passes (the default, a flake) or error.
            scenario["reproduce"] = reproduce
        if reproduce_seconds:
            scenario["reproduce_seconds"] = reproduce_seconds
        if reproduce_leaves_published:
            scenario["reproduce_leaves_published"] = True
        if reproduce_moves_head:
            scenario["reproduce_moves_head"] = True
        if reset_fault is not None:
            scenario["reset_fault"] = reset_fault
        if dispatch_seconds:
            # A ci.yml dispatch that moves the fake clock on by this much.
            scenario["dispatch_seconds"] = dispatch_seconds
        if branch_push_seconds:
            # A push of the round's CI branch that moves the fake clock on.
            scenario["branch_push_seconds"] = branch_push_seconds
        if dispatch_faults is not None:
            # Per ci.yml dispatch call: None, "before" (no run) or "after" (run started).
            scenario["dispatch_faults"] = dispatch_faults
        if git_status_fails:
            scenario["git_status_fails"] = git_status_fails
        if main_push_cut_off is not None:
            # The first main push cut off by its timeout: "landed",
            # "landed_then_merged" (another merge on top before the fetch) or "lost".
            scenario["main_push_cut_off"] = main_push_cut_off
        if main_push_seconds:
            # Every main push moves the fake clock on by this much.
            scenario["main_push_seconds"] = main_push_seconds
        if poll_faults is not None:
            # The polls (run list or view calls, per dispatch, 1-based) that
            # fail as a timed-out call does: numbers, or "N+" for N onwards.
            scenario["poll_faults"] = poll_faults
        if reproduce_leaves_untracked:
            scenario["reproduce_leaves_untracked"] = True
        if clean_noop:
            scenario["clean_noop"] = True
        env = dict(self.env)
        # The fake clocks start at a fixed uptime and epoch: only the step's
        # own fake waits move them, never the test's real time
        # (tests/fixtures/refresh_publish_clock.sh).
        env["FAKE_EPOCH"] = str(int(time.time()))
        env["FAKE_UPTIME0"] = str(FAKE_UPTIME0)
        (self.root / "clock-offset").write_text(f"{FAKE_UPTIME0}\n")
        (self.root / "uptime").write_text(f"{FAKE_UPTIME0}.42 4242.17\n")
        if wall_step is not None:
            # The wall clock alone (the fake date) steps by these seconds at
            # this point: a poll (per dispatch, 1-based), or "dispatch",
            # "rerun", "reproduce" or "branch_push" (during that call).
            (self.root / "wall-step").write_text(f"{wall_step[0]} {wall_step[1]}\n")
        if uptime_fault is not None:
            # From this poll (per dispatch, 1-based) on, the uptime cannot be read.
            (self.root / "uptime-fault-at").write_text(f"{uptime_fault}\n")
        if started_minutes_ago is not None:
            # The job's first step's record of when the refresh began.
            env["REFRESH_STARTED_UPTIME"] = str(FAKE_UPTIME0 - started_minutes_ago * 60)
        if move_main:
            peer = self.root / "peer"
            self.git("clone", "-q", str(self.root / "origin.git"), str(peer))
            if move_main == "forward":
                self.git("commit", "-qm", "Concurrent main update", "--allow-empty", cwd=peer)
                self.moved = self.git("rev-parse", "HEAD", cwd=peer)
            else:
                assert move_main == "backward"
                self.moved = self.previous
            scenario["move_main"] = {"clone": str(peer), "sha": self.moved}
        if advance_main is not None or premove is not None:
            peer = self.root / "peer"
            self.git("clone", "-q", str(self.root / "origin.git"), str(peer))
            if premove is not None:
                # Main moved while the refresh ran, before publication began.
                self.peer_commit(peer, premove or None)
                self.moved = self.git("rev-parse", "HEAD", cwd=peer)
            if advance_main is not None:
                scenario["advance_main"] = {"clone": str(peer), **advance_main}
                if advance_main["path"]:
                    (peer / str(advance_main["path"])).parent.mkdir(parents=True, exist_ok=True)
        inputs_path = self.root / "refresh-inputs.txt"
        listing = list(QUARANTINE_INPUTS) if quarantined else REFRESH_INPUTS
        inputs_path.write_text("".join(f"{spec}\n" for spec in listing) if inputs else "")
        (self.root / "refresh-lifts.json").write_text(
            json.dumps(["tests/test_recovered.py::test_prices"] if lifted else []))
        if checked:
            paths = ["."] if lifted else ([] if quarantined else CHECKED_INPUTS)
            (self.root / "refresh-checked-inputs.txt").write_text(
                "".join(f"{spec}\n" for spec in paths))
        if model_changes is not None:
            # The carried snapshot's model-change check (fake uv): passes (the default) or fails.
            scenario["model_changes"] = model_changes
        if status_fault:
            scenario["status_fault"] = status_fault
        scenario["status_missing_reads"] = status_missing_reads
        scenario["protection_rejects"] = protection_rejects
        if protection_moves_main:
            scenario["protection_moves_main"] = True
        if protection_message is not None:
            scenario["protection_message"] = protection_message
        if main_ci is not None:
            scenario["main_ci"] = main_ci
        if failed_jobs is not None:
            scenario["failed_jobs"] = failed_jobs
        if base_retry is not None:
            scenario["base_retry"] = base_retry
        if main_ci_fault is not None:
            scenario["main_ci_fault"] = main_ci_fault
        if listing_moves_main:
            assert advance_main is not None, "listing_moves_main uses advance_main's peer clone and path"
            scenario["listing_moves_main"] = True
        if poll_move is not None:
            assert advance_main is not None, "poll_move uses advance_main's peer clone"
            scenario["poll_move"] = {"poll": poll_move[0], "path": poll_move[1]}
        (self.root / "scenario.json").write_text(json.dumps(scenario))
        script = remove_publication_guard(self.script, mutation) if mutation else self.script
        # Relocate only the workflow's fixed scratch paths. Gate logic and all
        # polling iterations run verbatim; the fake sleep moves the fake
        # clock on instead of waiting.
        for name in ("spike-summary.txt", "refresh-summary.txt", "commit-msg.txt", "refresh-inputs.txt",
                     "refresh-checked-inputs.txt", "refresh-lifts.json"):
            script = script.replace(
                f"/tmp/{name}", shlex.quote(str(self.root / name)),  # noqa: S108 -- relocate workflow paths
            )
        script_path = self.root / "publish.sh"
        script_path.write_text(script)
        result = subprocess.run(  # noqa: S603 -- real workflow, local git and fake gh only
            [str(self.root / "bin/bash"), "--noprofile", "--norc", str(script_path)],
            cwd=self.clone, env=env, capture_output=True, text=True, timeout=wall_seconds,
        )
        # Every exit path must leave only main on the remote, including the
        # no-change path (which must not create a temporary branch at all).
        assert self.git(
            "for-each-ref", "--format=%(refname)", "refs/heads", cwd=self.root / "origin.git",
        ) == "refs/heads/main", result.stdout + result.stderr
        return result

    def peer_commit(self, peer: Path, path: str | None) -> None:
        if path:
            with (peer / path).open("a") as handle:
                handle.write("concurrent change\n")
            self.git("add", "--", path, cwd=peer)
            self.git("commit", "-qm", "Concurrent main update", cwd=peer)
        else:
            self.git("commit", "-qm", "Concurrent main update", "--allow-empty", cwd=peer)
        self.git("push", "-q", "origin", "HEAD:main", cwd=peer)
        (self.root / "events.jsonl").write_text("")  # Not the step's own push.


@pytest.fixture
def publication_repo(tmp_path: Path, publication_script: str) -> PublicationRepo:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git_exec_path = ""
    commands = publication_prerequisites()
    for name, executable in commands.items():
        if name == "git":
            # macOS /usr/bin/git is an Xcode launcher; resolve the real binary
            # before stripping the environment to avoid repeated tool discovery.
            git_exec_path = subprocess.run(  # noqa: S603 -- discover installed git locally
                [executable, "--exec-path"], text=True, capture_output=True, check=True, timeout=HANG,
            ).stdout.strip()
            real_git = Path(git_exec_path) / "git"
            if real_git.is_file():
                executable = str(real_git.resolve())
            commands[name] = executable
        elif PUBLICATION_COMMANDS[name] != "wrapped":
            (bin_dir / name).symlink_to(executable)
    # An allowlisted PATH prevents accidentally calling a real gh or another
    # network client if the workflow changes. Git only permits local transports.
    # The uptime clock (REFRESH_UPTIME_FILE) and date run on fake clocks
    # that sleep and the other doubles move on instead of waiting
    # (refresh_publish_clock.sh).
    for name in ("gh", "git", "uv", "date", "sleep"):
        path = bin_dir / name
        fixture = (ROOT / f"tests/fixtures/refresh_publish_{name}.sh").read_text()
        path.write_text(f"#!{commands['bash']}\n" + fixture.split("\n", 1)[1])
        path.chmod(0o700)
    shutil.copyfile(ROOT / "tests/fixtures/refresh_publish_events.sh", tmp_path / "record-event.sh")
    shutil.copyfile(ROOT / "tests/fixtures/refresh_publish_clock.sh", tmp_path / "clock.sh")
    empty = tmp_path / "empty"
    empty.mkdir()
    env = {
        "PATH": str(bin_dir), "TMPDIR": str(tmp_path), "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TEMPLATE_DIR": str(empty), "GIT_ALLOW_PROTOCOL": "file",
        "GIT_EXEC_PATH": git_exec_path,
        "REAL_GIT": commands["git"], "REAL_DATE": commands["date"],
        "REFRESH_UPTIME_FILE": str(tmp_path / "uptime"),
        "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": str(empty), "GIT_CONFIG_KEY_1": "commit.gpgsign",
        "GIT_CONFIG_VALUE_1": "false", "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GITHUB_RUN_ID": "42", "GITHUB_REPOSITORY": "fixture/quill-router",
        "GITHUB_SERVER_URL": "https://github.invalid", "GITHUB_API_URL": "https://api.github.invalid",
        "GITHUB_OUTPUT": str(tmp_path / "github-output"),
        "GH_TOKEN": "offline-fixture",  # noqa: S105 -- deliberately fake credential
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    repo = PublicationRepo(tmp_path, env, publication_script)
    repo.git("init", "-q", "--bare", "--initial-branch=main", "origin.git", cwd=tmp_path)
    repo.git("clone", "-q", str(tmp_path / "origin.git"), "clone", cwd=tmp_path)
    # Track one file in every git-add path so the real command cannot fail on
    # missing pathspecs before reaching the gate being tested.
    for name in (
        "src/trusted_router/data/openrouter_snapshot.json",
        "src/trusted_router/data/openrouter_reasoning.json",
        "src/trusted_router/data/featherless_directory.json",
        "src/trusted_router/data/speech_pricing.json",
        "src/trusted_router/data/transcription_pricing.json",
        "src/trusted_router/data/provider_routing_evidence.json",
        "src/trusted_router/data/model_routing_evidence.json",
        "src/trusted_router/data/provider_models/fixture.json",
        "src/trusted_router/data/model_changes.jsonl",
        "src/trusted_router/data/model_changes_state.json",
        "src/trusted_router/static/og/providers/fixture.png",
        "scripts/pricing/parsers/fixture.py",
        "scripts/pricing/providers/fixture.py",
        "src/trusted_router/money.py",
        "tests/test_token_exchange_not_found.py",
        "docs/unrelated.md",
    ):
        path = repo.clone / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
    repo.git("add", ".")
    repo.git("commit", "-qm", "Previous main")
    repo.previous = repo.git("rev-parse", "HEAD")
    repo.git("commit", "-qm", "Base main", "--allow-empty")
    repo.base = repo.git("rev-parse", "HEAD")
    repo.git("push", "-q", "origin", "main")
    (tmp_path / "events.jsonl").write_text("")  # Exclude fixture setup's seed push.
    env["GITHUB_SHA"] = repo.base
    for name in ("spike-summary.txt", "refresh-summary.txt"):
        (tmp_path / name).write_text("Fixture generated price changes\n")
    return repo


def assert_snapshot_published(
    repo: PublicationRepo, result: subprocess.CompletedProcess[str], *, status_gets: int = 5,
    rounds: int = 1, reruns: tuple[str, ...] = (), main_pushes: int = 1,
) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(repo.env["GITHUB_OUTPUT"]).read_text() == "".join(
        f"ci_rerun={rerun}\n" for rerun in reruns) + "validated=true\n"
    shas = repo.dispatched_shas
    assert len(shas) == rounds, f"Expected {rounds} exact-SHA CI dispatches, got {len(shas)}"
    dispatched_sha = shas[-1]
    assert dispatched_sha != repo.base
    answers = [json.loads(event[2]) for event in repo.events if event[0] == "poll" and event[2]]
    successful = [answer for answer in answers
                  if answer["status"] == "completed" and answer["conclusion"] == "success"]
    assert successful, "Expected completed successful CI before publication"
    # Each round's run answers for the SHA that round dispatched; the last
    # successful run is the published SHA's own.
    assert all(answer["headSha"] in shas for answer in successful), (
        "Successful CI must use the dispatched SHA"
    )
    assert successful[-1]["headSha"] == dispatched_sha, "Successful CI must use the dispatched SHA"
    # A published snapshot rides the next rollout: publication dispatches its
    # exact-SHA CI runs and nothing else. The job's last step decides about a
    # deploy (tests/test_price_snapshot_deploy.py).
    assert not any(call[:3] == ["workflow", "run", "deploy.yml"] for call in repo.calls), (
        "Publication must not dispatch deploy.yml"
    )
    assert repo.dispatches == [repo.dispatch("ci.yml", "automation/price-refresh-42")] * rounds
    status_calls = [call for call in repo.calls if call[0] == "api"]
    posts = [call for call in status_calls if "POST" in call]
    gets = [call for call in status_calls if "--method" not in call]
    endpoint = f'repos/{repo.env["GITHUB_REPOSITORY"]}/statuses/{dispatched_sha}'
    assert len(posts) == 5
    assert len(gets) == status_gets
    assert all(endpoint in call for call in status_calls), "Status endpoints must use the dispatched SHA"
    assert repo.main == dispatched_sha, "Remote main must equal the dispatched SHA"
    assert [next(arg for arg in call if arg.startswith("context=")) for call in posts] == [
        "context=lint", "context=test (1)", "context=test (2)", "context=test (3)", "context=CI",
    ]
    assert all("state=success" in call for call in posts)
    assert all(
        f'target_url={repo.env["GITHUB_SERVER_URL"]}/{repo.env["GITHUB_REPOSITORY"]}/actions/runs/1234'
        in call for call in posts
    )
    assert_status_bridge_precedes_main_push(repo, main_pushes=main_pushes)


def assert_status_bridge_precedes_main_push(repo: PublicationRepo, *, main_pushes: int = 1) -> None:
    events = repo.events
    pushes = [i for i, event in enumerate(events)
              if event[0] == "git" and "HEAD:refs/heads/main" in event]
    assert len(pushes) == main_pushes, f"Expected {main_pushes} generated main push attempt(s)"
    posts = [i for i, event in enumerate(events) if event[:2] == ["gh", "api"] and "POST" in event]
    gets = [i for i, event in enumerate(events) if event[:2] == ["gh", "api"] and "--method" not in event]
    assert len(posts) == 5, "Every required status needs exactly one POST"
    assert all(index < pushes[0] for index in posts + gets), (
        "All status POSTs and verifications must precede the main push"
    )
    for status_id, (post, next_post) in enumerate(zip(posts, posts[1:] + pushes[:1], strict=True), 1):
        readbacks = [index for index in gets if post < index < next_post]
        assert 1 <= len(readbacks) <= 5, "Each status needs bounded verification before advancing"
        for index in readbacks:
            event = events[index]
            assert event[event.index("--jq") + 1] == f"map(select(.id == {status_id}))[0] // empty"


def assert_ci_completed_before_publication(
    repo: PublicationRepo, states: list[tuple[str, str | None]] | list[tuple[str, str | None, int]],
) -> None:
    polls = [(i, event) for i, event in enumerate(repo.events) if event[0] == "poll"]
    answers = [json.loads(event[2]) for _, event in polls]
    successful_completions = [i for (i, _), answer in zip(polls, answers, strict=True)
                              if answer["status"] == "completed" and answer["conclusion"] == "success"]
    for i, event in enumerate(repo.events):
        if event[:2] == ["gh", "api"] or (event[0] == "git" and "HEAD:refs/heads/main" in event):
            assert any(completed < i for completed in successful_completions), (
                "Publication occurred before the completed successful CI answer"
            )
    assert [(answer["status"], answer["conclusion"]) for answer in answers] == [state[:2] for state in states], (
        "Must keep polling until CI completes"
    )
    assert all(event[3] == repo.base for _, event in polls), "Main changed before CI completed"


def assert_snapshot_withheld(
    repo: PublicationRepo, result: subprocess.CompletedProcess[str], *, rounds: int = 1,
) -> None:
    output = Path(repo.env["GITHUB_OUTPUT"])
    assert not output.exists() or "validated=true" not in output.read_text()
    assert len(repo.dispatched_shas) == rounds
    assert repo.base not in repo.dispatched_shas
    # A concurrent merge per CI run records main's latest head in main-moved.
    moved_file = repo.root / "main-moved"
    if moved_file.exists():
        repo.moved = moved_file.read_text().strip()
    assert repo.main == (repo.moved or repo.base), result.stdout + result.stderr
    assert not any(call[0] == "api" for call in repo.calls)
    expected = [repo.dispatch("ci.yml", "automation/price-refresh-42")] * rounds
    if repo.moved:
        assert result.returncode == 0, result.stdout + result.stderr
        expected.append(repo.dispatch("refresh-prices.yml", "main"))
    else:
        assert result.returncode != 0, result.stdout + result.stderr
    assert repo.dispatches == expected


def test_snapshot_waits_for_ci_beyond_45_minutes(publication_repo: PublicationRepo) -> None:
    states = [("in_progress", None)] * 181 + [("completed", "success")]
    result = publication_repo.run(run_states=states, wall_seconds=LONG_WAIT_SECONDS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert_ci_completed_before_publication(publication_repo, states)


@pytest.mark.parametrize("queued", [1, 3, 4])
def test_only_observed_queue_polls_extend_the_exact_snapshot_wait(
    publication_repo: PublicationRepo, queued: int,
) -> None:
    # Scale the two counters down together, not the clock or the validation steps.
    publication_repo.script = publication_repo.script.replace("ci_poll_limit=480", "ci_poll_limit=8").replace(
        "ci_queue_allowance=240", "ci_queue_allowance=3")
    states = [("queued", None)] * queued + [("in_progress", None)] * 7 + [("completed", "success")]
    result = publication_repo.run(run_states=states)
    if queued <= 3:
        assert_snapshot_published(publication_repo, result)
        assert_ci_completed_before_publication(publication_repo, states)
    else:
        assert_snapshot_withheld(publication_repo, result)
        assert len(ci_polls(publication_repo)) == 11
        assert_cancelled(publication_repo, result)


def test_queue_allowance_never_moves_the_refresh_deadline(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(run_states=[("queued", None)], started_minutes_ago=209)
    assert_snapshot_withheld(publication_repo, result)
    assert "CI did not pass within the refresh's time limit (minute 210)" in result.stdout
    assert len(ci_polls(publication_repo)) == 4
    assert_cancelled(publication_repo, result)


def test_a_queued_rerun_cannot_refill_the_poll_budget(publication_repo: PublicationRepo) -> None:
    # One failed poll and the 40 polls required to start a rerun.
    publication_repo.script = publication_repo.script.replace("ci_poll_limit=480", "ci_poll_limit=41")
    result = publication_repo.run(run_states=[("completed", "failure", 1), ("queued", None, 2)])
    assert_snapshot_withheld(publication_repo, result)
    assert len(reruns(publication_repo)) == 1
    assert len(ci_polls(publication_repo)) == 41
    assert_cancelled(publication_repo, result)


def test_publication_promotes_only_the_successful_generated_sha(publication_repo: PublicationRepo) -> None:
    assert_snapshot_published(publication_repo, publication_repo.run())


@pytest.mark.parametrize("failed_reads,cut_off", [
    ("1 2", None),  # Run 50373751570 failed before the first CI dispatch.
    ("2", None),  # Re-read after CI, not the previously fetched main.
    ("3", "landed"),  # A timed-out push landed. Do not push it again.
])
def test_publication_retries_only_the_failed_read(
    publication_repo: PublicationRepo, failed_reads: str, cut_off: str | None,
) -> None:
    publication_repo.env["FAIL_FETCHES"] = failed_reads
    result = publication_repo.run(main_push_cut_off=cut_off)
    assert_snapshot_published(publication_repo, result)
    assert result.stderr.count("Snapshot fetch retry") == len(failed_reads.split())


@pytest.mark.parametrize("failed_reads,error,attempts,dispatches", [
    ("1 2 3", "Could not resolve host: github.com", 3, 0),
    ("1", "Authentication failed", 1, 0),
    ("2 3 4", "The requested URL returned error: 503", 4, 1),
])
def test_publication_never_uses_stale_main_on_fetch_failure(
    publication_repo: PublicationRepo, failed_reads: str, error: str, attempts: int, dispatches: int,
) -> None:
    publication_repo.env.update(FAIL_FETCHES=failed_reads, FETCH_ERROR=error)
    result = publication_repo.run()
    assert result.returncode == 128
    assert int((publication_repo.root / "main-fetch-count").read_text()) == attempts
    assert len(publication_repo.dispatched_shas) == dispatches
    assert publication_repo.main == publication_repo.base
    assert not any(event[:2] == ["gh", "api"] for event in publication_repo.events)
    assert not any("HEAD:refs/heads/main" in event for event in publication_repo.events)


def test_publication_step_has_no_deploy_dispatch(publication_script: str) -> None:
    commands = [line for line in publication_script.splitlines() if not line.lstrip().startswith("#")]
    assert not any("deploy.yml" in line for line in commands), "Only a comment may name deploy.yml here"
    assert "gh workflow run deploy.yml" not in publication_script
    # Other workflows are still dispatched from here, so the check above is not vacuous.
    assert any("gh workflow run ci.yml" in line for line in commands)


def test_deploy_dispatch_from_publication_is_detected(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(mutation="deploy_dispatch")
    assert result.returncode == 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.dispatched_sha != publication_repo.base
    assert publication_repo.dispatches[-1] == publication_repo.dispatch("deploy.yml", "main") + [
        "-f", "track_main=true",
    ]
    with pytest.raises(AssertionError, match="Publication must not dispatch deploy.yml"):
        assert_snapshot_published(publication_repo, result)


@pytest.mark.parametrize("carried", [False, True])
def test_published_snapshot_subject_is_the_one_the_deploy_check_looks_for(
    publication_repo: PublicationRepo, carried: bool,
) -> None:
    # scripts/deploy/price_snapshot_deploy.py finds waiting snapshots on main
    # by this subject, also after the snapshot was carried onto a newer main.
    result = publication_repo.run(premove="docs/unrelated.md" if carried else None)
    assert_snapshot_published(publication_repo, result)
    origin = publication_repo.root / "origin.git"
    subject = publication_repo.git("log", "-1", "--format=%s", "refs/heads/main", cwd=origin)
    assert re.fullmatch(re.escape(SNAPSHOT_SUBJECT_PREFIX) + r": \d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z", subject), subject
    if carried:
        assert_carried_onto(publication_repo, publication_repo.moved)


@pytest.mark.parametrize("mutation, message", [
    ("unverified_commit", "Status endpoints must use the dispatched SHA"),
    ("unverified_commit_before_dispatch", "Remote main must equal the dispatched SHA"),
])
def test_unverified_commit_mutation_is_detected(
    publication_repo: PublicationRepo, mutation: str, message: str,
) -> None:
    result = publication_repo.run(mutation=mutation)
    assert result.returncode == 0, result.stdout + result.stderr
    with pytest.raises(AssertionError, match=message):
        assert_snapshot_published(publication_repo, result)


def test_missing_remote_dispatch_ref_mutation_is_detected(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(mutation="skip_branch_push")
    assert result.returncode != 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.base
    assert not any(call[0] == "api" for call in publication_repo.calls)
    assert publication_repo.dispatches == [publication_repo.dispatch("ci.yml", "automation/price-refresh-42")]
    assert "Could not resolve dispatched ref" in result.stderr
    # A failed dispatch may still have started a run, so it is looked for;
    # none is ever listed here, and the step stops 10 minutes later.
    assert "CI did not pass within 10 minutes of a failed dispatch, its run never listed" in result.stdout
    assert all(event[2] == "" for event in publication_repo.events if event[0] == "poll")


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "startup_failure"])
def test_publication_rejects_unsuccessful_ci(publication_repo: PublicationRepo, conclusion: str) -> None:
    # A run that failed or was cut off gets one rerun of its failed jobs; a
    # rerun that ends the same way, or any other unsuccessful conclusion,
    # withholds the snapshot.
    rerun = conclusion != "startup_failure"
    states: list[tuple[str, str | None, int]] = [("completed", conclusion, 1)]
    if rerun:
        states.append(("completed", conclusion, 2))
    result = publication_repo.run(run_states=states)
    assert_snapshot_withheld(publication_repo, result)
    assert f"CI concluded '{conclusion}'" in result.stdout
    assert len(reruns(publication_repo)) == rerun
    # What failed in it is tried offline first (the default answer here: a flake).
    assert len(reproductions(publication_repo)) == rerun
    # The run names itself for the quarantine step, which reads its failure
    # records.
    output = Path(publication_repo.env["GITHUB_OUTPUT"])
    lines = output.read_text().splitlines() if output.exists() else []
    expected = ["snapshot_ci_failed=1234"] if rerun else []
    assert [line for line in lines if line.startswith("snapshot_ci_failed=")] == expected


def assert_cancelled_cleanly(result: subprocess.CompletedProcess[str]) -> None:
    """Every cancel went through: the fake gh refuses a run its polls never
    named, which the step would only warn about."""
    assert "could not cancel" not in result.stdout, result.stdout
    assert "Unexpected run cancel" not in result.stderr, result.stderr


def assert_cancelled(repo: PublicationRepo, result: subprocess.CompletedProcess[str]) -> None:
    """The step ended by cancelling the run it found, by its id, cleanly."""
    assert repo.calls[-1] == ["run", "cancel", "1234", "--repo", repo.env["GITHUB_REPOSITORY"]]
    assert_cancelled_cleanly(result)


def reruns(repo: PublicationRepo) -> list[list[str]]:
    return [call for call in repo.calls if call[:2] == ["run", "rerun"]]


def cancel_rejections(repo: PublicationRepo) -> list[list[str]]:
    """The cancels GitHub refused: the run's latest attempt had completed."""
    return [event[1:] for event in repo.events if event[0] == "cancel-rejected"]


def flaky_then_green() -> list[tuple[str, str | None, int]]:
    # The second answer is the failed attempt, still reported just after the
    # rerun request; the rerun's attempt 2 then runs and passes.
    return [("completed", "failure", 1), ("completed", "failure", 1),
            ("in_progress", None, 2), ("completed", "success", 2)]


def test_a_single_flaky_ci_failure_is_rerun_once_then_published(publication_repo: PublicationRepo) -> None:
    states = flaky_then_green()
    result = publication_repo.run(run_states=states)
    assert_snapshot_published(publication_repo, result, reruns=("1234:2",))
    assert_ci_completed_before_publication(publication_repo, states)
    repo = publication_repo.env["GITHUB_REPOSITORY"]
    # Only the failed jobs of the exact run that failed, once.
    assert reruns(publication_repo) == [["run", "rerun", "1234", "--failed", "--repo", repo]]
    events = publication_repo.events
    rerun_at = next(i for i, event in enumerate(events) if event[:3] == ["gh", "run", "rerun"])
    published_at = [i for i, event in enumerate(events)
                    if event[:2] == ["gh", "api"] or (event[0] == "git" and "HEAD:refs/heads/main" in event)]
    assert published_at and all(rerun_at < i for i in published_at)
    assert "rerunning its failed jobs once" in result.stdout


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out"])
def test_a_ci_run_cut_off_at_a_time_limit_is_rerun_once_then_published(
    publication_repo: PublicationRepo, conclusion: str,
) -> None:
    # Run 51754799742, 2026-12-25: one shard spent its whole time limit on a
    # stalled download. GitHub concludes such a run "cancelled", and the
    # refresh ended there, with nothing wrong in its snapshot.
    states = [("completed", conclusion, 1), ("completed", conclusion, 1),
              ("in_progress", None, 2), ("completed", "success", 2)]
    result = publication_repo.run(run_states=states)
    assert_snapshot_published(publication_repo, result, reruns=("1234:2",))
    assert_ci_completed_before_publication(publication_repo, states)
    assert len(reruns(publication_repo)) == 1


def failed_parent(repo: PublicationRepo) -> dict[str, object]:
    return dict(databaseId=9876, headSha=repo.base, event="push", status="completed",
                conclusion="failure", attempt=1)


# "cancelled" is also what GitHub calls a run whose one stuck job hit its time
# limit (main's run 52671973596, 2026-12-30).
@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_base_ci_retries_parent_before_snapshot(publication_repo: PublicationRepo, conclusion: str) -> None:
    states = flaky_then_green()
    result = publication_repo.run(run_states=states, failed_jobs=["base-ci", "CI"],
                                  main_ci=[failed_parent(publication_repo) | {"conclusion": conclusion}])
    assert_snapshot_published(publication_repo, result, reruns=("1234:2",))
    assert_ci_completed_before_publication(publication_repo, states)
    assert reruns(publication_repo) == [
        ["run", "rerun", run, "--failed", "--repo", publication_repo.env["GITHUB_REPOSITORY"]]
        for run in ("9876", "1234")]
    assert not reproductions(publication_repo)


@pytest.mark.parametrize("change", [
    {"attempt": 2}, {"event": "workflow_dispatch"}, {"event": "pull_request"},
    {"headSha": "f"*40}, {"conclusion": "action_required"},
    {"conclusion": "cancelled", "attempt": 2}, {"conclusion": "cancelled", "event": "workflow_dispatch"},
])
def test_base_ci_never_reruns_an_ineligible_parent(
    publication_repo: PublicationRepo, change: dict[str, object],
) -> None:
    result = publication_repo.run(run_states=flaky_then_green(), failed_jobs=["base-ci", "CI"],
                                  main_ci=[failed_parent(publication_repo) | change])
    assert_snapshot_withheld(publication_repo, result)
    assert not reruns(publication_repo)
    assert not ci_failed_output(publication_repo)
    assert not reproductions(publication_repo)


@pytest.mark.parametrize("visible", [False, True])
def test_base_ci_red_or_invisible_retry_never_publishes(
    publication_repo: PublicationRepo, visible: bool,
) -> None:
    result = publication_repo.run(run_states=[("completed", "failure", 1), ("completed", "failure", 2)],
                                  failed_jobs=["base-ci", "CI"], main_ci=[failed_parent(publication_repo)],
                                  base_retry=None if visible else {"attempt": 1})
    assert_snapshot_withheld(publication_repo, result)
    assert [call[2] for call in reruns(publication_repo)] == (["9876", "1234"] if visible else ["9876"])
    assert not ci_failed_output(publication_repo)
    assert not reproductions(publication_repo)


def test_base_ci_mixed_failure_keeps_provider_diagnosis(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(run_states=[("completed", "failure", 1), ("completed", "failure", 2)],
                                  failed_jobs=["base-ci", "test (1)", "CI"],
                                  main_ci=[failed_parent(publication_repo)])
    assert_snapshot_withheld(publication_repo, result)
    assert [call[2] for call in reruns(publication_repo)] == ["1234"]
    assert ci_failed_output(publication_repo) == ["snapshot_ci_failed=1234"]
    assert len(reproductions(publication_repo)) == 1


def test_base_ci_superseded_parent_rechecks_inputs(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(run_states=flaky_then_green(), failed_jobs=["base-ci", "CI"],
                                  main_ci=[failed_parent(publication_repo)],
                                  advance_main={"dispatches": 1, "path": PARSER})
    assert_snapshot_withheld(publication_repo, result)
    assert "main gained changes to refresh inputs" in result.stdout
    assert not reruns(publication_repo)


def test_a_parent_that_main_leaves_while_github_answers_is_not_rerun(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(run_states=flaky_then_green(), failed_jobs=["base-ci", "CI"],
                                  main_ci=[failed_parent(publication_repo) | {"conclusion": "cancelled"}],
                                  advance_main={"dispatches": 0, "path": PARSER}, listing_moves_main=True)
    assert_snapshot_withheld(publication_repo, result)
    assert "before its CI could be retried" in result.stdout
    # The next round starts with the new main, as for any other merge.
    assert "main gained changes to refresh inputs" in result.stdout
    assert not reruns(publication_repo)


def test_a_parent_is_not_rerun_when_main_cannot_be_read_again(publication_repo: PublicationRepo) -> None:
    # Main moves during the listing, and all three tries to read it then fail.
    publication_repo.env["FAIL_FETCHES"] = "3 4 5"
    result = publication_repo.run(run_states=flaky_then_green(), failed_jobs=["base-ci", "CI"],
                                  main_ci=[failed_parent(publication_repo)],
                                  advance_main={"dispatches": 0, "path": PARSER}, listing_moves_main=True)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Cannot safely retry main CI" in result.stdout
    assert len(publication_repo.dispatched_shas) == 1
    assert publication_repo.main == (publication_repo.root / "main-moved").read_text().strip()
    assert not reruns(publication_repo)


def test_the_failed_attempt_is_never_read_as_the_rerun(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(run_states=flaky_then_green(), mutation="stale_attempt")
    # Without the attempt check the stale failure ends the gate before the
    # rerun reports: the snapshot a green rerun would publish is discarded.
    assert_snapshot_withheld(publication_repo, result)
    assert len(reruns(publication_repo)) == 1


@pytest.mark.parametrize("mutation", [None, "unbounded_rerun"])
def test_only_one_rerun_per_snapshot_ci_run(publication_repo: PublicationRepo, mutation: str | None) -> None:
    states = [("completed", "failure", 1), ("completed", "failure", 2), ("completed", "failure", 3)]
    result = publication_repo.run(run_states=states, mutation=mutation, wall_seconds=LONG_WAIT_SECONDS)
    assert_snapshot_withheld(publication_repo, result)
    # The bound, not the scenario, is what stops a second rerun.
    if mutation is None:
        assert len(reruns(publication_repo)) == 1
    else:
        assert len(reruns(publication_repo)) == 3  # one per failed attempt


def ci_polls(repo: PublicationRepo) -> list[list[str]]:
    # An exact-attempt job inspection does not poll the run's current state.
    return [call for call in repo.calls if call[:2] in (["run", "list"], ["run", "view"])
            and "--attempt" not in call]


@pytest.mark.parametrize("mutation", [None, "rerun_never_looked_for"])
def test_a_failed_rerun_request_whose_rerun_started_is_waited_for(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # The request failed or timed out after GitHub had started the rerun:
    # attempt 2 shows up and passes. It is the rerun all the same. Cancelling
    # at once could come before the rerun started, and miss it.
    states = flaky_then_green()
    result = publication_repo.run(run_states=states, rerun_fault="error", mutation=mutation)
    assert len(reruns(publication_repo)) == 1
    if mutation is None:
        assert_snapshot_published(publication_repo, result, reruns=("1234:2",))
        assert_ci_completed_before_publication(publication_repo, states)
        assert "looking for its rerun in case it started" in result.stdout
        assert not any(call[:2] == ["run", "cancel"] for call in publication_repo.calls)
    else:
        assert_snapshot_withheld(publication_repo, result)


@pytest.mark.parametrize("rerun_fault, mutation, wall", [
    ("error", None, None), ("error", "rerun_looked_for_forever", None),
    (None, None, None), (None, "rerun_window_only_on_failure", None),
    *((None, None, wall) for wall in WALL_STEPS),
])
def test_a_rerun_that_never_appears_is_looked_for_10_minutes(
    publication_repo: PublicationRepo, rerun_fault: str | None, mutation: str | None, wall: int | None,
) -> None:
    # The request failed or timed out, or even succeeded, and no rerun shows
    # up: it is looked for 10 minutes after the request returned, then the
    # step fails, cancelling the run once more in case the rerun starts late.
    # GitHub refuses that cancel while the failed attempt is the latest. The
    # wall clock stepping two polls after the request changes nothing.
    result = publication_repo.run(run_states=[("completed", "failure", 1)], rerun_fault=rerun_fault,
                                  mutation=mutation, wall_seconds=LONG_WAIT_SECONDS, wall_step=stepped(3, wall))
    assert_snapshot_withheld(publication_repo, result)
    assert len(reruns(publication_repo)) == 1
    assert publication_repo.calls[-1] == ["run", "cancel", "1234", "--repo", publication_repo.env["GITHUB_REPOSITORY"]]
    assert cancel_rejections(publication_repo) == [["1234"]]
    assert ci_failed_output(publication_repo) == []
    if mutation is None:
        assert "no rerun appeared within 10 minutes of the request" in result.stdout
        # The failure, then 39 polls 15 seconds apart: the next comes 10
        # minutes on, and the search ends before it reads.
        assert len(ci_polls(publication_repo)) == 40
    else:
        # Nothing looked for, or a search that never ends: the whole 480-poll budget.
        assert len(ci_polls(publication_repo)) == 480


@pytest.mark.parametrize("mutation", [None, "rerun_search_needs_a_read"])
def test_the_search_for_a_rerun_ends_on_time_while_every_poll_fails(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # The rerun request failed, and from then on every poll fails too. The
    # search still ends 10 minutes after the request returned: ending it
    # needs no answer from GitHub. Checked only on a poll that read the run,
    # it went on for the round's whole 120 minutes.
    result = publication_repo.run(run_states=[("completed", "failure", 1)], rerun_fault="error",
                                  poll_faults=["2+"], mutation=mutation, wall_seconds=LONG_WAIT_SECONDS)
    assert_snapshot_withheld(publication_repo, result)
    assert len(reruns(publication_repo)) == 1
    assert publication_repo.calls[-1] == ["run", "cancel", "1234", "--repo", publication_repo.env["GITHUB_REPOSITORY"]]
    assert ci_failed_output(publication_repo) == []
    if mutation is None:
        assert "no rerun appeared within 10 minutes of the request" in result.stdout
        # The failure, then 39 polls that fail.
        assert len(ci_polls(publication_repo)) == 40
    else:
        assert "CI did not pass within 120 minutes" in result.stdout
        assert len(ci_polls(publication_repo)) == 480


def delayed_rerun() -> list[tuple[str, str | None, int]]:
    # The failure, then 36 more polls of it after the rerun request: the
    # rerun's attempt lists only on the 37th, over 9 minutes on. Until then
    # GitHub refuses to cancel the completed attempt every poll reports. Then
    # the rerun runs and passes.
    return [("completed", "failure", 1)] * 37 + [("in_progress", None, 2), ("completed", "success", 2)]


DELAYED_RERUN = delayed_rerun()


# The failure read at poll 371, after 370 polls of the run in progress; its
# reproduction (a flake) then takes 20 minutes, the most its timeout allows
# (80 polls' worth of the budget), and leaves the round 29 polls.
LATE_IN_THE_BUDGET = {"run_states": [("in_progress", None, 1)] * 370 + DELAYED_RERUN,
                      "reproduce_seconds": 20 * 60, "wall_seconds": LONG_WAIT_SECONDS}


@pytest.mark.parametrize("rerun_fault, mutation, wall", [
    *((fault, mutation, None) for fault in (None, "error") for mutation in (None, "rerun_window_unreserved")),
    *((None, None, wall) for wall in WALL_STEPS),
])
@pytest.mark.parametrize("limit", ["deadline", "poll budget"])
def test_no_rerun_is_requested_unless_its_search_fits_before_the_rounds_limits(
    publication_repo: PublicationRepo, rerun_fault: str | None, limit: str, mutation: str | None,
    wall: int | None,
) -> None:
    # The failure is read at minute 205, or after a reproduction that left
    # the round 29 polls. A rerun requested now would still be looked for
    # when the limit comes; cut off, the wait would cancel the failed
    # attempt, which GitHub refuses, and the rerun would be left going. So
    # none is requested, and the failure goes to the quarantine step as it
    # is. The wall clock stepping during the reproduction changes nothing.
    late = {"deadline": {"started_minutes_ago": 205, "run_states": DELAYED_RERUN},
            "poll budget": LATE_IN_THE_BUDGET}[limit]
    result = publication_repo.run(rerun_fault=rerun_fault, mutation=mutation, wall_step=stepped("reproduce", wall),
                                  **late)  # type: ignore[arg-type]
    if mutation is None:
        assert_snapshot_withheld(publication_repo, result)
        assert reruns(publication_repo) == []
        assert ci_failed_output(publication_repo) == ["snapshot_ci_failed=1234"]
        assert "too little time left to rerun it and look for the rerun" in result.stdout
        assert cancel_rejections(publication_repo) == []
        return
    assert len(reruns(publication_repo)) == 1
    if limit == "poll budget":
        # The budget ended the wait while the rerun was still looked for, and
        # the cancel of the completed attempt was refused.
        assert_snapshot_withheld(publication_repo, result)
        assert cancel_rejections(publication_repo) == [["1234"]]
        assert len(ci_polls(publication_repo)) == 400
    else:
        # The deadline check at poll 21 (minute 210) waited for the search,
        # and the wait ran on past it: the rerun listed at minute 214 and
        # passed at poll 39.
        assert cancel_rejections(publication_repo) == []
        assert len(ci_polls(publication_repo)) == 39


@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("rerun_search_cut_by_deadline", None), *((None, wall) for wall in WALL_STEPS)])
def test_a_rerun_search_that_ends_past_minute_210_is_not_cut_off(
    publication_repo: PublicationRepo, mutation: str | None, wall: int | None,
) -> None:
    # The failure is read at minute 197 and its reproduction ends at minute
    # 197:50, so the rerun's request and search fit to the second
    # (rerun_time_left). The request then returns 15 seconds past its
    # bound, so the search ends 15 seconds past minute 210, and on this
    # fixture's exact 15-second clock a deadline check lands inside it (real
    # polls drift, so a second's overrun or a clock step can do the same).
    # The rerun lists just then. The deadline waits for the search: the rerun
    # is found, then cancelled cleanly at the next check. Cut off at the
    # deadline, the step cancelled the failed attempt, which GitHub refused,
    # and the rerun was left going. The wall clock stepping during the
    # request changes nothing.
    states = [("in_progress", None, 1)] + [("completed", "failure", 1)] * 39 + [("in_progress", None, 2)]
    result = publication_repo.run(run_states=states, started_minutes_ago=197, reproduce_seconds=35,
                                  rerun_seconds=145, mutation=mutation, wall_step=stepped("rerun", wall))
    assert_snapshot_withheld(publication_repo, result)
    assert len(reruns(publication_repo)) == 1
    assert "CI did not pass within the refresh's time limit (minute 210)" in result.stdout
    if mutation is None:
        assert_cancelled(publication_repo, result)
        assert cancel_rejections(publication_repo) == []
        # The rerun listed at poll 41, the deadline check the search waited past.
        assert len(ci_polls(publication_repo)) == 44
    else:
        assert cancel_rejections(publication_repo) == [["1234"]]
        assert len(ci_polls(publication_repo)) == 40


@pytest.mark.parametrize("lists, wall", [(True, None), (False, None), *((False, wall) for wall in WALL_STEPS)])
def test_a_rerun_requested_with_its_40_polls_left_is_looked_for_within_the_budget(
    publication_repo: PublicationRepo, lists: bool, wall: int | None,
) -> None:
    # The failure is read at poll 440, so its rerun is requested with exactly
    # the 40 polls of budget its search needs (rerun_time_left). Every poll
    # sleeps 15 seconds, which the uptime clock counts in full, so the search
    # ends by the budget's last poll whatever the wall clock does: a rerun
    # that lists by then is found and cancelled cleanly when the budget
    # ends, and one that never lists ends its own search at poll 480, never
    # cut off by the budget, which would cancel the failed attempt GitHub
    # refuses to cancel and leave a late rerun going.
    states = [("in_progress", None, 1)] * 439 + [("completed", "failure", 1)] * (39 if lists else 41)
    if lists:
        states.append(("in_progress", None, 2))
    result = publication_repo.run(run_states=states, wall_step=stepped(441, wall), wall_seconds=LONG_WAIT_SECONDS)
    assert_snapshot_withheld(publication_repo, result)
    assert len(reruns(publication_repo)) == 1
    assert len(ci_polls(publication_repo)) == (480 if lists else 479)
    if lists:
        assert "CI did not pass within 120 minutes" in result.stdout
        assert_cancelled(publication_repo, result)
        assert cancel_rejections(publication_repo) == []
    else:
        assert "no rerun appeared within 10 minutes of the request" in result.stdout
        assert "CI did not pass within 120 minutes" not in result.stdout
        assert cancel_rejections(publication_repo) == [["1234"]]


def test_a_rerun_requested_in_time_is_cancelled_cleanly_at_minute_210(publication_repo: PublicationRepo) -> None:
    # Requested at minute 197, the rerun's request and search end by minute
    # 210. Its attempt lists 9 minutes on, inside the search, and is still
    # running at the deadline, which cancels it: a running attempt GitHub
    # cancels.
    result = publication_repo.run(run_states=delayed_rerun()[:-1], started_minutes_ago=197)
    assert_snapshot_withheld(publication_repo, result)
    assert len(reruns(publication_repo)) == 1
    assert "CI did not pass within the refresh's time limit (minute 210)" in result.stdout
    assert_cancelled(publication_repo, result)
    assert cancel_rejections(publication_repo) == []


def reproductions(repo: PublicationRepo) -> list[list[str]]:
    return [event[1:] for event in repo.events if event[0] == "uv"]


def test_a_failure_that_reproduces_offline_is_not_rerun(publication_repo: PublicationRepo) -> None:
    # 2026-12-05: a description length the data broke failed the rerun the
    # same way 15 minutes later. A failure that fails again offline on the
    # exact snapshot goes straight to the quarantine step.
    result = publication_repo.run(run_states=[("completed", "failure", 1)], reproduce="fails")
    assert_snapshot_withheld(publication_repo, result)
    assert reruns(publication_repo) == []
    assert Path(publication_repo.env["GITHUB_OUTPUT"]).read_text() == "snapshot_ci_failed=1234\n"
    repo = publication_repo.env["GITHUB_REPOSITORY"]
    assert reproductions(publication_repo) == [[
        "run", "python", "-m", "scripts.pricing.quarantine", "reproduce", "--repo", repo, "--ci-run", "1234",
        "--sha", publication_repo.dispatched_sha,
    ]]
    assert "fail again offline" in result.stdout
    assert "rerunning its failed jobs once" not in result.stdout


@pytest.mark.parametrize("reproduce", ["passes", "error"])
def test_a_failure_that_does_not_reproduce_is_rerun_as_before(
    publication_repo: PublicationRepo, reproduce: str,
) -> None:
    # A flake passes offline; a reproduction that cannot run decides nothing.
    states = flaky_then_green()
    result = publication_repo.run(run_states=states, reproduce=reproduce)
    assert_snapshot_published(publication_repo, result, reruns=("1234:2",))
    assert_ci_completed_before_publication(publication_repo, states)
    events = publication_repo.events
    reproduced_at = [i for i, event in enumerate(events) if event[0] == "uv"]
    rerun_at = [i for i, event in enumerate(events) if event[:3] == ["gh", "run", "rerun"]]
    assert len(reproduced_at) == len(rerun_at) == 1 and reproduced_at[0] < rerun_at[0]


def test_only_the_first_failure_is_reproduced(publication_repo: PublicationRepo) -> None:
    states: list[tuple[str, str | None, int]] = [("completed", "failure", 1), ("completed", "failure", 2)]
    result = publication_repo.run(run_states=states)
    assert_snapshot_withheld(publication_repo, result)
    assert len(reproductions(publication_repo)) == len(reruns(publication_repo)) == 1
    assert "snapshot_ci_failed=1234" in Path(publication_repo.env["GITHUB_OUTPUT"]).read_text()


@pytest.mark.parametrize("mutation", [None, "reproduce_unreset_tree"])
def test_a_carried_snapshot_is_reproduced_on_its_own_tree(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # Carrying moves HEAD onto the newer main without touching the working
    # tree, whose files main changed are then stale. The fake uv answers only
    # on exactly the tested SHA's tree.
    states: list[tuple[str, str | None, int]] = [("completed", "failure", 1), ("completed", "failure", 2)]
    result = publication_repo.run(premove="docs/unrelated.md", run_states=states, reproduce="fails",
                                  mutation=mutation)
    assert result.returncode != 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.moved
    assert publication_repo.git("rev-parse", f"{publication_repo.dispatched_sha}^") == publication_repo.moved
    assert not any(call[0] == "api" for call in publication_repo.calls)
    assert "snapshot_ci_failed=1234" in Path(publication_repo.env["GITHUB_OUTPUT"]).read_text()
    if mutation is None:
        assert reruns(publication_repo) == []
    else:
        assert "reproduce ran on a tree other than" in result.stderr
        assert len(reruns(publication_repo)) == 1


@pytest.mark.parametrize("mutation", [None, "reproduce_tree_left"])
def test_a_reproduction_stopped_by_its_timeout_leaves_the_snapshot_tree(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # timeout(1) stopped the reproduction inside its control run (SIGTERM,
    # then SIGKILL), with the published files in the tree and the index. The
    # step puts the snapshot back after any exit and reruns the failed jobs.
    result = publication_repo.run(run_states=flaky_then_green(), reproduce="timeout",
                                  reproduce_leaves_published=True, mutation=mutation)
    if mutation is None:
        assert_snapshot_published(publication_repo, result, reruns=("1234:2",))
        assert publication_repo.git("status", "--porcelain", "--untracked-files=no") == ""
        assert publication_repo.git("rev-parse", "HEAD") == publication_repo.dispatched_sha
    else:
        # Not put back, the published files fail the check: the job stops.
        assert_stopped_on_an_unrestored_tree(publication_repo, result)


def assert_stopped_on_an_unrestored_tree(repo: PublicationRepo, result: subprocess.CompletedProcess[str]) -> None:
    """The job stopped at the reproduction, publishing nothing: no rerun, no
    quarantine handoff, no status, no push to main."""
    assert result.returncode == 1, result.stdout + result.stderr
    assert ("::error title=Snapshot tree not restored::the working tree is not exactly "
            f"{repo.dispatched_sha} after the reproduction of ci run 1234; stopping without publishing") in result.stdout
    output = Path(repo.env["GITHUB_OUTPUT"])
    assert not output.exists() or output.read_text() == ""
    assert reruns(repo) == [] and repo.main == repo.base
    assert not any(call[0] == "api" for call in repo.calls)
    assert not any(event[0] == "git" and "HEAD:refs/heads/main" in event for event in repo.events)


@pytest.mark.parametrize("fault, mutation", [
    ("noop", None), ("fails", None),
    ("noop", "reproduce_tree_unchecked"),  # trusting the reset
    ("fails", "reproduce_restore_not_fatal"),  # answering "not reproduced", as before
])
def test_a_reproduction_whose_tree_cannot_be_put_back_stops_the_job(
    publication_repo: PublicationRepo, fault: str, mutation: str | None,
) -> None:
    # The snapshot's tree could not be put back after the reproduction (the
    # reset failed, or exited 0 having done nothing): the published files are
    # still in the tree and the index. Nothing may rerun, carry or publish
    # from there, so the job stops. Here the reproduction found a flake, so
    # anything but a stop reruns the failed jobs and publishes.
    result = publication_repo.run(run_states=flaky_then_green(), reproduce="passes",
                                  reproduce_leaves_published=True, reset_fault=fault, mutation=mutation)
    if mutation is None:
        assert_stopped_on_an_unrestored_tree(publication_repo, result)
    else:
        assert_snapshot_published(publication_repo, result, reruns=("1234:2",))


@pytest.mark.parametrize("mutation", [None, "reproduce_head_unchecked"])
def test_a_reproduction_that_leaves_head_elsewhere_stops_the_job(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # The reproduction left HEAD on another commit with a clean tree, and the
    # reset back exited 0 having done nothing: only HEAD shows it. The job
    # stops; trusting the reset would rerun from the wrong commit.
    result = publication_repo.run(run_states=flaky_then_green(), reproduce="passes",
                                  reproduce_moves_head=True, reset_fault="noop", mutation=mutation)
    if mutation is None:
        assert_stopped_on_an_unrestored_tree(publication_repo, result)
    else:
        assert "Snapshot tree not restored" not in result.stdout
        assert len(reruns(publication_repo)) == 1


RENAMED = ("src/trusted_router/data/provider_models/fixture.json",
           "src/trusted_router/data/provider_models/fixture_v2.json")


@pytest.mark.parametrize("mutation, clean_noop", [(None, False), ("reproduce_leftovers_kept", False), (None, True)])
def test_a_reproduction_cut_off_inside_read_tree_leaves_no_published_file(
    publication_repo: PublicationRepo, mutation: str | None, clean_noop: bool,
) -> None:
    # The snapshot renames a published file. A control run cut off inside
    # `git read-tree -u` wrote it back before the index tracked it: the reset
    # and a status of tracked files both miss it, and the quarantine step's
    # probes would run with it. It is removed; the failure was a flake, so
    # the failed jobs are rerun and the snapshot published. A clean that
    # removed nothing leaves it there, which stops the job.
    result = publication_repo.run(run_states=flaky_then_green(), reproduce="timeout",
                                  reproduce_leaves_untracked=True, snapshot_renames=RENAMED, mutation=mutation,
                                  clean_noop=clean_noop)
    if clean_noop:
        assert_stopped_on_an_unrestored_tree(publication_repo, result)
        return
    assert_snapshot_published(publication_repo, result, reruns=("1234:2",))
    assert (publication_repo.clone / RENAMED[0]).exists() is (mutation is not None)
    assert (publication_repo.clone / RENAMED[1]).exists()


@pytest.mark.parametrize("mutation", [None, "reproduce_leftover_status_unchecked"])
def test_a_status_of_the_published_only_files_that_fails_is_not_a_clean_tree(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # The control run's leftover is still there (the clean did nothing), and
    # the status that would show it fails, printing nothing.
    result = publication_repo.run(run_states=flaky_then_green(), reproduce="timeout",
                                  reproduce_leaves_untracked=True, snapshot_renames=RENAMED, clean_noop=True,
                                  git_status_fails="published", mutation=mutation)
    if mutation is None:
        assert_stopped_on_an_unrestored_tree(publication_repo, result)
    else:
        assert_snapshot_published(publication_repo, result, reruns=("1234:2",))
        assert (publication_repo.clone / RENAMED[0]).exists()


@pytest.mark.parametrize("mutation", [None, "reproduce_status_unchecked"])
def test_a_status_that_fails_is_not_a_clean_tree(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # The published files are still in the tree (the reset did nothing), and
    # the status that would show them fails, printing nothing. Inside `if`,
    # errexit is off: read unchecked, the empty output looks clean.
    result = publication_repo.run(run_states=flaky_then_green(), reproduce="passes",
                                  reproduce_leaves_published=True, reset_fault="noop", git_status_fails="tracked",
                                  mutation=mutation)
    if mutation is None:
        assert_stopped_on_an_unrestored_tree(publication_repo, result)
    else:
        assert_snapshot_published(publication_repo, result, reruns=("1234:2",))


def ci_failed_output(repo: PublicationRepo) -> list[str]:
    output = Path(repo.env["GITHUB_OUTPUT"])
    lines = output.read_text().splitlines() if output.exists() else []
    return [line for line in lines if line.startswith("snapshot_ci_failed=")]


@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("reproduce_without_time", None), *((None, wall) for wall in WALL_STEPS)])
def test_a_failure_read_after_minute_210_is_neither_reproduced_nor_rerun(
    publication_repo: PublicationRepo, mutation: str | None, wall: int | None,
) -> None:
    # Dispatched at minute 209 (the call returns 50 seconds later), the run's
    # failure is read 5 seconds past minute 210, between two deadline checks.
    # Nothing could wait for a reproduction or a rerun now: the failure goes
    # to the quarantine step as it is.
    result = publication_repo.run(run_states=[("in_progress", None), ("completed", "failure", 1)],
                                  started_minutes_ago=209, dispatch_seconds=50, mutation=mutation,
                                  wall_step=stepped("dispatch", wall))
    assert_snapshot_withheld(publication_repo, result)
    assert ci_failed_output(publication_repo) == ["snapshot_ci_failed=1234"]
    assert reruns(publication_repo) == []
    if mutation is None:
        assert reproductions(publication_repo) == []
        assert "failed with no time left to reproduce or rerun it" in result.stdout
    else:
        assert len(reproductions(publication_repo)) == 1


@pytest.mark.parametrize("limit", ["deadline", "poll budget"])
@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("rerun_without_time", None), *((None, wall) for wall in WALL_STEPS)])
def test_no_rerun_starts_once_the_reproduction_has_used_up_the_time(
    publication_repo: PublicationRepo, mutation: str | None, limit: str, wall: int | None,
) -> None:
    # The failure is read in time, but its reproduction (a flake) ends past
    # minute 210, or (read at poll 400, taking the 20 minutes its timeout
    # allows) after the round's 480 polls' worth of time: a rerun now could
    # not be waited for, so the failure goes to the quarantine step. The
    # wall clock stepping during the reproduction changes nothing.
    late = {"deadline": {"started_minutes_ago": 209, "reproduce_seconds": 120, "run_states": flaky_then_green()},
            "poll budget": {"reproduce_seconds": 20 * 60, "wall_seconds": LONG_WAIT_SECONDS,
                            "run_states": [("in_progress", None, 1)] * 399 + flaky_then_green()}}[limit]
    result = publication_repo.run(reproduce="passes", mutation=mutation, wall_step=stepped("reproduce", wall),
                                  **late)  # type: ignore[arg-type]
    assert len(reproductions(publication_repo)) == 1
    if mutation is None:
        assert_snapshot_withheld(publication_repo, result)
        assert reruns(publication_repo) == []
        assert ci_failed_output(publication_repo) == ["snapshot_ci_failed=1234"]
        assert "too little time left to rerun it and look for the rerun" in result.stdout
    else:
        assert len(reruns(publication_repo)) == 1


@pytest.mark.parametrize("mutation", [None, "unchecked_dispatch"])
def test_a_dispatch_that_fails_after_starting_its_run_is_still_waited_for(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # The dispatch call timed out (or failed) after GitHub had started the
    # run. It is the exact SHA's run all the same: found, waited for and,
    # once green, the snapshot published. A failed dispatch that stopped the
    # step left that run going on a deleted branch.
    result = publication_repo.run(dispatch_faults=["after"], mutation=mutation)
    if mutation is None:
        assert_snapshot_published(publication_repo, result)
        assert "the ci.yml dispatch for" in result.stdout and "failed or timed out" in result.stdout
    else:
        assert result.returncode != 0 and publication_repo.main == publication_repo.base
        assert not any(call[:2] in (["run", "list"], ["run", "cancel"]) for call in publication_repo.calls)


@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("failed_dispatch_search_unbounded", None), *((None, wall) for wall in WALL_STEPS)])
def test_a_failed_dispatch_with_no_run_is_looked_for_10_minutes(
    publication_repo: PublicationRepo, mutation: str | None, wall: int | None,
) -> None:
    # The dispatch failed before any run started: nothing is ever listed. Its
    # run is looked for 10 minutes after the call returned, not the round's
    # 120, and the step stops with nothing to cancel, whatever the wall clock
    # does meanwhile.
    result = publication_repo.run(dispatch_faults=["before"], polls=[[]], mutation=mutation,
                                  wall_seconds=LONG_WAIT_SECONDS, wall_step=stepped(2, wall))
    assert result.returncode != 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.base and publication_repo.dispatched_shas == []
    listings = [call for call in publication_repo.calls if call[:2] == ["run", "list"]]
    if mutation is None:
        assert "CI did not pass within 10 minutes of a failed dispatch, its run never listed" in result.stdout
        assert len(listings) == 40  # four a minute, the 41st poll's check stops it
    else:
        assert len(listings) == 480
    assert not any(call[:2] == ["run", "cancel"] for call in publication_repo.calls)


def test_an_accepted_dispatch_that_fails_still_hands_the_sha_to_the_next_step(
    publication_repo: PublicationRepo,
) -> None:
    # The accepted SHA's own dispatch failed or timed out (here after its run
    # started). The push stands; the next step looks for the run either way
    # and fails the refresh loudly if none passes.
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, dispatch_faults=[None, "after"])
    assert result.returncode == 0, result.stdout + result.stderr
    output = Path(publication_repo.env["GITHUB_OUTPUT"]).read_text()
    assert f"accepted_sha={publication_repo.main}" in output and "validated=true" in output
    assert "could not dispatch ci.yml for the accepted snapshot" in result.stdout


@pytest.mark.parametrize("cut_off, mutation", [("landed", None), ("landed", "no_landed_check"), ("lost", None)])
def test_a_main_push_cut_off_by_its_timeout(
    publication_repo: PublicationRepo, cut_off: str, mutation: str | None,
) -> None:
    # A push cut off after it reached main published the snapshot: the fetch
    # after it shows main at the snapshot, which is no race. One cut off
    # before stops the step, main unchanged.
    result = publication_repo.run(main_push_cut_off=cut_off, mutation=mutation)
    if cut_off == "landed" and mutation is None:
        assert_snapshot_published(publication_repo, result)
    elif cut_off == "landed":
        assert publication_repo.main == publication_repo.dispatched_sha  # it landed all the same
        assert "main raced the checked snapshot push" in result.stdout
        output = Path(publication_repo.env["GITHUB_OUTPUT"])
        assert not output.exists() or "validated=true" not in output.read_text()
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"the push of {publication_repo.dispatched_sha} to main timed out without landing" in result.stdout
        assert publication_repo.main == publication_repo.base


@pytest.mark.parametrize("mutation", [None, "landed_only_at_the_head"])
def test_a_cut_off_main_push_that_landed_under_a_later_merge_is_published(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # The push was cut off after it landed, and another merge landed on top
    # before the fetch. The snapshot is in main's history: it was published,
    # which is no race to carry or recompute.
    result = publication_repo.run(main_push_cut_off="landed_then_merged", mutation=mutation)
    moved = (publication_repo.root / "main-moved").read_text().strip()
    snapshot = publication_repo.dispatched_sha
    origin = publication_repo.root / "origin.git"
    assert publication_repo.main == moved
    assert publication_repo.git("rev-parse", f"{moved}^", cwd=origin) == snapshot
    output = Path(publication_repo.env["GITHUB_OUTPUT"])
    if mutation is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert output.exists() and output.read_text() == "validated=true\n", result.stdout + result.stderr
        assert "main raced" not in result.stdout
        # Nothing else was pushed, dispatched or queued.
        assert_status_bridge_precedes_main_push(publication_repo)
        assert publication_repo.dispatches == [publication_repo.dispatch("ci.yml", "automation/price-refresh-42")]
    else:
        assert "main raced the checked snapshot push" in result.stdout
        assert not output.exists() or "validated=true" not in output.read_text()


def test_a_failed_or_timed_out_poll_is_asked_again(publication_repo: PublicationRepo) -> None:
    # A listing (poll 1, before the run is found) and a view (poll 3, after)
    # fail as a timed-out call does. Each is asked again at the next poll,
    # never ending the step with its run left going.
    states = [("in_progress", None), ("in_progress", None), ("in_progress", None), ("completed", "success")]
    result = publication_repo.run(run_states=states, poll_faults=[1, 3])
    assert_snapshot_published(publication_repo, result)
    assert [call[:2] for call in ci_polls(publication_repo)] == [
        ["run", "list"], ["run", "list"], ["run", "view"], ["run", "view"]]
    assert [event[1] for event in publication_repo.events if event[0] == "poll-fault"] == ["1", "3"]
    assert "could not list the ci.yml runs of automation/price-refresh-42; asking again" in result.stdout
    assert "could not read ci run 1234; asking again" in result.stdout


def test_polls_failing_through_minute_210_still_end_at_the_deadline_and_cancel(
    publication_repo: PublicationRepo,
) -> None:
    # Every poll after the run was found fails (GitHub is down): the deadline
    # check still ends the wait at minute 210, and the run is cancelled by id.
    result = publication_repo.run(run_states=[("in_progress", None)], poll_faults=["2+"], started_minutes_ago=209)
    assert_snapshot_withheld(publication_repo, result)
    assert "CI did not pass within the refresh's time limit (minute 210)" in result.stdout
    # Found at the first poll, three failed views, the fifth poll's check stops it.
    assert len(ci_polls(publication_repo)) == 4
    assert result.stdout.count("could not read ci run 1234; asking again") == 3
    assert_cancelled(publication_repo, result)


@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("no_publish_deadline", None), *((None, wall) for wall in WALL_STEPS)])
def test_no_publication_starts_from_minute_292(
    publication_repo: PublicationRepo, mutation: str | None, wall: int | None,
) -> None:
    # The run's pass is read at minute 292 (its dispatch returned that late):
    # a publication started now could run past the job's time limit, so a
    # fresh recomputation is queued instead.
    result = publication_repo.run(started_minutes_ago=209, dispatch_seconds=83 * 60, mutation=mutation,
                                  wall_step=stepped("dispatch", wall))
    if mutation is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "no time remains to publish the checked snapshot" in result.stdout
        assert not any(call[0] == "api" for call in publication_repo.calls)
        assert publication_repo.main == publication_repo.base
        assert publication_repo.dispatches == [publication_repo.dispatch("ci.yml", "automation/price-refresh-42"),
                                               publication_repo.dispatch("refresh-prices.yml", "main")]
        output = Path(publication_repo.env["GITHUB_OUTPUT"])
        assert not output.exists() or "validated=true" not in output.read_text()
    else:
        assert_snapshot_published(publication_repo, result)


@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("no_accept_deadline", None), *((None, wall) for wall in WALL_STEPS)])
def test_no_acceptance_try_starts_from_minute_292(
    publication_repo: PublicationRepo, mutation: str | None, wall: int | None,
) -> None:
    # The pass is read at minute 289. The exact publication starts in time,
    # but its main push takes until minute 297 and races a merge: no
    # acceptance try starts now, and a fresh recomputation is queued instead.
    result = publication_repo.run(started_minutes_ago=209, dispatch_seconds=80 * 60, main_push_seconds=8 * 60,
                                  protection_rejects=1, protection_moves_main=True, mutation=mutation,
                                  wall_step=stepped("dispatch", wall))
    assert "main raced the checked snapshot push" in result.stdout
    if mutation is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "no time remains to accept the checked snapshot onto main" in result.stdout
        moved = (publication_repo.root / "main-moved").read_text().strip()
        assert publication_repo.main == moved
        assert publication_repo.dispatches == [publication_repo.dispatch("ci.yml", "automation/price-refresh-42"),
                                               publication_repo.dispatch("refresh-prices.yml", "main")]
        assert not any(event[0] == "main-ci" for event in publication_repo.events)
        output = Path(publication_repo.env["GITHUB_OUTPUT"])
        assert not output.exists() or "validated=true" not in output.read_text()
    else:
        assert_snapshot_accepted(publication_repo, result, main_pushes=2, posts=10)


@pytest.mark.parametrize("started, mutation, rounds, wall", [
    (150, None, 2, None),  # minute 150 of the refresh: a second round still starts
    (157, None, 1, None),  # minute 157: no time remains for another exact-SHA CI run
    (157, "round_deadline_from_publication", 2, None),  # counted from publication, as before
    *((started, None, rounds, wall) for started, rounds in ((150, 2), (157, 1)) for wall in WALL_STEPS),
])
def test_a_round_starts_only_until_minute_156_of_the_refresh(
    publication_repo: PublicationRepo, started: int, mutation: str | None, rounds: int, wall: int | None,
) -> None:
    # The minutes before publication (quarantine re-checks among them) come
    # out of the round deadline instead of pushing it out. Round 1 is
    # superseded after four polls (a minute on the fake clock); the wall
    # clock stepping during them changes nothing.
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, run_states=SLOW_RUN,
                                  parser_change=True, started_minutes_ago=started, mutation=mutation,
                                  wall_step=stepped(2, wall))
    if rounds == 2:
        assert_snapshot_published(publication_repo, result, rounds=2)
    else:
        assert_snapshot_withheld(publication_repo, result, rounds=1)
        assert "main advanced and no time remains for another exact-SHA CI run" in result.stdout


# A run that passes at its tenth poll, 2.25 minutes on the fake clock.
PASSES_AT_POLL_10 = [("in_progress", None)] * 9 + [("completed", "success")]


@pytest.mark.parametrize("started, mutation, published, wall", [
    (207, None, True, None),  # its tenth poll comes before minute 210
    (209, None, False, None),  # minute 210 comes at its fifth poll: the wait stops
    (209, "no_ci_wait_deadline", True, None),  # waited out regardless
    *((started, None, published, wall) for started, published in ((207, True), (209, False)) for wall in WALL_STEPS),
])
def test_a_round_waits_for_ci_only_until_minute_210_of_the_refresh(
    publication_repo: PublicationRepo, started: int, mutation: str | None, published: bool, wall: int | None,
) -> None:
    result = publication_repo.run(run_states=PASSES_AT_POLL_10, started_minutes_ago=started, mutation=mutation,
                                  wall_step=stepped(2, wall))
    polls = [call for call in publication_repo.calls if call[:2] in (["run", "list"], ["run", "view"])]
    if published:
        assert_snapshot_published(publication_repo, result)
        assert len(polls) == 10
    else:
        assert_snapshot_withheld(publication_repo, result)
        assert "CI did not pass within the refresh's time limit (minute 210)" in result.stdout
        assert len(polls) == 4
        assert_cancelled(publication_repo, result)


@pytest.mark.parametrize("wall", [None, *WALL_STEPS])
def test_no_ci_run_is_dispatched_from_minute_210(publication_repo: PublicationRepo, wall: int | None) -> None:
    # A run dispatched now could not be waited for, and its result could not
    # be used: none is dispatched, and a fresh recomputation is queued.
    result = publication_repo.run(started_minutes_ago=211, wall_step=stepped("branch_push", wall))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no time remains to wait for an exact-SHA CI run" in result.stdout
    assert publication_repo.dispatched_shas == []
    assert publication_repo.dispatches == [publication_repo.dispatch("refresh-prices.yml", "main")]
    assert publication_repo.main == publication_repo.base
    output = Path(publication_repo.env["GITHUB_OUTPUT"])
    assert not output.exists() or "validated=true" not in output.read_text()


def test_dispatching_however_late_is_detected(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(started_minutes_ago=211, mutation="no_dispatch_deadline")
    assert len(publication_repo.dispatched_shas) == 1
    assert "no time remains to wait for an exact-SHA CI run" not in result.stdout


def not_listed_then(*later: dict[str, object]) -> list[list[dict[str, object]]]:
    """Two polls before the dispatched run is listed, then LATER's answers."""
    return [[], [], *([answer] for answer in later)]


IN_PROGRESS = {"databaseId": 1234, "headSha": "$DISPATCHED_SHA", "status": "in_progress", "conclusion": None}


@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("deadline_drops_discovery", None), *((None, wall) for wall in WALL_STEPS)])
def test_a_run_dispatched_just_before_minute_210_is_found_and_cancelled(
    publication_repo: PublicationRepo, mutation: str | None, wall: int | None,
) -> None:
    # Dispatched at minute 209, its first poll comes at minute 211, before it
    # is listed. The step still looks for it, then stops waiting and cancels
    # it by id instead of leaving it to run.
    result = publication_repo.run(polls=not_listed_then(IN_PROGRESS), started_minutes_ago=209,
                                  dispatch_seconds=120, mutation=mutation, wall_step=stepped(2, wall))
    assert_snapshot_withheld(publication_repo, result)
    polls = [call for call in publication_repo.calls if call[:2] in (["run", "list"], ["run", "view"])]
    if mutation is None:
        assert "CI did not pass within the refresh's time limit (minute 210)" in result.stdout
        assert len(polls) == 4  # found at the third, stopped at the fifth's deadline check
        assert_cancelled(publication_repo, result)
    else:
        assert len(polls) == 0
        assert not any(call[:2] == ["run", "cancel"] for call in publication_repo.calls)


@pytest.mark.parametrize("wall", [None, *WALL_STEPS])
def test_a_run_never_listed_is_looked_for_10_minutes_after_its_dispatch(
    publication_repo: PublicationRepo, wall: int | None,
) -> None:
    result = publication_repo.run(polls=[[]], started_minutes_ago=209, dispatch_seconds=120,
                                  wall_step=stepped(2, wall))
    assert_snapshot_withheld(publication_repo, result)
    assert "CI did not pass within the refresh's time limit (minute 210), its run never listed" in result.stdout
    listings = [call for call in publication_repo.calls if call[:2] == ["run", "list"]]
    # The dispatch returned at minute 211: minute 211 to minute 221 at four
    # polls a minute; the 41st poll's check stops it.
    assert len(listings) == 40
    assert not any(call[:2] == ["run", "cancel"] for call in publication_repo.calls)


@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("deadline_checked_before_push", None), *((None, wall) for wall in WALL_STEPS)])
def test_a_branch_push_that_ends_past_minute_210_dispatches_nothing(
    publication_repo: PublicationRepo, mutation: str | None, wall: int | None,
) -> None:
    # The deadline check passes at minute 209, but the branch push ends at
    # minute 221. The check comes again just before the dispatch, so no run
    # is dispatched that could not be waited for.
    result = publication_repo.run(started_minutes_ago=209, branch_push_seconds=12 * 60, mutation=mutation,
                                  wall_step=stepped("branch_push", wall))
    if mutation is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "no time remains to wait for an exact-SHA CI run" in result.stdout
        assert publication_repo.dispatched_shas == []
        assert publication_repo.dispatches == [publication_repo.dispatch("refresh-prices.yml", "main")]
        assert publication_repo.main == publication_repo.base
    else:
        assert len(publication_repo.dispatched_shas) == 1


@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("discovery_from_the_deadline", None), *((None, wall) for wall in WALL_STEPS)])
def test_a_dispatch_that_returns_past_minute_220_is_still_found_and_cancelled(
    publication_repo: PublicationRepo, mutation: str | None, wall: int | None,
) -> None:
    # Dispatched at minute 209, the dispatch call returns at minute 221: the
    # run is looked for 10 minutes from then, found, and cancelled by id.
    result = publication_repo.run(polls=not_listed_then(IN_PROGRESS), started_minutes_ago=209,
                                  dispatch_seconds=12 * 60, mutation=mutation, wall_step=stepped("dispatch", wall))
    assert_snapshot_withheld(publication_repo, result)
    polls = [call for call in publication_repo.calls if call[:2] in (["run", "list"], ["run", "view"])]
    if mutation is None:
        assert "CI did not pass within the refresh's time limit (minute 210)" in result.stdout
        assert len(polls) == 4  # found at the third, stopped at the fifth's deadline check
        assert_cancelled(publication_repo, result)
    else:
        # The first poll's deadline check gives up before the run is listed.
        assert len(polls) == 0
        assert not any(call[:2] == ["run", "cancel"] for call in publication_repo.calls)


# The publication step's GitHub calls. Each must be bounded by timeout(1): a
# push, a dispatch or the rerun request may take long; every other one (a
# status call, a run listing, view or cancel, a fetch) is short.
LONG_CALLS = {"git push", "gh workflow run", "gh run rerun"}
SHORT_CALLS = {"git fetch", "gh api", "gh run list", "gh run view", "gh run cancel"}
GITHUB_CALL = re.compile(r"\b(git (?:fetch|push|pull|ls-remote|clone)|gh [a-z]+(?: [a-z]+)?)\b")


def test_the_publication_time_limits_fit_the_job_timeout() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/refresh-prices.yml").read_text())
    job = workflow["jobs"]["refresh"]
    steps = {step.get("name"): step for step in job["steps"]}
    script = textwrap.dedent(steps["Commit, verify, and push if changed"]["run"])
    code = "\n".join(line for line in script.splitlines() if not line.strip().startswith("#"))
    # The clock starts at the job's first step: setup is charged, not assumed
    # (test_the_job_measures_its_time_limits_on_the_uptime_clock_alone).
    assert job["steps"][0]["name"] == "Record when the refresh began"
    assert 'echo "REFRESH_STARTED_UPTIME=${uptime}" >> "$GITHUB_ENV"' in job["steps"][0]["run"]

    def minutes(name: str) -> int:
        match = re.search(rf"{name}=\$\(\( (\d+) \* 60 \)\)", script)
        assert match is not None, name
        return int(match[1])

    # Every GitHub call is bounded; the arithmetic below charges each call
    # the most its own timeout(1) lets it take (the limit plus the kill delay).
    calls: dict[str, list[Fraction]] = {}
    # The timeout must enclose the entire retry loop, including its sleeps.
    fetch = re.search(r"fetch_main\(\) \{\s+timeout -k (\d+) (\d+) bash -c '([^']+)'\s+\}", code)
    assert fetch and fetch[3].index("for attempt in 1 2 3") < fetch[3].index("git fetch -q origin main")
    assert "sleep" in fetch[3]
    for match in GITHUB_CALL.finditer(code):
        name = match[1]
        assert name in LONG_CALLS | SHORT_CALLS, f"unclassified GitHub call: {name}"
        if name == "git fetch":
            assert fetch.start(3) <= match.start() < fetch.end(3)
            bound = fetch
        else:
            bound = re.search(r"timeout -k (\d+) (\d+) $", code[max(0, match.start() - 40):match.start()])
        assert bound is not None, f"unbounded: {code[match.start():match.start() + 60]}"
        calls.setdefault(name, []).append(Fraction(int(bound[1]) + int(bound[2]), 60))
    assert set(calls) == LONG_CALLS | SHORT_CALLS
    long = max(bound for name in LONG_CALLS for bound in calls[name])
    short = max(bound for name in SHORT_CALLS for bound in calls[name])
    assert (long, short) == (Fraction(130, 60), Fraction(30, 60))
    reproduce_bound = re.search(r"timeout -k (\d+) (\d+) uv run python -m scripts\.pricing\.quarantine reproduce", code)
    assert reproduce_bound is not None
    reproduce = Fraction(int(reproduce_bound[1]) + int(reproduce_bound[2]), 60)

    # The round's branch push comes before the last deadline check, so no
    # dispatch starts at or after minute 210 however long the push took; an
    # unlisted run is looked for from when its dispatch returned.
    order = [script.index('git push --force origin "HEAD:refs/heads/${BRANCH}"'),
             script.index('if [ "$(elapsed)" -ge "${CI_WAIT_DEADLINE}" ]; then\n    queue_recompute'),
             script.index("gh workflow run ci.yml \\\n    --ref"),
             script.index("dispatched_at=$(uptime_now)")]
    assert order == sorted(order)
    assert re.findall(r'since "\$\{dispatched_at\}"\)" -ge \$\(\( (\d+) \* 60 \)\)', script) == ["10", "10"]
    discovery = 10
    # Each attempt to publish checks the time first, before any call.
    assert re.search(r"publish_time_left\(\) \{\s+\[ \"\$\(elapsed\)\" -lt \"\$\{PUBLISH_DEADLINE\}\" \]\s+\}",
                     script)
    assert re.search(r'if ! publish_time_left; then\s+queue_recompute "no time remains to publish the checked '
                     r'snapshot"\s+exit 0\s+fi\s+fetch_main\s+'
                     r'main_sha=\$\(git rev-parse origin/main\)\s+if \[ "\$\{main_sha\}" = "\$\{PUBLISH_BASE\}" \]; '
                     r'then\s+publish_snapshot ', script)
    assert re.search(r'for accept_try in \$\(seq 1 "\$\{MAX_ACCEPT_TRIES\}"\); do\s+if ! publish_time_left; then\s+'
                     r'queue_recompute "no time remains to accept the checked snapshot onto main"\s+exit 0\s+fi\s+'
                     r'fetch_main\s+main_sha=\$\(git rev-parse origin/main\)', script)
    accepted = re.search(r'--job-started "\$\{REFRESH_STARTED_UPTIME:-\}" --deadline-minutes (\d+)\n',
                         steps["Wait for the accepted snapshot's own CI run"]["run"])
    assert accepted is not None
    accepted_deadline = int(accepted[1])

    # The CI wait. A reproduction or a dispatch starts only before minute 210
    # (ci_time_left, or the check before the dispatch); the deadline is
    # checked at every fourth poll, each a 15-second sleep and a run listing
    # or view, one of the four also a fetch. A rerun is requested only if its
    # request and the search for its attempt end by minute 210 and within the
    # poll budget (rerun_time_left), and every poll checks the search first:
    # it ends before either limit could end the wait (cancelling a failed
    # attempt that GitHub, as completed, refuses to cancel), and the deadline
    # check waits for a search still going. The wait ends by
    # minute 210 plus the longest thing started just before: the
    # reproduction (whose tree checks are local git); the polls up to the
    # next deadline check and the cancel; or the search for a run whose
    # dispatch returned late, then the same.
    assert set(re.findall(r"\bsleep (\d+)", code)) == {"15", "2"}
    reserve = re.search(r'rerun_time_left\(\) \{\s+\[ \$\(\( \$\(elapsed\) \+ (\d+) \+ (\d+) \* 60 \)\) -le '
                        r'"\$\{CI_WAIT_DEADLINE\}" \] && \\\s+\[ \$\(\( poll \+ (\d+) \)\) -le "\$\{ci_poll_limit\}" \]\s+\}',
                        script)
    assert reserve is not None
    # The reserve is the request's own bound, then the whole search: in time,
    # and in polls (each at least one 15-second sleep, all of it uptime,
    # after the last). The search is timed from when the request returned.
    search = re.findall(r'\[ "\$\(since "\$\{ci_rerun_requested_at\}"\)" -ge \$\(\( (\d+) \* 60 \)\) \]', script)
    assert search == [reserve[2]]
    assert re.search(r'gh run rerun "\$\{ci_run_id\}" --failed --repo "\$\{GITHUB_REPOSITORY\}"; then\s+echo [^\n]+\n'
                     r'\s+fi\n\s+ci_rerun_requested_at=\$\(uptime_now\)\n', script)
    assert Fraction(int(reserve[1]), 60) == long
    assert int(reserve[3]) * 15 >= int(reserve[2]) * 60
    assert script.index("if ! rerun_time_left; then") < script.index('gh run rerun "${ci_run_id}" --failed')
    # The loop runs the poll budget: a search fits it (rerun_time_left), so
    # neither the budget nor the loop's end can cut one off.
    assert script.count("ci_poll_limit=480\n") == 1
    assert script.count("ci_queue_allowance=240\n") == 1
    loop = script.index("for poll in $(seq 1 $(( ci_poll_limit + ci_queue_allowance ))); do")
    checks = [script.index(check, loop) for check in (
        'if [ -n "${ci_rerun_requested_at}" ] && [ "$(since "${ci_rerun_requested_at}")" -ge $(( 10 * 60 )) ]; then',
        'if [ "${poll}" -gt "${ci_poll_limit}" ]; then',
        'if [ $(( poll % 4 )) -eq 1 ] && [ -z "${ci_rerun_requested_at}" ] && '
        '[ "$(elapsed)" -ge "${CI_WAIT_DEADLINE}" ]; then',
        "if ! run_json=$(timeout -k 5 25 gh run view")]
    assert checks == sorted(checks)
    between_checks = 4 * (Fraction(15, 60) + short) + short
    wait_ends = minutes("CI_WAIT_DEADLINE") + max(
        reproduce, between_checks + short, long + discovery + between_checks + short)
    # A failed run: the branch's deletion, then the quarantine step.
    later = 10
    failed_ends = wait_ends + long + steps["Quarantine providers that failed snapshot CI"]["timeout-minutes"]

    # A passed run is published. The status bridge: per required context a
    # POST and up to 5 reads, 2 seconds apart; then up to 4 main pushes, each
    # failed one followed by a fetch, with 10, 20 and 30 seconds between.
    contexts = re.search(r'for context in ((?:"[^"]+" ?)+); do', script)
    assert contexts is not None and (n_contexts := len(re.findall(r'"[^"]+"', contexts[1]))) == 5
    reads = re.search(r"for status_read in \$\(seq 1 (\d+)\); do", script)
    assert reads is not None and (n_reads := int(reads[1])) == 5 and "sleep 2; fi" in script
    tries = re.search(r"for push_try in ((?:\d+ ?)+); do", script)
    assert tries is not None and (n_tries := len(tries[1].split())) == 4
    assert "sleep $(( push_try * 10 ))" in script
    publish = (n_contexts * ((1 + n_reads) * short + (n_reads - 1) * Fraction(2, 60))
               + n_tries * (long + short) + Fraction(sum(10 * t for t in range(1, n_tries)), 60))
    # The longest attempt is an acceptance try: a fetch, the red-main check,
    # the carry's model-change check, the branch push, then the publication (the exact one is a fetch and the
    # publication). The last starts before minute 292. At most a fetch and
    # three bounded calls follow: the next round's branch push, a dispatch
    # (the accepted snapshot's, or a recompute) and the branch's deletion.
    check_bound = re.search(r'timeout -k (\d+) (\d+) \\\n\s+uv run python "\$\{scratch\}/tree/scripts/pricing/refresh_inputs\.py" --verify-carry',
                            code)
    assert check_bound is not None
    check = Fraction(int(check_bound[1]) + int(check_bound[2]), 60)
    assert f"model-change check to {check} " in " ".join(
        line.strip().lstrip("#").strip() for line in script.splitlines() if line.strip().startswith("#"))
    attempt = 2 * short + check + long + publish
    passed_ends = minutes("PUBLISH_DEADLINE") + attempt + short + 3 * long
    # The accepted snapshot's wait looks for its run for FIND_SECONDS before
    # its deadline; it ends at most two of its bounded calls past it (the
    # view that began before it, then the cancel).
    assert passed_ends + Fraction(int(accepted_snapshot_ci.FIND_SECONDS), 60) <= accepted_deadline, passed_ends
    accepted_ends = accepted_deadline + Fraction(int(2 * accepted_snapshot_ci.GH_TIMEOUT_SECONDS), 60)

    assert minutes("ROUND_START_DEADLINE") < minutes("CI_WAIT_DEADLINE") < minutes("PUBLISH_DEADLINE")
    # A run the CI wait accepted always gets to be published.
    assert wait_ends < minutes("PUBLISH_DEADLINE")
    assert max(failed_ends, passed_ends, accepted_ends) + later <= job["timeout-minutes"] == 360
    # The workflow's comment gives the same figures.
    comment = " ".join(line.strip().lstrip("#").strip() for line in script.splitlines()
                       if line.strip().startswith("#"))
    for figure in (f"(by minute {math.ceil(wait_ends)});", f"the status bridge's {n_contexts * (1 + n_reads)} calls",
                   f"up to {n_tries} main pushes", f"takes at most {math.ceil(attempt)} minutes",
                   f"starts before minute {minutes('PUBLISH_DEADLINE')}.",
                   f"publication ends by minute {math.ceil(passed_ends)},",
                   f"at least {accepted_snapshot_ci.FIND_SECONDS / 60:g} minutes",
                   f"stops by minute {accepted_deadline},",
                   f"within two of its {accepted_snapshot_ci.GH_TIMEOUT_SECONDS / 60:g}-minute calls",
                   f"Later steps keep the job's last {later} minutes."):
        assert figure in comment, figure


def job_scripts() -> dict[str, str]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/refresh-prices.yml").read_text())
    return {step.get("name", ""): textwrap.dedent(step["run"])
            for step in workflow["jobs"]["refresh"]["steps"] if "run" in step}


def uptime_helpers() -> str:
    """The publication step's clock functions, from uptime_now to elapsed."""
    script = job_scripts()["Commit, verify, and push if changed"]
    start = script.index("uptime_now() {")
    end = script.index("\n}\n", script.index("elapsed() {")) + 3
    return script[start:end]


def bash(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("bash")
    assert executable is not None
    return subprocess.run(  # noqa: S603 -- the workflow's own shell code, local files only
        [executable, "--noprofile", "--norc", "-c", script], env={"PATH": os.environ.get("PATH", ""), **env},
        capture_output=True, text=True, timeout=HANG, check=False)


def test_the_job_measures_its_time_limits_on_the_uptime_clock_alone() -> None:
    # A wall clock (date, bash's $SECONDS) can step back or forward; the
    # machine's uptime never does. No step of the job reads a wall clock for
    # its time: only the first step reads uptime for the job's start, and the
    # publication step's limits read it through since(), as elapsed time.
    scripts = job_scripts()
    for name, script in scripts.items():
        for wall in ("date +%s", "SECONDS", "EPOCHREALTIME"):
            assert wall not in script, (name, wall)
    publication = scripts["Commit, verify, and push if changed"]
    assert publication.count('< "${REFRESH_UPTIME_FILE:-/proc/uptime}"') == 1
    # since()'s own reading, the fallback start, and the three anchors.
    assert publication.count("$(uptime_now)") == 5
    for anchor in ("dispatched_at", "reproduce_started", "ci_rerun_requested_at"):
        assert f"{anchor}=$(uptime_now)" in publication
    accepted = scripts["Wait for the accepted snapshot's own CI run"]
    assert "--deadline " not in accepted and "REFRESH_STARTED_UPTIME" in accepted


@pytest.mark.parametrize("uptime, recorded", [
    ("12345.67 54321.00\n", "12345"), ("9 3\n", "9"),
    ("unreadable\n", None), ("-5.0 1.0\n", None), ("\n", None), (None, None),
])
def test_the_first_step_records_the_jobs_start_on_the_uptime_clock(
    tmp_path: Path, uptime: str | None, recorded: str | None,
) -> None:
    # A runner whose uptime cannot be read fails here, before anything starts.
    source = tmp_path / "uptime"
    if uptime is not None:
        source.write_text(uptime)
    github_env = tmp_path / "github-env"
    result = bash(job_scripts()["Record when the refresh began"],
                  {"REFRESH_UPTIME_FILE": str(source), "GITHUB_ENV": str(github_env)})
    if recorded is None:
        assert result.returncode != 0 and not github_env.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert github_env.read_text() == f"REFRESH_STARTED_UPTIME={recorded}\n"


@pytest.mark.parametrize("uptime, started, expected", [
    ("12345.67 54321.00\n", "12000", ["12345", "345", "0", "0", "345"]),
    # A start the clock has not reached yet (it cannot be) reads as no time
    # gone, never as negative time: no budget grows from it.
    ("12345.67 54321.00\n", "13000", ["12345", "345", "0", "0", "0"]),
    # Without the first step's record, the limits count from here.
    ("12345.67 54321.00\n", "", ["12345", "345", "0", "0", "0"]),
    # An uptime that cannot be read reads as the time being up.
    ("unreadable\n", "12000", ["-1", "999999999", "999999999", "999999999", "999999999"]),
    (None, "12000", ["-1", "999999999", "999999999", "999999999", "999999999"]),
], ids=["read", "start-ahead", "no-start", "unreadable", "missing"])
def test_the_publication_steps_clock_reads_elapsed_uptime_never_below_zero(
    tmp_path: Path, uptime: str | None, started: str, expected: list[str],
) -> None:
    source = tmp_path / "uptime"
    if uptime is not None:
        source.write_text(uptime)
    env = {"REFRESH_UPTIME_FILE": str(source), "REFRESH_STARTED_UPTIME": started}
    probe = uptime_helpers() + (
        "\nuptime_now; since 12000; since 12345; since 13000; elapsed; since -1\n")
    result = bash(probe, env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [*expected, "999999999"]
    assert ("could not read the uptime clock" in result.stderr) is (uptime is None or uptime == "unreadable\n")


def limit_checks() -> str:
    """The publication step's clock functions, its deadlines, its time-left
    functions, and each inline deadline check as a function of its own."""
    script = job_scripts()["Commit, verify, and push if changed"]
    deadlines = re.findall(r"^(?:ROUND_START|CI_WAIT|PUBLISH)_DEADLINE=.*$", script, re.M)
    assert len(deadlines) == 3
    start = script.index("ci_time_left() {")
    functions = script[start:script.index("\n}\n", script.index("publish_time_left() {")) + 3]

    def condition(*markers: str) -> str:
        lines = [line.strip() for line in script.splitlines()
                 if line.strip().startswith("if ") and all(marker in line for marker in markers)]
        assert len(lines) == 1, markers
        return lines[0].removeprefix("if ").removesuffix("; then")

    checks = {
        "round_start_stops": condition("${round}", "ROUND_START_DEADLINE"),
        "dispatch_stops": condition('if [ "$(elapsed)"', "CI_WAIT_DEADLINE"),
        "poll_wait_stops": condition("poll % 4", "CI_WAIT_DEADLINE"),
    }
    return "\n".join([uptime_helpers(), *deadlines, functions,
                      *(f"{name}() {{\n  {test}\n}}" for name, test in checks.items())])


@pytest.mark.parametrize("elapsed, poll", [
    *((seconds, 1) for limit in (156 * 60, 210 * 60 - 130 - 10 * 60, 210 * 60, 292 * 60)
      for seconds in (limit - 1, limit, limit + 1)),
    (0, 439), (0, 440), (0, 441), (0, 479), (0, 480),
])
def test_each_time_limit_holds_until_its_second_and_ends_at_it(tmp_path: Path, elapsed: int, poll: int) -> None:
    # Each limit, read on the uptime clock, still allows its step one second
    # before it and stops it exactly at it: a round starts until minute 156,
    # a reproduction or rerun starts and a ci run is dispatched or waited for
    # until minute 210 (a rerun only if its request and 10-minute search end
    # by then, with 40 polls left of the 480), and a publication attempt
    # starts until minute 292.
    source = tmp_path / "uptime"
    source.write_text(f"{100_000 + elapsed}.42 1.00\n")
    names = ("round_start_stops", "ci_time_left", "rerun_time_left", "publish_time_left", "dispatch_stops",
             "poll_wait_stops")
    probe = limit_checks() + "\nround=2; poll=" + str(poll) + "; ci_poll_limit=480; ci_rerun_requested_at=\n" + "".join(
        f"if {name}; then echo {name}=yes; else echo {name}=no; fi\n" for name in names)
    result = bash(probe, {"REFRESH_UPTIME_FILE": str(source), "REFRESH_STARTED_UPTIME": "100000"})
    assert result.returncode == 0, result.stderr
    expected = {
        "round_start_stops": elapsed >= 156 * 60,
        "ci_time_left": elapsed < 210 * 60 and poll < 480,
        "rerun_time_left": elapsed + 130 + 10 * 60 <= 210 * 60 and poll + 40 <= 480,
        "publish_time_left": elapsed < 292 * 60,
        "dispatch_stops": elapsed >= 210 * 60,
        "poll_wait_stops": poll % 4 == 1 and elapsed >= 210 * 60,
    }
    assert result.stdout.split() == [f"{name}={'yes' if expected[name] else 'no'}" for name in names]


def test_an_unreadable_uptime_clock_ends_the_wait_as_the_time_limit_does(publication_repo: PublicationRepo) -> None:
    # From the third poll the uptime cannot be read: every limit counts as
    # reached, so the next deadline check ends the wait and cancels the run,
    # as at minute 210, instead of waiting with no clock to stop it.
    result = publication_repo.run(run_states=[("in_progress", None)], uptime_fault=3)
    assert_snapshot_withheld(publication_repo, result)
    assert "CI did not pass within the refresh's time limit (minute 210)" in result.stdout
    assert "could not read the uptime clock" in result.stderr
    assert len(ci_polls(publication_repo)) == 4
    assert_cancelled(publication_repo, result)


def test_an_uptime_clock_that_ran_back_never_gives_the_round_more_polls(publication_repo: PublicationRepo) -> None:
    # The failure is read at poll 450, and the uptime clock reads an hour
    # less after its reproduction than before it (only a broken clock could).
    # The reproduction's time counts as none, never as an hour returned to
    # the budget: with 30 polls left, no rerun is requested. Credited the
    # hour, the round would have requested one whose search the loop's end
    # cut off, leaving a late rerun going.
    states = [("in_progress", None, 1)] * 449 + [("completed", "failure", 1)] * 41
    result = publication_repo.run(run_states=states, reproduce_seconds=-3600, wall_seconds=LONG_WAIT_SECONDS)
    assert_snapshot_withheld(publication_repo, result)
    assert reruns(publication_repo) == []
    assert ci_failed_output(publication_repo) == ["snapshot_ci_failed=1234"]
    assert "too little time left to rerun it and look for the rerun" in result.stdout


def test_the_rerun_shares_the_round_poll_budget(publication_repo: PublicationRepo) -> None:
    # A rerun that never finishes still stops at the 120-minute (480-poll)
    # limit, and the run it waited for is cancelled by id.
    result = publication_repo.run(run_states=[("completed", "failure", 1), ("in_progress", None, 2)],
                                  wall_seconds=LONG_WAIT_SECONDS)
    assert_snapshot_withheld(publication_repo, result)
    assert "CI did not pass within 120 minutes" in result.stdout
    assert len(ci_polls(publication_repo)) == 480
    assert len(reruns(publication_repo)) == 1
    assert_cancelled(publication_repo, result)


@pytest.mark.parametrize("mutation, wall", [
    (None, None), ("reproduce_free", None), *((None, wall) for wall in WALL_STEPS)])
def test_the_reproduction_spends_the_round_poll_budget(
    publication_repo: PublicationRepo, mutation: str | None, wall: int | None,
) -> None:
    # The reproduction (here 16 seconds on the fake clock, one 15-second poll)
    # comes out of the 480-poll budget the rerun then shares, so the job's
    # time limit holds.
    result = publication_repo.run(run_states=[("completed", "failure", 1), ("in_progress", None, 2)],
                                  reproduce_seconds=16, mutation=mutation, wall_seconds=LONG_WAIT_SECONDS,
                                  wall_step=stepped("reproduce", wall))
    assert_snapshot_withheld(publication_repo, result)
    assert "CI did not pass within 120 minutes" in result.stdout
    assert len(ci_polls(publication_repo)) == (480 if mutation else 479)
    assert len(reproductions(publication_repo)) == len(reruns(publication_repo)) == 1


def test_publication_times_out_when_only_another_sha_passed(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(wrong_sha=True, wall_seconds=LONG_WAIT_SECONDS)
    assert_snapshot_withheld(publication_repo, result)
    assert "CI did not pass within" in result.stdout
    assert len([call for call in publication_repo.calls if call[:2] == ["run", "list"]]) == 480
    # No run was ever found for the SHA, so there is nothing to cancel.
    assert not any(call[:2] == ["run", "cancel"] for call in publication_repo.calls)


def listing_with_a_second_run() -> list[list[dict[str, object]]]:
    """Our run (1234) first; a second dispatch (5678) on the same branch and SHA
    appears ahead of it in later listings and concludes success before ours."""
    def ours(status: str, conclusion: str | None) -> dict[str, object]:
        return {"databaseId": 1234, "headSha": "$DISPATCHED_SHA",
                "status": status, "conclusion": conclusion}
    other = {"databaseId": 5678, "headSha": "$DISPATCHED_SHA",
             "status": "completed", "conclusion": "success"}
    rerun_failed = dict(ours("completed", "failure"), attempt=2)
    return [[ours("in_progress", None)], [other, ours("in_progress", None)],
            [other, ours("completed", "failure")], [other, rerun_failed]]


def test_poll_sticks_to_the_run_the_listing_first_selected(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(polls=listing_with_a_second_run())
    assert_snapshot_withheld(publication_repo, result)
    assert "CI concluded 'failure'" in result.stdout
    answers = [json.loads(event[2]) for event in publication_repo.events if event[0] == "poll"]
    assert [answer["databaseId"] for answer in answers] == [1234, 1234, 1234, 1234]
    repo = publication_repo.env["GITHUB_REPOSITORY"]
    poll = ["run", "view", "1234", "--repo", repo, "--json", "databaseId,headSha,status,conclusion,attempt"]
    inspection = ["run", "view", "1234", "--repo", repo, "--attempt"]
    assert [call for call in publication_repo.calls if call[:2] == ["run", "view"]] == [
        poll, poll, [*inspection, "1", "--json", "headSha,jobs"],
        poll, [*inspection, "2", "--json", "headSha,jobs"],
    ]
    assert reruns(publication_repo) == [["run", "rerun", "1234", "--failed", "--repo", repo]]
    assert len([call for call in publication_repo.calls if call[:2] == ["run", "list"]]) == 1


def test_poll_by_listing_mutation_is_detected(publication_repo: PublicationRepo) -> None:
    # Re-reading the listing lets the other run's success publish our SHA.
    result = publication_repo.run(polls=listing_with_a_second_run(), mutation="poll_by_listing")
    assert result.returncode == 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.dispatched_sha
    answers = [json.loads(event[2]) for event in publication_repo.events if event[0] == "poll"]
    assert [answer["databaseId"] for answer in answers] == [1234, 5678]


def test_publication_cancels_the_dispatched_run_it_stops_waiting_for(
    publication_repo: PublicationRepo,
) -> None:
    # Deleting the temporary branch does not cancel its run. A run still
    # queued when the gate gives up kept its jobs in the organization's
    # queue after nothing could use its result (2026-10-26 starvation).
    result = publication_repo.run(run_states=[("in_progress", None)], wall_seconds=LONG_WAIT_SECONDS)
    assert_snapshot_withheld(publication_repo, result)
    assert "CI did not pass within" in result.stdout
    calls = publication_repo.calls
    # Found by the listing once, then polled and cancelled by its id.
    assert len([call for call in calls if call[:2] == ["run", "list"]]) == 1
    assert len([call for call in calls if call[:2] == ["run", "view"]]) == 479
    assert_cancelled(publication_repo, result)


def test_publication_recomputes_when_main_rewound(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(move_main="backward")
    assert (publication_repo.root / "main-moved").read_text() == publication_repo.moved
    assert publication_repo.moved != publication_repo.base
    assert_snapshot_withheld(publication_repo, result, rounds=1)
    assert "does not descend from" in result.stdout


def assert_carried_onto(repo: PublicationRepo, parent: str, *extra: str) -> None:
    """Main is the snapshot commit on `parent`: parent's tree plus the snapshot."""
    assert repo.git("rev-parse", "refs/heads/main^", cwd=repo.root / "origin.git") == parent
    changed = repo.git("diff", "--name-only", parent, repo.main, cwd=repo.root / "origin.git")
    assert changed.splitlines() == sorted(["src/trusted_router/data/openrouter_snapshot.json", *extra])
    snapshot = repo.git("show", f"{repo.main}:src/trusted_router/data/openrouter_snapshot.json",
                        cwd=repo.root / "origin.git")
    assert snapshot == '{"generated": true}'


@pytest.mark.parametrize("path", [None, "docs/unrelated.md"])
def test_snapshot_is_carried_over_main_changes_that_are_not_refresh_inputs(
    publication_repo: PublicationRepo, path: str | None,
) -> None:
    # A merge lands while the first exact-SHA CI runs. It touches nothing the
    # refresh reads, so a snapshot that also heals a parser (which only its
    # own exact-SHA run may publish) moves onto it and its new SHA gets its
    # own complete CI run before statuses and the push (2026-11-07 starvation).
    result = publication_repo.run(advance_main={"dispatches": 1, "path": path}, parser_change=True)
    moved = (publication_repo.root / "main-moved").read_text().strip()
    assert_snapshot_published(publication_repo, result, rounds=2)
    first, second = publication_repo.dispatched_shas
    assert publication_repo.git("rev-parse", f"{first}^") == publication_repo.base
    assert publication_repo.main == second != first
    assert_carried_onto(publication_repo, moved, PARSER)
    assert "the snapshot changes a parser" in result.stdout
    assert f"carried the snapshot onto {moved}" in result.stdout


def test_snapshot_is_carried_before_the_first_ci_run(publication_repo: PublicationRepo) -> None:
    # Main moved while the refresh itself ran: carry before dispatching CI,
    # so the first exact-SHA run already checks the publishable SHA.
    result = publication_repo.run(premove="docs/unrelated.md")
    assert_snapshot_published(publication_repo, result, rounds=1)
    assert_carried_onto(publication_repo, publication_repo.moved)


@pytest.mark.parametrize("path", [
    "src/trusted_router/data/provider_models/fixture.json",  # a refresh output
    "scripts/pricing/providers/fixture.py",  # a dynamically imported adapter
    "src/trusted_router/money.py",  # catalog code in the import closure
])
def test_snapshot_is_recomputed_when_main_changes_a_refresh_input(
    publication_repo: PublicationRepo, path: str,
) -> None:
    assert covered_by_refresh_inputs(path)
    result = publication_repo.run(advance_main={"dispatches": 1, "path": path})
    assert_snapshot_withheld(publication_repo, result, rounds=1)
    assert "main gained changes to refresh inputs:" in result.stdout
    assert path in result.stdout


def covered_by_refresh_inputs(path: str) -> bool:
    return any(path == spec or (spec.endswith("/") and path.startswith(spec)) for spec in REFRESH_INPUTS)


@pytest.mark.parametrize("marked", [True, False])
def test_a_new_test_of_todays_catalog_stops_the_carry(publication_repo: PublicationRepo, marked: bool) -> None:
    # The list of inputs was written before main had the test, so it cannot
    # name it, and the snapshot's CI run did not run it.
    path = "tests/test_added_meanwhile.py"
    assert not covered_by_refresh_inputs(path)
    result = publication_repo.run(advance_main={
        "dispatches": 1, "path": path, "text": "@pytest.mark.live_catalog  #" if marked else "# a test"})
    if marked:
        assert_snapshot_withheld(publication_repo, result, rounds=1)
        assert "main gained a test of today's catalog" in result.stdout
    else:
        assert_snapshot_accepted(publication_repo, result)


def test_snapshot_is_recomputed_without_the_refresh_input_list(publication_repo: PublicationRepo) -> None:
    # No list, no proof that the snapshot is current: recompute as before.
    result = publication_repo.run(premove="docs/unrelated.md", inputs=False)
    assert_snapshot_withheld(publication_repo, result, rounds=0)
    assert "refresh input list unavailable" in result.stdout


def test_carrying_stops_after_bounded_ci_rounds(publication_repo: PublicationRepo) -> None:
    # Main moves during every exact-SHA CI run of a snapshot that heals a
    # parser: six rounds, then recompute.
    result = publication_repo.run(advance_main={"dispatches": 6, "path": None}, parser_change=True)
    assert_snapshot_withheld(publication_repo, result, rounds=6)
    assert "main advanced during each of 6 exact-SHA CI runs" in result.stdout
    assert len(set(publication_repo.dispatched_shas)) == 6


def test_carrying_stops_after_bounded_superseded_rounds(publication_repo: PublicationRepo) -> None:
    # Main moves during every run, each found and cancelled mid-run: the
    # early restart is bounded by the same six rounds.
    states = [("in_progress", None)] * 12 + [("completed", "success")]
    result = publication_repo.run(advance_main={"dispatches": 6, "path": None}, run_states=states,
                                  parser_change=True)
    assert_snapshot_withheld(publication_repo, result, rounds=6)
    assert "main advanced during each of 6 exact-SHA CI runs" in result.stdout
    assert len(cancels(publication_repo)) == 6
    assert_cancelled_cleanly(result)


def cancels(repo: PublicationRepo) -> list[list[str]]:
    return [call for call in repo.calls if call[:2] == ["run", "cancel"]]


def round_polls(repo: PublicationRepo) -> list[int]:
    """Poll answers each exact-SHA CI round read, in dispatch order."""
    counts: list[int] = []
    for event in repo.events:
        if event[0] == "ci-dispatch":
            counts.append(0)
        elif event[0] == "poll" and event[2]:
            counts[-1] += 1
    return counts


# Main moves just after round 1's dispatch; its run would take 13 polls.
SLOW_RUN = [("in_progress", None)] * 12 + [("completed", "success")]


def test_a_superseded_ci_run_is_cancelled_and_the_snapshot_carried_at_once(
    publication_repo: PublicationRepo,
) -> None:
    # Round 1's SHA cannot be pushed once main moves. The poll notices within
    # four polls, cancels that run by id and carries the snapshot onto the new
    # main straight away. Waiting out the doomed run needed main to stay still
    # for one whole CI run after it, which busy days never gave (2026-11-19/20).
    # (A data-only snapshot keeps its run instead: test_a_data_only_snapshot_keeps_its_run_when_main_moves.)
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, run_states=SLOW_RUN,
                                  parser_change=True)
    moved = (publication_repo.root / "main-moved").read_text().strip()
    assert_snapshot_published(publication_repo, result, rounds=2)
    assert_carried_onto(publication_repo, moved, PARSER)
    assert round_polls(publication_repo) == [4, 13]
    assert cancels(publication_repo) == [["run", "cancel", "1234", "--repo", publication_repo.env["GITHUB_REPOSITORY"]]]
    assert_cancelled_cleanly(result)
    events = publication_repo.events
    cancel = next(i for i, event in enumerate(events) if event[1:3] == ["run", "cancel"])
    second = [i for i, event in enumerate(events) if event[0] == "ci-dispatch"][1]
    assert cancel < second
    assert "cancelling superseded ci run 1234" in result.stdout


def test_a_superseded_ci_run_is_cancelled_before_recomputing(publication_repo: PublicationRepo) -> None:
    # Main changed a refresh input: recompute now, not after the doomed run.
    path = "src/trusted_router/money.py"
    result = publication_repo.run(advance_main={"dispatches": 1, "path": path}, run_states=SLOW_RUN)
    assert_snapshot_withheld(publication_repo, result, rounds=1)
    assert round_polls(publication_repo) == [4]
    assert len(cancels(publication_repo)) == 1
    assert_cancelled_cleanly(result)
    assert "main gained changes to refresh inputs:" in result.stdout


def test_an_unmoved_main_never_cancels_a_running_ci_run(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(run_states=SLOW_RUN)
    assert_snapshot_published(publication_repo, result)
    assert round_polls(publication_repo) == [13]
    assert cancels(publication_repo) == []


def test_snapshot_is_carried_over_static_site_changes(publication_repo: PublicationRepo) -> None:
    # Site pages under static/ are not refresh inputs (scripts/pricing/refresh_inputs.py).
    path = "src/trusted_router/static/choose-app.html"
    assert not covered_by_refresh_inputs(path)
    page = publication_repo.clone / path
    page.write_text("<html></html>\n")
    publication_repo.git("add", path)
    publication_repo.git("commit", "-qm", "Static page")
    publication_repo.git("push", "-q", "origin", "main")
    publication_repo.base = publication_repo.git("rev-parse", "HEAD")
    publication_repo.env["GITHUB_SHA"] = publication_repo.base
    (publication_repo.root / "events.jsonl").write_text("")
    result = publication_repo.run(advance_main={"dispatches": 1, "path": path}, run_states=SLOW_RUN,
                                  parser_change=True)
    assert_snapshot_published(publication_repo, result, rounds=2)
    assert_carried_onto(publication_repo, (publication_repo.root / "main-moved").read_text().strip(), PARSER)


def test_input_check_mutation_is_detected(publication_repo: PublicationRepo) -> None:
    # Without the input comparison a snapshot computed from the old catalog
    # code would be published over the change. The same safety assertion used
    # above must reject it.
    path = "src/trusted_router/money.py"
    result = publication_repo.run(advance_main={"dispatches": 1, "path": path}, mutation="input_check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(publication_repo.dispatched_shas) == 2
    assert publication_repo.git("rev-parse", "refs/heads/main^", cwd=publication_repo.root / "origin.git") == (
        publication_repo.root / "main-moved").read_text().strip()
    with pytest.raises(AssertionError):
        assert_snapshot_withheld(publication_repo, result, rounds=1)


def test_refresh_inputs_step_feeds_publication() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/refresh-prices.yml").read_text())
    steps = workflow["jobs"]["refresh"]["steps"]
    record = next(step for step in steps if step.get("id") == "refresh_inputs")
    publication = next(step for step in steps if step.get("id") == "publication")
    assert steps.index(record) == steps.index(publication) - 1
    assert record["run"].splitlines() == [
        "set -euo pipefail",
        "uv run python -m scripts.pricing.refresh_inputs --record /tmp",
        "# Renamed into place only once complete: publication reads the file,",
        "# which may be empty, as the list.",
        "mv /tmp/refresh-checked-inputs.partial /tmp/refresh-checked-inputs.txt",
    ]
    # A failed listing falls back to recomputation; it never blocks publication.
    assert record["continue-on-error"] is True
    assert "mapfile -t refresh_inputs < /tmp/refresh-inputs.txt" in publication["run"]
    assert "mapfile -t checked_inputs < /tmp/refresh-checked-inputs.txt" in publication["run"]


def test_publication_does_nothing_without_staged_changes(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(changed=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(publication_repo.env["GITHUB_OUTPUT"]).read_text() == "validated=true\n"
    assert publication_repo.main == publication_repo.base
    assert publication_repo.calls == []
    assert publication_repo.events == []  # Includes even no-op pushes.


@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_publication_waits_for_completed_ci(publication_repo: PublicationRepo, conclusion: str) -> None:
    states: list[tuple[str, str | None, int]] = [
        ("in_progress", None, 1), ("in_progress", None, 1), ("completed", conclusion, 1)]
    if conclusion == "failure":
        states += [("in_progress", None, 2), ("completed", "failure", 2)]
    result = publication_repo.run(run_states=states)
    assert_ci_completed_before_publication(publication_repo, states)
    if conclusion == "success":
        assert_snapshot_published(publication_repo, result)
    else:
        assert_snapshot_withheld(publication_repo, result)


@pytest.mark.parametrize("mutation", ["completion", "accept_pending"])
def test_pending_ci_mutations_are_detected(publication_repo: PublicationRepo, mutation: str) -> None:
    states = [("in_progress", None), ("in_progress", None), ("completed", "success")]
    result = publication_repo.run(run_states=states, mutation=mutation)
    message = "Must keep polling" if mutation == "completion" else "Publication occurred before"
    with pytest.raises(AssertionError, match=message):
        assert_ci_completed_before_publication(publication_repo, states)
    if mutation == "completion":
        assert_snapshot_withheld(publication_repo, result)  # Incorrectly rejects a pending run.
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert publication_repo.main == publication_repo.dispatched_sha
        with pytest.raises(AssertionError, match="completed successful CI"):
            assert_snapshot_published(publication_repo, result)


def test_status_bridge_order_mutation_is_detected(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(mutation="late_bridge")
    assert result.returncode == 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.dispatched_sha != publication_repo.base
    with pytest.raises(AssertionError, match="must precede the main push"):
        assert_snapshot_published(publication_repo, result)


@pytest.mark.parametrize("missing", [name for name, kind in PUBLICATION_COMMANDS.items() if kind != "fake"])
@pytest.mark.parametrize("ci_marker", [None, "CI", "GITHUB_ACTIONS"])
def test_missing_publication_tools_fail_in_ci(
    monkeypatch: pytest.MonkeyPatch, missing: str, ci_marker: str | None,
) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    if ci_marker:
        monkeypatch.setenv(ci_marker, "true")
    monkeypatch.setattr(shutil, "which", lambda name: None if name == missing else f"/fixture/{name}")
    expected = pytest.fail.Exception if ci_marker else pytest.skip.Exception
    assert_prerequisite_outcome(expected, missing)


def assert_prerequisite_outcome(expected: type[BaseException], missing: str) -> None:
    # An unexpected pytest.skip must become a failure, not silently skip the
    # test of this very policy (pytest.raises alone would let it escape).
    try:
        with pytest.raises(expected, match=f"require on PATH: {missing}"):
            publication_prerequisites()
    except pytest.skip.Exception as exc:
        raise AssertionError("CI prerequisites must fail instead of skipping") from exc


def test_missing_tool_skip_in_ci_mutation_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "jq" else f"/fixture/{name}")
    expected = pytest.fail.Exception
    # Mutate the failure action into the old unconditional skip behavior.
    monkeypatch.setattr(pytest, "fail", pytest.skip)
    with pytest.raises(AssertionError, match="CI prerequisites must fail instead of skipping"):
        assert_prerequisite_outcome(expected, "jq")


@pytest.mark.parametrize("guard", ["conclusion", "head_sha", "main_moved"])
def test_publication_guards_have_effect(publication_repo: PublicationRepo, guard: str) -> None:
    # A rewind isolates the main-moved guard: a divergent forward move would
    # also be rejected by Git's non-fast-forward rule, masking a missing guard.
    result = publication_repo.run(
        conclusion="failure" if guard == "conclusion" else "success",
        wrong_sha=guard == "head_sha",
        move_main="backward" if guard == "main_moved" else None,
        mutation=guard,
    )
    # The SAME safety assertion used above must reject every mutant, and the
    # remote ref must show an actual unsafe publication (not an unrelated error).
    with pytest.raises(AssertionError):
        assert_snapshot_withheld(publication_repo, result)
    assert result.returncode == 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.dispatched_sha != publication_repo.base
    if guard in {"conclusion", "head_sha"}:
        message = "completed successful CI" if guard == "conclusion" else "dispatched SHA"
        with pytest.raises(AssertionError, match=message):
            assert_snapshot_published(publication_repo, result)
    else:
        assert_snapshot_published(publication_repo, result)


def publication_parts() -> tuple[str, str, str]:
    """The publication step's publish_snapshot function, its round loop, and the whole step."""
    workflow = (ROOT / ".github/workflows/refresh-prices.yml").read_text(encoding="utf-8")
    step = workflow[workflow.index("- name: Commit, verify, and push if changed"):]
    step = step[:step.index("\n      - name: ", 1)]
    function = step[step.index("publish_snapshot() {"):]
    function = function[:function.index("\n          }\n")]
    rounds = step[step.index('for round in $(seq 1 "${MAX_ROUNDS}"); do'):]
    return function, rounds, step


def test_price_refresh_checks_exact_branch_sha_before_advancing_main() -> None:
    workflow = (ROOT / ".github/workflows/refresh-prices.yml").read_text(
        encoding="utf-8"
    )
    function, rounds, step = publication_parts()
    branch_ci_dispatch = "gh workflow run ci.yml \\\n"
    deploy_dispatch = (
        'gh workflow run deploy.yml --ref main --repo "${GITHUB_REPOSITORY}" -f track_main=true'
    )

    assert 'BRANCH="automation/price-refresh-${GITHUB_RUN_ID}"' in step
    assert "SNAPSHOT_SHA=$(git rev-parse HEAD)" in rounds
    assert 'git push --force origin "HEAD:refs/heads/${BRANCH}"' in rounds
    assert branch_ci_dispatch in rounds
    assert '--ref "${BRANCH}"' in rounds
    assert '--branch "${BRANCH}"' in rounds
    assert 'select(.headSha == \\"${SNAPSHOT_SHA}\\")' in rounds
    assert 'if [ "${conclusion}" = "success" ]' in rounds
    assert "statuses: write" in workflow
    assert 'ci_run_id=$(jq -r .databaseId <<<"${run_json}")' in rounds
    assert "git rebase" not in workflow
    status_bridge = '"repos/${GITHUB_REPOSITORY}/statuses/${SNAPSHOT_SHA}"'
    assert status_bridge in function
    assert 'for context in "lint" "test (1)" "test (2)" "test (3)" "CI"; do' in function
    assert '-f target_url="${ci_url}"' in function
    assert 'expected_status_url="${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/statuses/${SNAPSHOT_SHA}"' in function
    assert "status_id=$(jq -r '.id // empty'" in function
    assert '$(jq -r .url <<<"${status_json}")' in function
    assert '$(jq -r .context <<<"${status_json}")' in function
    assert '$(jq -r .state <<<"${status_json}")' in function
    assert '--jq "map(select(.id == ${status_id}))[0] // empty"' in function
    assert '$(jq -r .creator.login <<<"${verified_status}")' in function
    assert '!= "github-actions[bot]"' in function
    main_push = 'git push origin "HEAD:refs/heads/main"'
    assert step.count(main_push) == 1 and main_push in function
    assert function.index(status_bridge) < function.index(main_push)
    # The push-race guard inside the function compares main with the parent.
    assert function.index(main_push) < function.index(
        'if [ "$(git rev-parse origin/main)" != "${PUBLISH_BASE}" ]; then')
    # In each round: dispatch, the exact SHA's success, then main is re-read
    # before either publication (exact, or accepted onto the new main).
    exact_guard = 'if [ "${main_sha}" = "${PUBLISH_BASE}" ]; then'
    assert rounds.index(branch_ci_dispatch) < rounds.index('if [ "${conclusion}" = "success" ]') \
        < rounds.index(exact_guard) < rounds.index('publish_snapshot "Exact snapshot CI passed"') \
        < rounds.index('if ! accept_check "${main_sha}"; then') \
        < rounds.index('parent_ci=$(main_ci_state "${main_sha}")') \
        < rounds.index('if [ "${parent_ci}" != green ] && [ "${parent_ci}" != pending ]; then') \
        < rounds.index("publish_snapshot \"Snapshot CI passed on")
    assert deploy_dispatch in workflow
    assert workflow.index(main_push) < workflow.index(deploy_dispatch)
    assert "deploy_synthetic_monitor" not in workflow
    assert "WARN: failed to dispatch deploy.yml" not in workflow


def test_price_refresh_publishes_only_after_exact_snapshot_ci() -> None:
    # The gate is the full ci.yml run on the exact generated SHA; a local
    # ruff/mypy/pytest pass duplicated a subset of it and cost ~2 h per run.
    workflow = (ROOT / ".github/workflows/refresh-prices.yml").read_text(
        encoding="utf-8"
    )
    commit_step = "- name: Commit, verify, and push if changed"
    assert "- name: Validate generated catalog before commit" not in workflow
    before_commit = workflow[: workflow.index(commit_step)]
    assert "uv run pytest" not in before_commit
    _, rounds, _ = publication_parts()
    dispatch = rounds.index("gh workflow run ci.yml")
    exact_sha = rounds.index('map(select(.headSha == \\"${SNAPSHOT_SHA}\\"))')
    success = rounds.index('if [ "${conclusion}" = "success" ]; then')
    publish = rounds.index("publish_snapshot ")
    assert dispatch < exact_sha < success < publish


def test_an_accepted_snapshot_waits_for_its_own_ci_run() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/refresh-prices.yml").read_text())
    steps = workflow["jobs"]["refresh"]["steps"]
    publication = next(i for i, step in enumerate(steps) if step.get("id") == "publication")
    verify = steps[publication + 1]
    assert verify["if"] == "steps.publication.outputs.accepted_sha != ''"
    assert "python3 -m scripts.pricing.accepted_snapshot_ci" in verify["run"]
    assert '--branch "automation/price-refresh-${GITHUB_RUN_ID}"' in verify["run"]
    assert verify["env"]["ACCEPTED_SHA"] == "${{ steps.publication.outputs.accepted_sha }}"
    assert "continue-on-error" not in verify
    validated = next(step for step in steps if step.get("name") == "Catalog refresh validated")
    assert steps.index(validated) > publication + 1  # skipped when the run is red


def test_refresh_still_requires_billing_proofs_in_exact_snapshot_ci() -> None:
    # Excluding the redundant local oracle pass is safe only while the
    # required exact-SHA CI runs the proof oracle for a commit that can
    # change the oracle's result. That CI is the refresh's dispatch run. The
    # oracle builds its catalog from each case's fixture body, so a commit
    # that touches only published catalog data cannot; ci.yml skips the
    # shards for exactly that commit (data-only) or for a commit none of
    # whose changes the oracle reads (run_proof_oracle), and runs them for a
    # refresh that rewrote a parser under src/. It runs the default
    # lifecycle clock: no endpoint the oracle settles changes between the
    # clocks (tests/test_async_settle_proof_oracle.py holds that).
    from scripts.ci.commit_scope import DATA_ONLY_CONDITION, path_condition

    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    job = ci["jobs"]["proof-oracle"]
    assert job["if"] == f"{DATA_ONLY_CONDITION} && {path_condition('run_proof_oracle')}"
    assert job["needs"] == "scope"
    assert "continue-on-error" not in job
    matrix = job["strategy"]["matrix"]
    assert set(matrix) == {"clock", "shard"} and matrix["clock"] == ["default"]
    proof_steps = [step for step in job["steps"] if "-m proof_oracle" in step.get("run", "")]
    assert len(proof_steps) == 1
    # Every shard of the split runs, once.
    plan = next(step["run"] for step in job["steps"] if "shard_files.py" in step.get("run", ""))
    count = int(re.search(r"--shard \$\{\{ matrix\.shard \}\}/(\d+) ", plan)[1])
    assert matrix["shard"] == list(range(1, count + 1))
    assert "if" not in proof_steps[0]
    assert "continue-on-error" not in proof_steps[0]


def test_requeued_snapshot_cannot_reconcile_published_coverage(tmp_path: Path) -> None:
    step = job_scripts()["Reconcile model-discovery coverage issue"]
    result = subprocess.run(  # noqa: S603 - run the actual workflow step without gh or credentials
        ["/bin/bash", "-c", step], cwd=tmp_path, text=True, capture_output=True,
        env={"JOB_STATUS": "success", "COVERAGE_OUTCOME": "success", "VALIDATED": "", "PATH": str(tmp_path)},
        timeout=HANG,
    )
    assert result.returncode == 0, result.stderr
    assert "Catalog publication deferred" in result.stdout


def test_model_discovery_gap_alerts_without_freezing_safe_provider_updates() -> None:
    workflow = (ROOT / ".github/workflows/refresh-prices.yml").read_text(
        encoding="utf-8"
    )
    coverage_step = "- name: Price-source coverage audit"
    commit_step = "- name: Commit, verify, and push if changed"
    final_alert = "- name: Reconcile model-discovery coverage issue"

    assert workflow.index(coverage_step) < workflow.index(commit_step)
    assert workflow.index(commit_step) < workflow.index(final_alert)
    coverage = workflow[
        workflow.index(coverage_step) : workflow.index(commit_step)
    ]
    assert "id: coverage_audit" in coverage
    assert "continue-on-error: true" in coverage
    # A required-model gap is provider-scoped: annotated and tracked, never a
    # global publication block that ages every other manifest to fail-closed.
    assert "--strict-model-discovery" not in workflow
    assert "--annotate-model-discovery-gaps" in coverage
    assert "'^::error title=Model discovery coverage gap::'" in coverage
    assert "gap_attention=true" in coverage
    assert "tee /tmp/coverage-summary.txt" in coverage

    # Audio sources hold independently of refresh.py; all three summaries
    # feed the held-price issue.
    refresh_step = workflow[
        workflow.index("- name: Refresh provider-direct prices (with self-heal)") :
        workflow.index("- name: Sanity-check for price spikes + record deltas")
    ]
    assert "python -m scripts.pricing.speech | tee /tmp/speech-summary.txt" in refresh_step
    assert "python -m scripts.pricing.transcription | tee /tmp/transcription-summary.txt" in refresh_step
    held_issue = workflow[workflow.index("- name: Reconcile held-price issue") :]
    assert "for summary in /tmp/refresh-summary.txt /tmp/speech-summary.txt /tmp/transcription-summary.txt; do" in held_issue
    assert 'for summary in ${summaries}; do' in held_issue
    assert "sed -n '/^Held for price review/,/^$/p' \"${summary}\"" in held_issue
    # The slice ends where the job's last step begins. That step is no issue
    # alert: it decides about a deploy and fails on purpose when it cannot
    # (tests/test_price_snapshot_deploy.py).
    deploy_check = "- name: Deploy a price snapshot no rollout has carried"
    held_price = workflow.index("- name: Reconcile held-price issue")
    assert workflow.index(final_alert) < held_price < workflow.index(deploy_check)
    alert = workflow[workflow.index(final_alert) : workflow.index(deploy_check)]
    assert "VALIDATED: ${{ steps.publication.outputs.validated }}" in alert
    assert "COVERAGE_OUTCOME: ${{ steps.coverage_audit.outcome }}" in alert
    assert 'title="[bot] Model discovery coverage gaps"' in alert
    assert "gh issue create" in alert
    assert "gh issue edit" in alert
    assert "gh issue close" in alert
    assert "exit 1" not in alert
    assert "issues: write" in workflow

    spike_gate = workflow[
        workflow.index("- name: Sanity-check for price spikes + record deltas") :
        workflow.index("- name: Refresh provider social cards")
    ]
    assert "continue-on-error" not in spike_gate


@pytest.mark.parametrize("fault", [
    "creator", "post_url", "get_empty", "get_url", "get_context", "get_state", "get_target", "get_error",
])
def test_publication_withholds_snapshot_when_status_verification_fails(
    publication_repo: PublicationRepo, fault: str,
) -> None:
    # A status GitHub did not create as github-actions[bot], a POST response for
    # another URL, or a status the SHA-scoped GET cannot find must stop the push.
    result = publication_repo.run(status_fault=fault)
    assert result.returncode != 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.base
    assert not any(call[:3] == ["workflow", "run", "deploy.yml"] for call in publication_repo.calls)
    gets = [call for call in publication_repo.calls if call[0] == "api" and "--method" not in call]
    assert len(gets) == (0 if fault == "post_url" else 5 if fault == "get_empty" else 1)


@pytest.mark.parametrize("missing_reads", [1, 4])
def test_publication_waits_only_for_the_exact_missing_status(
    publication_repo: PublicationRepo, missing_reads: int,
) -> None:
    result = publication_repo.run(status_missing_reads=missing_reads)
    assert_snapshot_published(publication_repo, result, status_gets=5 + missing_reads)
    # Only the last status is read again: the first four readbacks name ids 1
    # to 4, and every later one names the fifth.
    gets = [call for call in publication_repo.calls if call[0] == "api" and "--method" not in call]
    ids = [next(int(part.split(".id == ")[1].split(")")[0]) for part in call if ".id == " in part)
           for call in gets]
    assert ids == [1, 2, 3, 4] + [5] * (missing_reads + 1)


def test_publication_stops_when_exact_status_stays_missing(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(status_missing_reads=5)
    assert result.returncode != 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.base
    assert publication_repo.dispatches == [publication_repo.dispatch("ci.yml", "automation/price-refresh-42")]
    output = Path(publication_repo.env["GITHUB_OUTPUT"])
    assert not output.exists() or "validated=true" not in output.read_text()
    assert "not visible after 5 reads" in result.stdout
    status_calls = [call for call in publication_repo.calls if call[0] == "api"]
    assert len([call for call in status_calls if "POST" in call]) == 5
    assert len([call for call in status_calls if "--method" not in call]) == 9


@pytest.mark.parametrize("mutation", [None, "poll_workflow", "poll_event"])
def test_poll_must_select_the_exact_ci_dispatch(publication_repo: PublicationRepo, mutation: str | None) -> None:
    # Polling another workflow or event could let an unrelated successful run
    # gate publication; the fake gh only answers the exact ci.yml dispatch
    # query. A refused listing is a failed poll, asked again: the refresh
    # starts at minute 209 so that the time limit stops the wait 10 minutes
    # after the dispatch (40 polls; the 41st's check stops it), not after the
    # round's 480.
    result = publication_repo.run(mutation=mutation, started_minutes_ago=209)
    if mutation is None:
        assert_snapshot_published(publication_repo, result)
        return
    assert result.returncode != 0, result.stdout + result.stderr
    assert publication_repo.main == publication_repo.base
    assert "Unexpected run selection" in result.stderr
    assert "CI did not pass within the refresh's time limit (minute 210), its run never listed" in result.stdout
    assert len(ci_polls(publication_repo)) == 40


def main_push_attempts(repo: PublicationRepo) -> int:
    return sum(1 for event in repo.events if event[0] == "git" and "HEAD:refs/heads/main" in event)


def assert_pushed_snapshot_withheld(
    repo: PublicationRepo, result: subprocess.CompletedProcess[str], *, attempts: int,
) -> None:
    assert result.returncode != 0, result.stdout + result.stderr
    assert repo.main == repo.base
    output = Path(repo.env["GITHUB_OUTPUT"])
    assert not output.exists() or "validated=true" not in output.read_text()
    assert "branch protection rejected an exact SHA" in result.stdout
    assert main_push_attempts(repo) == attempts
    # Statuses are posted once; a push retry never re-posts or re-dispatches.
    assert len([call for call in repo.calls if call[0] == "api" and "POST" in call]) == 5
    assert repo.dispatches == [repo.dispatch("ci.yml", "automation/price-refresh-42")]


@pytest.mark.parametrize("rejects", [1, 3])
def test_a_lagging_protection_hook_is_retried_for_the_same_sha(
    publication_repo: PublicationRepo, rejects: int,
) -> None:
    # 2026-11-22: GitHub's hook said 'Required status check "CI" is expected'
    # three seconds after the CI status was created and read back.
    result = publication_repo.run(protection_rejects=rejects)
    assert_snapshot_published(publication_repo, result, main_pushes=rejects + 1)
    assert result.stdout.count("::warning title=Snapshot push retry::") == rejects


def test_a_lagging_protection_hook_retry_is_detected(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(protection_rejects=1, mutation="no_push_retry")
    assert_pushed_snapshot_withheld(publication_repo, result, attempts=1)


def test_protection_lag_retries_are_bounded(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(protection_rejects=4)
    assert_pushed_snapshot_withheld(publication_repo, result, attempts=4)


def test_plural_absent_required_checks_are_retried(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(
        protection_rejects=1, protection_message="2 of 5 required status checks are expected.",
    )
    assert_snapshot_published(publication_repo, result, main_pushes=2)


@pytest.mark.parametrize("message", [
    'Required status check "CI" is failing.',
    "2 of 5 required status checks are expected. 1 of 5 required status checks is failing.",
    "Changes must be made through a pull request.",
])
@pytest.mark.parametrize("mutation", [None, "retry_any_rejection"])
def test_other_protection_rejections_are_never_retried(
    publication_repo: PublicationRepo, message: str, mutation: str | None,
) -> None:
    result = publication_repo.run(protection_rejects=1, protection_message=message, mutation=mutation)
    if mutation is None:
        assert_pushed_snapshot_withheld(publication_repo, result, attempts=1)
    else:
        # Negative control: retrying every rejection publishes past a real one.
        assert result.returncode == 0, result.stdout + result.stderr
        assert main_push_attempts(publication_repo) == 2


def test_main_moving_during_a_protection_retry_carries_the_snapshot(
    publication_repo: PublicationRepo,
) -> None:
    # A rejected push re-reads main. Once main moved, the round loop carries
    # the snapshot and checks the carried SHA from scratch: the checked SHA is
    # never retried onto a parent it was not checked on.
    result = publication_repo.run(
        protection_rejects=1, protection_moves_main=True,
        run_states=[("completed", "success"), ("completed", "success")], parser_change=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    moved = (publication_repo.root / "main-moved").read_text().strip()
    first, carried = publication_repo.dispatched_shas
    assert first != carried
    origin = publication_repo.root / "origin.git"
    assert publication_repo.main == carried
    assert publication_repo.git("rev-parse", f"{carried}^", cwd=origin) == moved
    # Each round's statuses name only that round's exact SHA.
    posts = [call for call in publication_repo.calls if call[0] == "api" and "POST" in call]
    assert [call[3].rsplit("/", 1)[1] for call in posts] == [first] * 5 + [carried] * 5
    pushes = [event for event in publication_repo.events
              if event[0] == "git" and "HEAD:refs/heads/main" in event]
    assert len(pushes) == 2
    assert Path(publication_repo.env["GITHUB_OUTPUT"]).read_text().endswith("validated=true\n")
    assert "main raced the checked snapshot push" in result.stdout


# --- Accepting a carried data-only snapshot (2026-11-25, run 45553277992) ---


def accepted_dispatch_index(repo: PublicationRepo) -> int:
    return [i for i, event in enumerate(repo.events) if event[0] == "ci-dispatch"][-1]


def assert_snapshot_accepted(
    repo: PublicationRepo, result: subprocess.CompletedProcess[str], *, tested: int = 1,
    main_pushes: int = 1, posts: int = 5, reruns: tuple[str, ...] = (), parent_ci: str = "green",
) -> str:
    """The snapshot CI run passed on an earlier main; its carried copy is main, with its own CI run dispatched."""
    assert result.returncode == 0, result.stdout + result.stderr
    accepted = repo.main
    assert Path(repo.env["GITHUB_OUTPUT"]).read_text() == "".join(
        f"ci_rerun={rerun}\n" for rerun in reruns) + f"accepted_sha={accepted}\nvalidated=true\n"
    shas = repo.dispatched_shas
    # `tested` snapshot CI runs, then the accepted SHA's own run, dispatched once.
    assert len(shas) == tested + 1, shas
    tested_sha = shas[tested - 1]
    assert shas[-1] == accepted != tested_sha
    assert repo.dispatches == [repo.dispatch("ci.yml", "automation/price-refresh-42")] * (tested + 1)
    origin = repo.root / "origin.git"
    parent = repo.git("rev-parse", f"{accepted}^", cwd=origin)
    # The data is byte-identical to what the snapshot CI run checked, and
    # main's own changes are untouched: the accepted commit is a pure carry.
    assert repo.git("diff", "--name-only", f"{tested_sha}^", tested_sha, cwd=origin) == repo.git(
        "diff", "--name-only", parent, accepted, cwd=origin)
    for path in repo.git("diff", "--name-only", parent, accepted, cwd=origin).splitlines():
        assert repo.git("show", f"{accepted}:{path}", cwd=origin) == repo.git(
            "show", f"{tested_sha}:{path}", cwd=origin)
    # The run that passed answered for the tested SHA, before anything was published.
    events = repo.events
    answers = [(i, json.loads(event[2])) for i, event in enumerate(events) if event[0] == "poll" and event[2]]
    passed = [i for i, answer in answers if answer["headSha"] == tested_sha
              and answer["status"] == "completed" and answer["conclusion"] == "success"]
    assert passed
    # The latest check of the actual parent must have this answer, not merely be present.
    checks = [i for i, event in enumerate(events) if event[0] == "main-ci" and event[1] == parent]
    pushes = [i for i, event in enumerate(events) if event[0] == "git" and "HEAD:refs/heads/main" in event]
    assert len(pushes) == main_pushes
    assert checks and passed[0] < checks[-1] < pushes[-1]
    assert events[checks[-1]][2] == parent_ci
    # Statuses name the accepted SHA and the run that checked its data.
    status_posts = [(i, event) for i, event in enumerate(events) if event[:2] == ["gh", "api"] and "POST" in event]
    assert len(status_posts) == posts
    last = status_posts[-5:]
    assert all(f"/statuses/{accepted}" in event[4] for _, event in last)
    assert all(any(arg.startswith("description=Snapshot CI passed on " + tested_sha[:12]) for arg in event)
               for _, event in last)
    assert all(f"target_url={repo.env['GITHUB_SERVER_URL']}/{repo.env['GITHUB_REPOSITORY']}/actions/runs/1234"
               in event for _, event in last)
    assert all(i < pushes[-1] for i, _ in last)
    # Rule 5: the accepted SHA's own exact-SHA CI run, dispatched after the push.
    assert pushes[-1] < accepted_dispatch_index(repo)
    assert not any(call[:3] == ["workflow", "run", "deploy.yml"] for call in repo.calls)
    return tested_sha


@pytest.mark.parametrize("path", [None, "docs/unrelated.md"])
def test_a_data_only_snapshot_is_accepted_onto_a_main_that_moved_during_ci(
    publication_repo: PublicationRepo, path: str | None,
) -> None:
    # One green snapshot CI run publishes, however often main merges: no
    # second CI round that the next merge would cancel again.
    result = publication_repo.run(advance_main={"dispatches": 1, "path": path})
    moved = (publication_repo.root / "main-moved").read_text().strip()
    tested = assert_snapshot_accepted(publication_repo, result)
    assert publication_repo.git("rev-parse", f"{tested}^") == publication_repo.base
    assert_carried_onto(publication_repo, moved)
    assert f"accepting the data-only snapshot onto {moved}" in result.stdout


def test_a_data_only_snapshot_keeps_its_run_when_main_moves(publication_repo: PublicationRepo) -> None:
    # Before, the move cancelled the run and restarted CI on the new main:
    # four restarts and 3.5 hours without a snapshot on 2026-11-25.
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, run_states=SLOW_RUN)
    assert_snapshot_accepted(publication_repo, result)
    assert cancels(publication_repo) == []
    assert round_polls(publication_repo) == [13, 0]
    assert result.stdout.count("keeping ci run 1234") == 1


def test_a_kept_run_is_cancelled_once_main_changes_a_refresh_input(publication_repo: PublicationRepo) -> None:
    # Kept on the first merge (docs). A later merge changes catalog code, so
    # no success of this run could publish: cancel it then and recompute.
    states = [("in_progress", None)] * 20 + [("completed", "success")]
    result = publication_repo.run(advance_main={"dispatches": 1, "path": "docs/unrelated.md"},
                                  run_states=states, poll_move=(6, "src/trusted_router/money.py"))
    assert "keeping ci run 1234" in result.stdout
    assert_snapshot_withheld(publication_repo, result, rounds=1)
    assert round_polls(publication_repo) == [8]
    assert len(cancels(publication_repo)) == 1
    assert_cancelled_cleanly(result)
    assert "main gained changes to refresh inputs:" in result.stdout


def test_snapshot_ci_failure_after_a_kept_run_still_withholds(publication_repo: PublicationRepo) -> None:
    # Keeping the run changes nothing about a red one: one rerun, then the
    # snapshot is withheld and the quarantine step gets the run.
    states: list[tuple[str, str | None, int]] = (
        [("in_progress", None, 1)] * 4 + [("completed", "failure", 1), ("completed", "failure", 2)])
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, run_states=states)
    assert result.returncode != 0
    assert "snapshot_ci_failed=1234" in Path(publication_repo.env["GITHUB_OUTPUT"]).read_text()
    assert publication_repo.main == (publication_repo.root / "main-moved").read_text().strip()
    assert not any(call[0] == "api" for call in publication_repo.calls)


@pytest.mark.parametrize("status", ["queued", "pending", "in_progress"])
def test_a_main_still_in_ci_needs_no_other_snapshot_round(publication_repo: PublicationRepo, status: str) -> None:
    # Only the newest run counts, and one that has not failed is enough: the
    # accepted SHA's own run tests all of the code again before anything
    # deploys (test_ci_scope_step.py: a snapshot already on main).
    main_ci = [{"status": status, "conclusion": None, "event": "push"},
               {"status": "completed", "conclusion": "failure", "event": "push"}]
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, main_ci=main_ci)
    assert_snapshot_accepted(publication_repo, result, parent_ci="pending")
    assert [e[2] for e in publication_repo.events if e[0] == "main-ci"] == ["pending"]
    assert "(CI pending)" in result.stdout


@pytest.mark.parametrize("main_ci, fault", [
    ([], None),
    ([{"status": "completed", "conclusion": "success", "event": "pull_request"}], None),
    ([{"status": "in_progress", "conclusion": None, "event": "pull_request"}], None),
    ([{"status": "completed", "conclusion": "failure", "event": "workflow_dispatch"},
      {"status": "completed", "conclusion": "success", "event": "push"}], None),
    ([{"status": "completed", "conclusion": "failure", "event": "push"}], None),
    ([{"status": "completed", "conclusion": "cancelled", "event": "push"}], None),
    (None, "error"),
])
def test_a_red_or_unknown_main_takes_the_exact_sha_path(
    publication_repo: PublicationRepo, main_ci: list[dict[str, object]] | None, fault: str | None,
) -> None:
    # Rule 4: never build on a main whose own CI is red (or unreadable): the
    # next round carries the snapshot and checks that exact SHA instead.
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, main_ci=main_ci,
                                  main_ci_fault=fault)
    assert_snapshot_published(publication_repo, result, rounds=2)
    assert_carried_onto(publication_repo, (publication_repo.root / "main-moved").read_text().strip())
    assert "not accepting ci run 1234" in result.stdout


def test_accepting_a_red_main_is_detected(publication_repo: PublicationRepo) -> None:
    red = [{"status": "completed", "conclusion": "failure", "event": "push"}]
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, main_ci=red,
                                  mutation="accept_red_main")
    # Built on the red main: the check ran but its result was ignored.
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"accepted_sha={publication_repo.main}" in Path(publication_repo.env["GITHUB_OUTPUT"]).read_text()
    with pytest.raises(AssertionError):
        assert_snapshot_accepted(publication_repo, result)
    with pytest.raises(AssertionError):
        assert_snapshot_published(publication_repo, result, rounds=2)


def test_accepting_a_parser_change_is_detected(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, parser_change=True,
                                  mutation="accept_parser")
    assert_snapshot_accepted(publication_repo, result)
    with pytest.raises(AssertionError):
        assert_snapshot_published(publication_repo, result, rounds=2)


def test_an_accepted_snapshot_without_its_own_ci_run_is_detected(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None}, mutation="no_accepted_ci")
    assert result.returncode == 0, result.stdout + result.stderr
    with pytest.raises(AssertionError):
        assert_snapshot_accepted(publication_repo, result)


def test_a_refresh_input_change_is_never_accepted(publication_repo: PublicationRepo) -> None:
    path = "src/trusted_router/money.py"
    result = publication_repo.run(advance_main={"dispatches": 1, "path": path})
    assert_snapshot_withheld(publication_repo, result, rounds=1)
    assert "main gained changes to refresh inputs:" in result.stdout
    assert "accepting the data-only snapshot" not in result.stdout


def test_a_raced_accepted_push_is_carried_again(publication_repo: PublicationRepo) -> None:
    # Main merges again between the carry and the push: carry onto that head
    # and push again, on the same CI run, without a new snapshot CI round.
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None},
                                  protection_rejects=1, protection_moves_main=True)
    assert_snapshot_accepted(publication_repo, result, main_pushes=2, posts=10)
    assert "main raced the accepted snapshot push (try 1/5)" in result.stdout
    assert_carried_onto(publication_repo, (publication_repo.root / "main-moved").read_text().strip())


def test_a_raced_exact_push_is_accepted_onto_the_new_main(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(protection_rejects=1, protection_moves_main=True)
    assert_snapshot_accepted(publication_repo, result, main_pushes=2, posts=10)
    assert "main raced the checked snapshot push" in result.stdout


def test_raced_accepted_pushes_are_bounded(publication_repo: PublicationRepo) -> None:
    # Five raced carries, then a new round: carry and an exact-SHA CI run.
    result = publication_repo.run(advance_main={"dispatches": 1, "path": None},
                                  protection_rejects=5, protection_moves_main=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "main raced the accepted snapshot push (try 5/5)" in result.stdout
    assert len(publication_repo.dispatched_shas) == 2
    assert publication_repo.main == publication_repo.dispatched_shas[-1]
    assert main_push_attempts(publication_repo) == 6
    assert Path(publication_repo.env["GITHUB_OUTPUT"]).read_text() == "validated=true\n"


# --- Checked inputs (2026-12-09, run 48206165910) ---

# What #3317 changed that the refresh then counted as inputs. Only
# storage_models.py is still loaded by a refresh, as a checked input.
BLOCK_ACCESS_MERGE = {
    "src/trusted_router/storage.py": False,
    "src/trusted_router/storage_gcp.py": False,
    "src/trusted_router/storage_models.py": True,
    "src/trusted_router/storage_postgres.py": False,
    "src/trusted_router/store_protocol.py": False,
}


def model_change_checks(repo: PublicationRepo) -> list[list[str]]:
    return [event for event in repo.events
            if event[0] == "uv" and "--verify-carry" in event]


@pytest.mark.parametrize("path, checked", BLOCK_ACCESS_MERGE.items())
def test_a_control_plane_merge_keeps_the_snapshot(
    publication_repo: PublicationRepo, path: str, checked: bool,
) -> None:
    result = publication_repo.run(advance_main={"dispatches": 1, "path": path}, run_states=SLOW_RUN)
    assert_snapshot_accepted(publication_repo, result)
    assert cancels(publication_repo) == []
    assert_carried_onto(publication_repo, (publication_repo.root / "main-moved").read_text().strip())
    assert len(model_change_checks(publication_repo)) == (1 if checked else 0)
    # The check ran before anything was published, and its checkout is gone.
    if checked:
        events = publication_repo.events
        check = events.index(model_change_checks(publication_repo)[0])
        assert check < next(i for i, event in enumerate(events) if event[:2] == ["gh", "api"])
    assert len(publication_repo.git("worktree", "list").splitlines()) == 1


CHECKED_PATH = "src/trusted_router/config.py"


@pytest.mark.parametrize("answer", ["fails", "timeout"])
def test_a_snapshot_whose_model_changes_do_not_hold_is_recomputed(
    publication_repo: PublicationRepo, answer: str,
) -> None:
    assert CHECKED_PATH in CHECKED_INPUTS
    result = publication_repo.run(advance_main={"dispatches": 1, "path": CHECKED_PATH}, model_changes=answer)
    assert_snapshot_withheld(publication_repo, result, rounds=1)
    assert "model-change record does not hold" in result.stdout
    assert model_change_checks(publication_repo)


def test_skipping_the_model_change_check_is_detected(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(advance_main={"dispatches": 1, "path": CHECKED_PATH}, model_changes="fails",
                                  mutation="checked_inputs_unchecked")
    assert_snapshot_accepted(publication_repo, result)
    with pytest.raises(AssertionError):
        assert_snapshot_withheld(publication_repo, result, rounds=1)


@pytest.mark.parametrize("answer", ["passes", "fails"])
def test_a_carry_before_the_first_ci_run_is_checked_too(publication_repo: PublicationRepo, answer: str) -> None:
    result = publication_repo.run(premove=CHECKED_PATH, model_changes=answer)
    assert len(model_change_checks(publication_repo)) == 1
    if answer == "passes":
        assert_snapshot_published(publication_repo, result)
    else:
        assert_snapshot_withheld(publication_repo, result, rounds=0)


def test_a_checked_change_never_excuses_an_input_change(publication_repo: PublicationRepo) -> None:
    states = [("in_progress", None)] * 20 + [("completed", "success")]
    result = publication_repo.run(advance_main={"dispatches": 1, "path": CHECKED_PATH}, run_states=states,
                                  poll_move=(6, "src/trusted_router/money.py"))
    assert_snapshot_withheld(publication_repo, result, rounds=1)
    assert len(cancels(publication_repo)) == 1
    assert not model_change_checks(publication_repo)


def test_every_raced_acceptance_is_checked_on_its_own_main(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(advance_main={"dispatches": 1, "path": CHECKED_PATH},
                                  protection_rejects=1, protection_moves_main=True)
    assert_snapshot_accepted(publication_repo, result, main_pushes=2, posts=10)
    assert len(model_change_checks(publication_repo)) == 2


def test_snapshot_is_recomputed_without_the_checked_input_list(publication_repo: PublicationRepo) -> None:
    result = publication_repo.run(premove="docs/unrelated.md", checked=False)
    assert_snapshot_withheld(publication_repo, result, rounds=0)
    assert "refresh input list unavailable" in result.stdout


# --- Starting from main's head (2026-12-08, run 48158063510) ---


@pytest.mark.parametrize("mutation", [None, "base_is_the_dispatch_sha"])
def test_main_is_compared_with_the_commit_the_refresh_ran_on(
    publication_repo: PublicationRepo, mutation: str | None,
) -> None:
    # The run was created on `created`; another run's snapshot then landed,
    # and the job started from it.
    repo = publication_repo
    created = repo.base
    data = "src/trusted_router/data/provider_models/fixture.json"
    (repo.clone / data).write_text('{"other": "run"}\n')
    repo.git("add", data)
    repo.git("commit", "-qm", "Another run's snapshot")
    repo.git("push", "-q", "origin", "main")
    repo.base = repo.git("rev-parse", "HEAD")
    (repo.root / "events.jsonl").write_text("")
    repo.env["GITHUB_SHA"] = created
    result = repo.run(advance_main={"dispatches": 1, "path": "docs/unrelated.md"}, mutation=mutation)
    if mutation is None:
        assert_snapshot_accepted(repo, result)
    else:
        # Main moved, as that rule sees it, before the job even began.
        repo.moved = repo.base
        assert_snapshot_withheld(repo, result, rounds=0)
        assert data in result.stdout


def test_the_job_starts_from_mains_head_before_anything_reads_the_tree() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/refresh-prices.yml").read_text())
    names = [step.get("name") or step["uses"].split("@")[0] for step in workflow["jobs"]["refresh"]["steps"]]
    assert names[:4] == ["Record when the refresh began", "actions/checkout", "Start from main's head",
                         "Set up Python"]


@pytest.mark.parametrize("case, moves", [
    ("advanced", True),
    ("unmoved", False),
    ("workflow_changed", False),
    ("rewound", False),
    ("other_ref", False),
    ("fetch_fails", False),
])
def test_start_from_mains_head(publication_repo: PublicationRepo, case: str, moves: bool) -> None:
    repo = publication_repo
    origin, created = repo.root / "origin.git", repo.base
    peer = repo.root / "peer"
    repo.git("clone", "-q", str(origin), str(peer))
    head = created
    if case == "rewound":
        repo.git("push", "-q", "--force", "origin", f"{repo.previous}:main", cwd=peer)
    elif case != "unmoved":
        path = ".github/workflows/refresh-prices.yml" if case == "workflow_changed" else "docs/unrelated.md"
        (peer / path).parent.mkdir(parents=True, exist_ok=True)
        repo.peer_commit(peer, path)
        head = repo.git("rev-parse", "HEAD", cwd=peer)
        assert head != created
    if case == "fetch_fails":
        repo.git("remote", "set-url", "origin", str(repo.root / "missing.git"))
    env = {**repo.env, "GITHUB_REF": "refs/heads/other" if case == "other_ref" else "refs/heads/main"}
    script = repo.root / "start.sh"
    script.write_text(job_scripts()["Start from main's head"])
    result = subprocess.run(  # noqa: S603 -- the workflow's own step, local git only
        [str(repo.root / "bin/bash"), "--noprofile", "--norc", str(script)],
        cwd=repo.clone, env=env, capture_output=True, text=True, timeout=HANG)
    assert result.returncode == 0, result.stdout + result.stderr
    assert repo.git("rev-parse", "HEAD") == (head if moves else created)
    assert repo.git("status", "--porcelain") == ""


@pytest.mark.parametrize("path, carried", [
    ("docs/unrelated.md", True),
    (CHECKED_PATH, False),
    ("src/trusted_router/storage.py", False),
])
def test_while_a_quarantine_is_in_force_only_untestable_paths_are_carried_over(
    publication_repo: PublicationRepo, path: str, carried: bool,
) -> None:
    result = publication_repo.run(advance_main={"dispatches": 1, "path": path}, quarantined=True)
    assert not model_change_checks(publication_repo)
    if carried:
        assert_snapshot_accepted(publication_repo, result)
    else:
        assert_snapshot_withheld(publication_repo, result, rounds=1)
        assert "main gained changes to refresh inputs:" in result.stdout


@pytest.mark.parametrize("outcome", ["passes", "fails", "timeout"])
def test_recovered_providers_require_replay_before_carry(
    publication_repo: PublicationRepo, outcome: str,
) -> None:
    repo = publication_repo
    result = repo.run(advance_main={"dispatches": 1, "path": "tests/test_token_exchange_not_found.py"},
                      lifted=True, model_changes=outcome, run_states=SLOW_RUN)
    moved = (repo.root / "main-moved").read_text().strip()
    assert moved != repo.base
    checks = model_change_checks(repo)
    assert checks and checks[0][-1] == str(repo.root / "refresh-lifts.json")
    assert not cancels(repo)
    if outcome == "passes":
        assert_snapshot_accepted(repo, result)
        assert_carried_onto(repo, moved)
        assert repo.events.index(checks[0]) < next(
            i for i, event in enumerate(repo.events) if event[:2] == ["gh", "api"])
    else:
        assert_snapshot_withheld(repo, result, rounds=1)
        assert "quarantine lift failed verification" in result.stdout
