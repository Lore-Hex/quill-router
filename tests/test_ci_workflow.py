from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_postgres_service_uses_digest_pinned_official_public_mirror() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    postgres = jobs["test"]["services"]["postgres"]
    assert postgres["image"] == (
        "mirror.gcr.io/library/postgres:17@sha256:"
        "2d2b8998d31037bf721cfdf764d76ba74171b4fab3431b7f72c27c56ddbdf9e3"
    )
    assert "5432:5432" in postgres["ports"]
    assert "pg_isready" in postgres["options"]
    assert "continue-on-error" not in jobs["test"]


# test-post-cutover's shards, which the scope job counts: all of them for the
# whole suite, as many as its weight needs for the test files a change reaches.
POST_CUTOVER_MATRIX = "${{ fromJSON(needs.scope.outputs.post_cutover_shards) }}"
# A job's own number of shards, whatever its matrix came from.
JOB_TOTAL = "${{ strategy.job-total }}"


def job_env(job: dict) -> str:
    return str(job["env"]["TEST_SHARDS"])


def test_ci_shard_matrices_cover_every_partition_with_bounded_jobs() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    job = jobs["test"]
    count = int(job["env"]["TEST_SHARDS"])
    assert job["strategy"]["matrix"]["shard"] == list(range(1, count + 1))
    post = jobs["test-post-cutover"]
    # The count each shard divides by is the matrix's own, so the two agree.
    assert post["strategy"]["matrix"] == {"shard": POST_CUTOVER_MATRIX}
    assert post["env"]["TEST_SHARDS"] == JOB_TOTAL
    assert jobs["scope"]["outputs"]["post_cutover_shards"] == "${{ steps.scope.outputs.post_cutover_shards }}"
    # Matrices of whole numbers from 1, each divided by its own length.
    for name in ("browser", "browser-post-cutover"):
        shards = jobs[name]["strategy"]["matrix"]["shard"]
        assert shards == list(range(1, len(shards) + 1)), name
        command = "\n".join(step.get("run", "") for step in jobs[name]["steps"])
        assert command.count(f"${{{{ matrix.shard }}}}/{JOB_TOTAL}") == 1, name
        assert jobs[name]["strategy"]["fail-fast"] is False
        # What no shard divides runs in one of them.
        scripts = [step for step in jobs[name]["steps"] if "node --test" in step.get("run", "")]
        assert [step["if"] for step in scripts] == ["${{ matrix.shard == 1 }}"], name
    from scripts.ci.commit_scope import HEAVY_SHARDS

    heavy = jobs["test-heavy"]
    assert heavy["strategy"]["matrix"]["shard"] == list(range(1, HEAVY_SHARDS + 1))
    assert heavy["env"]["TEST_SHARDS"] == str(HEAVY_SHARDS)
    for job in (jobs["test"], post, heavy):
        assert job["timeout-minutes"] == 35
        assert job["strategy"]["fail-fast"] is False
        assert "continue-on-error" not in job
    assert jobs["coverage"]["needs"] == ["test", "test-heavy", "scope"]
    # The floor counts exactly the shards each matrix makes.
    assert jobs["coverage"]["env"] == {"TEST_SHARDS": job_env(jobs["test"]), "HEAVY_SHARDS": str(HEAVY_SHARDS)}


# A checkout that crawls gives up, and the step after it takes what is missing,
# however long that needs.
CRAWLS = {"GIT_HTTP_LOW_SPEED_LIMIT": "500000", "GIT_HTTP_LOW_SPEED_TIME": "30"}
CHECKOUT = {"uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "id": "checkout",
            "continue-on-error": True, "env": CRAWLS}
CHECKOUT_AGAIN = {"uses": CHECKOUT["uses"], "if": "steps.checkout.outcome == 'failure'"}


def after_checkout(job: dict[str, Any]) -> list[dict[str, Any]]:
    """A job's steps but for the checkout it begins with, two steps, and that
    of the enclave's source, two more."""
    assert job["steps"][:2] == [CHECKOUT, CHECKOUT_AGAIN]
    rest = job["steps"][2:]
    others = [at for at, step in enumerate(rest) if step.get("uses", "").startswith("actions/checkout@")]
    if others:
        first, again = others
        assert again == first + 1
        source = {key: rest[first][key] for key in ("uses", "with")}
        assert source["with"]["path"] == ".security/quill-cloud-proxy"
        assert rest[first] == {**source, "name": rest[first]["name"], "id": "enclave-source",
                               "continue-on-error": True, "env": CRAWLS}
        assert rest[again] == {**source, "name": rest[again]["name"],
                               "if": "steps.enclave-source.outcome == 'failure'"}
        del rest[first:again + 1]
    return rest


@pytest.mark.parametrize("workflow, jobs_with_source", [
    ("ci.yml", {"test", "test-post-cutover"}), ("post-cutover-daily.yml", {"test-post-cutover"})])
def test_no_job_fails_or_waits_for_minutes_because_a_checkout_crawls(
    workflow: str, jobs_with_source: set[str],
) -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    checked_out = {name: job for name, job in jobs.items() if "actions/checkout@" in json.dumps(job)}
    # One job only asks GitHub for another run's result.
    assert set(jobs) - set(checked_out) == ({"base-ci"} & set(jobs))
    assert {name for name, job in checked_out.items()
            if len(after_checkout(job)) < len(job["steps"]) - 2} == jobs_with_source


@pytest.mark.parametrize("workflow", ["ci.yml", "post-cutover-daily.yml"])
def test_the_suites_jobs_take_this_repositorys_actions_from_their_checkout(workflow: str) -> None:
    # For `Lore-Hex/quill-router/.github/actions/...@<commit>` a runner downloads
    # the whole repository, 137 MB, before the job's first step. With 200 jobs a
    # run, one of them met a slow transfer: two timeouts of 100 seconds.
    # tests/test_workflow_action_policy.py says what must come before.
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    used = [step.get("uses", "") for job in jobs.values() for step in job.get("steps", [])]
    assert not [action for action in used if action.startswith("Lore-Hex/quill-router/")]
    assert "./.github/actions/setup-uv" in used


def test_the_post_cutover_suite_runs_the_selected_tests_from_the_environment() -> None:
    # The list reaches the command through the environment, never through an
    # expression in the script, and commit_scope.py lists only safe paths.
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    post = jobs["test-post-cutover"]
    assert post["env"]["POST_CUTOVER_TESTS"] == "${{ needs.scope.outputs.post_cutover_tests }}"
    step = next(step for step in post["steps"] if "uv run pytest" in step.get("run", ""))
    assert step["run"].endswith("--clean-durations ${SHARD_FILES}")
    choose = next(step for step in post["steps"] if "SHARD_FILES=" in step.get("run", ""))
    assert "--weights .test_durations-post-cutover ${POST_CUTOVER_TESTS})" in choose["run"]
    assert "outputs.post_cutover_tests" not in json.dumps(post["steps"])
    assert jobs["scope"]["outputs"]["post_cutover_tests"] == "${{ steps.scope.outputs.post_cutover_tests }}"


def test_ci_runs_python_suite_once_with_coverage() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    # Still one full coverage pass, sharded, and split between the `test`
    # shards and the heavy lane, which run disjoint files (each test once:
    # test_the_heavy_lane_and_the_shards_partition_the_suite). The focused P5
    # pass checks live-object budgets that cannot safely collect in a
    # mixed-suite worker.
    assert "-n 4 --dist loadgroup" in workflow
    assert "--cov=trusted_router" in workflow
    jobs = yaml.safe_load(workflow)["jobs"]
    full_commands = {name: "\n".join(step.get("run", "") for step in job.get("steps", []))
                     for name, job in jobs.items() if name != "spanner-emulator"}
    assert {name for name, text in full_commands.items() if "--cov=trusted_router" in text} == {"test", "test-heavy"}
    assert all(text.count("--cov=trusted_router") <= 1 for text in full_commands.values())
    assert workflow.count("--cov=trusted_router") == 3

    # The shards collect coverage with NO threshold: each sees only its own
    # slice, so a per-shard floor would fail on a suite that covers far more.
    # The floor moved to the `coverage` job and must still be enforced exactly
    # once -- dropping it entirely would leave every assertion here passing.
    # Comment lines stripped first: the workflow EXPLAINS why a per-shard
    # --cov-fail-under would be wrong, and matching that prose would make this
    # assertion fail on the documentation rather than on the command.
    commands = "\n".join(
        line for line in workflow.splitlines() if not line.lstrip().startswith("#")
    )
    assert "--cov-fail-under=70" not in commands
    assert commands.count("--fail-under=70") == 1
    assert "coverage combine" in workflow

    # --dist loadgroup is load-bearing: the conformance backends are
    # xdist_group-marked because the Spanner PG emulator rejects concurrent
    # DDL. Sharding is safe only because each matrix job gets its own service
    # containers.
    for name in ("test", "test-heavy", "test-post-cutover"):
        assert "scripts/ci/shard_files.py --shard" in full_commands[name], name


def test_coverage_measures_lines_through_sys_monitoring() -> None:
    # Coverage measures lines through sys.monitoring, set once in
    # pyproject.toml's [tool.coverage.run]. Before Python 3.14 that core
    # cannot measure branches. Asked to (branch = true, or --cov-branch on a
    # command), coverage falls back to its C tracer with only a warning,
    # bringing back about three times the plain suite's cost. timid, an
    # environment COVERAGE_CORE or COVERAGE_RCFILE, or another --cov-config
    # would also displace the setting.
    run = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["coverage"]["run"]
    assert run["core"] == "sysmon"
    assert "timid" not in run
    version = tuple(int(part) for part in (ROOT / ".python-version").read_text().strip().split(".")[:2])
    if version < (3, 14):
        assert run["branch"] is False
    opts = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"].get("addopts", [])
    # TOML allows addopts as one string or a list.
    addopts = opts if isinstance(opts, str) else " ".join(opts)
    for token in ("--cov-branch", "--cov-config"):
        assert token not in addopts, f"pytest addopts name {token}"
    workflows = sorted([*(ROOT / ".github/workflows").glob("*.yml"), *(ROOT / ".github/workflows").glob("*.yaml")])
    for path in workflows:
        text = path.read_text()
        for token in ("--cov-branch", "--cov-config", "COVERAGE_CORE", "COVERAGE_RCFILE"):
            assert token not in text, f"{path.name} names {token}"


def test_coverage_from_the_repository_root_resolves_to_sys_monitoring(monkeypatch) -> None:
    # coverage.py reads the first configuration it finds: COVERAGE_RCFILE or
    # .coveragerc, then .coveragerc.toml, setup.cfg, tox.ini and pyproject.toml.
    # A file ahead of pyproject.toml, even one with only a [report] section,
    # replaces all of pyproject's settings without a warning, and the run
    # falls back to the C tracer. So ask coverage itself what a run started
    # from the root would use.
    import coverage

    for name in ("COVERAGE_CORE", "COVERAGE_RCFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(ROOT)
    cov = coverage.Coverage()
    # The file whose settings coverage used: a setup.cfg or tox.ini without a
    # coverage section is read but not used, and is no displacement.
    assert os.path.realpath(cov.config.config_file) == os.path.realpath(ROOT / "pyproject.toml")
    assert cov.get_option("run:core") == "sysmon"
    assert cov.get_option("run:timid") is False
    version = tuple(int(part) for part in (ROOT / ".python-version").read_text().strip().split(".")[:2])
    if version < (3, 14):
        assert cov.get_option("run:branch") is False


def test_ci_shards_record_durations_using_existing_split_weights() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    path = "durations-${{ matrix.shard }}.json"
    # The heavy lane divides by the same weights as the shards and uploads
    # under durations-default-*, the default profile merge_shard_durations.py
    # reads (its shards and theirs run disjoint tests).
    for job_name, clock, artifact in (("test", "default", "default"), ("test-post-cutover", "post-cutover", "post-cutover"),
                                      ("test-heavy", "default", "default-heavy")):
        steps = jobs[job_name]["steps"]
        test_index = next(i for i, step in enumerate(steps)
                          if "uv run pytest" in step.get("run", ""))
        profile = ".test_durations" if clock == "default" else ".test_durations-post-cutover"
        assert steps[test_index - 1]["run"] == f"cp {profile} {path}"
        command = steps[test_index]["run"]
        assert f"--store-durations --durations-path={path} --clean-durations" in command
        # pytest-split would divide a shard's files a second time.
        assert "--splits" not in command and "--group" not in command
        choose = steps[test_index - 2]["run"]
        assert choose.startswith("set -euo pipefail\n")
        assert ("files=$(python3 scripts/ci/shard_files.py --shard ${{ matrix.shard }}/${{ env.TEST_SHARDS }}"
                f" --weights {profile} ") in choose
        assert choose.endswith('echo "SHARD_FILES=${files}" >> "$GITHUB_ENV"\n')
        assert command.split()[-1] == "${SHARD_FILES}"
        upload = next(step for step in steps
                      if step.get("with", {}).get("name")
                      == f"durations-{artifact}-${{{{ matrix.shard }}}}")
        assert steps.index(upload) > test_index
        assert upload["if"] == "always()"
        assert upload["uses"] == "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"
        assert upload["with"]["path"] == path
        assert upload["with"]["retention-days"] == 7
        if job_name in ("test", "test-heavy"):
            # The weights are advisory. An artifact-service timeout on this
            # upload must not fail the shard or skip the coverage stash that
            # follows it (a skipped stash fails the coverage job and so the
            # release, though every test passed). Bounded, like the failure
            # record's upload.
            assert upload["continue-on-error"] is True
            assert upload["timeout-minutes"] == 5
            stash = next(i for i, step in enumerate(steps) if step.get("name") == "Stash this shard's coverage")
            assert stash > steps.index(upload)
        else:
            # test-post-cutover is mirrored by the on-demand workflow, whose
            # jobs carry no continue-on-error at all (see the mirror test).
            assert "continue-on-error" not in upload


def test_default_oracle_uses_its_own_weights() -> None:
    from scripts.ci.commit_scope import ORACLE_INPUTS

    job = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["proof-oracle"]
    steps = job["steps"]
    index = next(i for i, step in enumerate(steps) if "uv run pytest" in step.get("run", ""))
    path = "durations-${{ matrix.shard }}.json"
    assert steps[index - 1]["run"] == f"cp .test_durations-oracle {path}"
    # The planner reads the committed weights, and every shard of its plan is a job.
    count = len(job["strategy"]["matrix"]["shard"])
    choose = steps[index - 2]["run"].splitlines()
    assert choose[0] == "set -euo pipefail" and choose[2] == 'echo "SHARD_FILES=${files}" >> "$GITHUB_ENV"'
    assert choose[1].startswith("files=$(python3 scripts/ci/shard_files.py --shard ${{ matrix.shard }}/"
                                f"{count} --weights .test_durations-oracle tests/")
    assert ".test_durations-oracle" in ORACLE_INPUTS
    assert f"--durations-path={path}" in steps[index]["run"]


def test_the_heavy_lane_and_the_shards_partition_the_suite() -> None:
    # Every test of the default suite runs once at the default clock: the
    # shards leave out exactly the files the heavy lane runs, both lists read
    # from commit_scope.HEAVY_TESTS when the job runs, with the same markers,
    # workers, grouping, weights and coverage. tests/test_shard_files.py holds
    # that each job's shards divide its files and tests.

    from scripts.ci.commit_scope import (
        DATA_ONLY_CONDITION,
        HEAVY_SHARDS,
        PATH_SCOPED_JOBS,
        path_condition,
    )

    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    test, heavy = jobs["test"], jobs["test-heavy"]

    def suite(job: dict) -> list[str]:
        return shlex.split(next(step["run"] for step in job["steps"] if "uv run pytest" in step.get("run", "")))

    def chosen(job: dict) -> list[str]:
        return next(step["run"] for step in job["steps"] if "SHARD_FILES=" in step.get("run", "")).splitlines()

    # set -e: a failed listing fails the step instead of passing nothing.
    planner = ("files=$(python3 scripts/ci/shard_files.py --shard ${{ matrix.shard }}/${{ env.TEST_SHARDS }}"
               " --weights .test_durations")
    export = 'echo "SHARD_FILES=${files}" >> "$GITHUB_ENV"'
    assert chosen(test) == ["set -euo pipefail", f"{planner} --without-heavy)", export]
    assert chosen(heavy) == ["set -euo pipefail", "lane=$(python3 scripts/ci/commit_scope.py heavy-tests --files)",
                             f"{planner} ${{lane}})", export]
    shards, lane = suite(test), suite(heavy)
    for args in (shards, lane):
        assert args[-1] == "${SHARD_FILES}" and args.count("${SHARD_FILES}") == 1
        assert not any("tests/" in arg or "--ignore" in arg or "--deselect" in arg for arg in args)
    common = ["uv", "run", "pytest", "-q", "-n", "4", "--dist", "loadgroup",
              "-m", "not provider_health and not proof_oracle"]
    assert shards[:len(common)] == common and lane[:len(common)] == common
    for args in (shards, lane):
        assert "--cov=trusted_router" in args and "--cov-report=" in args
        assert not any(arg.startswith("--cov-fail-under") for arg in args)
    assert heavy["needs"] == "scope"
    assert heavy["if"] == f"{DATA_ONLY_CONDITION} && {path_condition(PATH_SCOPED_JOBS['test-heavy'])}"
    assert heavy["env"] == {"TEST_SHARDS": str(HEAVY_SHARDS)}
    # No databases or enclave source: none of the lane's files reads them.
    assert "services" not in heavy
    assert not any("quill-cloud-proxy" in json.dumps(step) for step in heavy["steps"])
    # The same checkout as the shards (a test that needs history skips alike).
    assert next(s for s in heavy["steps"] if "checkout" in s.get("uses", "")) == next(
        s for s in test["steps"] if "checkout" in s.get("uses", ""))
    uploads = {step["with"]["name"]: step for step in heavy["steps"] if "upload-artifact" in step.get("uses", "")}
    assert set(uploads) == {"durations-default-heavy-${{ matrix.shard }}", "coverage-heavy-${{ matrix.shard }}",
                            "test-failures-heavy-${{ matrix.shard }}"}
    # Its failure record, as the shards upload theirs: after the tests,
    # whatever their outcome, bounded, unable to fail the job, and named so
    # testmap.py's compare counts it against the lane's own result.
    from scripts.ci.testmap import HEAVY_FAILURES

    failures = uploads["test-failures-heavy-${{ matrix.shard }}"]
    shard_upload = next(s for s in test["steps"] if s.get("with", {}).get("name") == "test-failures-${{ matrix.shard }}")
    assert {k: v for k, v in failures.items() if k != "with"} == {k: v for k, v in shard_upload.items() if k != "with"}
    assert {**failures["with"], "name": None} == {**shard_upload["with"], "name": None}
    assert failures["with"]["name"].startswith(HEAVY_FAILURES)
    tests_step = next(s for s in heavy["steps"] if "uv run pytest" in s.get("run", ""))
    assert heavy["steps"].index(failures) > heavy["steps"].index(tests_step)
    assert uploads["coverage-heavy-${{ matrix.shard }}"]["with"]["path"] == "coverage-heavy-${{ matrix.shard }}.dat"
    assert any(step.get("run") == "mv .coverage coverage-heavy-${{ matrix.shard }}.dat" for step in heavy["steps"])
    # The coverage job downloads every coverage-* artifact, the lane's among them.
    download = next(s for s in jobs["coverage"]["steps"] if "download-artifact" in s.get("uses", ""))
    assert download["with"] == {"pattern": "coverage-*", "path": "shards"}


def test_the_heavy_tests_command_lists_the_lane(monkeypatch, capsys, tmp_path) -> None:
    from scripts.ci.commit_scope import HEAVY_TESTS, is_test_file, main

    assert list(HEAVY_TESTS) == sorted(set(HEAVY_TESTS))
    assert all(is_test_file(path) and (ROOT / path).is_file() for path in HEAVY_TESTS)
    monkeypatch.chdir(ROOT)
    assert main(["heavy-tests", "--files"]) == 0
    assert capsys.readouterr().out == " ".join(HEAVY_TESTS) + "\n"
    # Nothing to run is an error: no file arguments would run the whole suite.
    monkeypatch.chdir(tmp_path)
    assert main(["heavy-tests", "--files"]) == 1
    assert "none of commit_scope.HEAVY_TESTS exists" in capsys.readouterr().err


def test_ci_runs_the_suite_again_past_every_scheduled_cutover() -> None:
    """The second full-suite pass: same tests, different clock.

    provider_lifecycle schedules effective-dated retirements, so a test written
    on the near side of one goes red at the announced minute on a pull request
    that did not touch it (CI run 31980690855, Wafer, 2026-08-17 00:00 UTC).
    The post-cutover job moves that failure onto the pull request that writes
    the test. It earns its runtime only if it actually moves the clock, so the
    override has to be there.
    """
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(workflow)["jobs"]
    # The native emulator, fault, proof-oracle and live-catalog jobs run focused tests. Keep
    # the duplicate-full-pass guard for other jobs, including future additions,
    # and verify the focused exceptions separately below.
    commands = "\n".join(
        step.get("run", "")
        for name, job in jobs.items() if name not in {"spanner-emulator", "proof-oracle", "fastpath-faults", "live-catalog"}
        for step in job.get("steps", [])
    )

    # The default clock in two jobs that partition the suite (the `test`
    # shards and the heavy lane), the post-cutover clock in one.
    assert commands.count("uv run pytest") == 3
    for name in ("test", "test-heavy", "test-post-cutover"):
        assert sum(step.get("run", "").count("uv run pytest") for step in jobs[name]["steps"]) == 1
    cutover = "\n".join(step.get("run", "") for step in jobs["test-post-cutover"]["steps"])
    assert "TR_LIFECYCLE_CLOCK_OVERRIDE=" in cutover
    # Derived from _RETIREMENTS at run time, never a hard-coded date that would
    # silently stop being in the future.
    assert "latest_scheduled_cutover" in cutover


def test_native_spanner_job_runs_both_focused_server_gates() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    job = jobs["spanner-emulator"]
    assert job["timeout-minutes"] == 40
    assert job["env"]["TR_CONFORMANCE_EMULATOR_SCHEMA"] == "1"
    assert job["env"]["SPANNER_EMULATOR_HOST"] == "127.0.0.1:9010"
    assert job["services"]["spanner"]["image"] == "gcr.io/cloud-spanner-emulator/emulator@sha256:c6f3402f2599684f295a0fdefb6fbbbfb18a0e43e309ff5456ccb452a4570a79"
    assert "bigtable" not in job["services"]
    steps = [step for step in job["steps"] if "uv run pytest" in step.get("run", "")]
    assert len(steps) == 3
    parts = job["strategy"]["matrix"]["part"]
    shards = [part for part in parts if part.startswith("conformance-")]
    # Each part runs exactly one of the three, and no part runs none.
    assert job["strategy"] == {"fail-fast": False, "matrix": {"part": [*shards, "acceptance", "budgets"]}}
    assert shards == [f"conformance-{n}" for n in range(1, int(job["env"]["CONFORMANCE_SHARDS"]) + 1)]
    assert [step["if"] for step in steps] == [
        "startsWith(matrix.part, 'conformance-')", "matrix.part == 'acceptance'", "matrix.part == 'budgets'"]
    assert "-k spanner-emulator" in steps[0]["run"] and steps[0]["run"].split()[-1] == "${SHARD_FILES}"
    choose = next(step for step in job["steps"] if "SHARD_FILES=" in step.get("run", ""))
    assert choose["if"] == steps[0]["if"] and choose["run"].startswith("set -euo pipefail\n")
    # Every conformance file but the two fastpath-faults runs.
    assert ("files=$(python3 scripts/ci/shard_files.py --shard \"${PART#conformance-}/${CONFORMANCE_SHARDS}\""
            " --weights .test_durations-emulator --under tests/conformance"
            " --except tests/conformance/test_fastpath_faults_native.py"
            " --except tests/conformance/test_fastpath_corpus_native.py)") in choose["run"]
    assert job["env"]["PART"] == "${{ matrix.part }}"
    assert "tests/conformance/test_spanner_schema.py" in steps[1]["run"]
    assert "tests/conformance/test_spanner_sql_acceptance.py" in steps[1]["run"]
    assert "tests/conformance/test_spanner_schema_audit.py" in steps[1]["run"]
    assert "continue-on-error" not in job
    # Only the weights' upload may fail without failing its shard.
    assert [step["name"] for step in after_checkout(job) if "continue-on-error" in step] == ["Upload this shard's durations"]


def test_the_fault_tests_run_in_a_job_that_has_go_and_nowhere_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tests/conformance/test_fastpath_faults_native.py builds two fast path
    nodes, so it runs where Go is set up, with the emulator the conformance
    job has, and that job leaves it out. A test of it that skipped or dropped
    a matrix variant would have run nowhere, so the job checks the exact case
    names."""
    import contextlib
    import io
    import xml.etree.ElementTree as ET

    from scripts.ci import commit_scope
    from tests.conformance import fastpath_nodes, test_fastpath_corpus_native

    faults = "tests/conformance/test_fastpath_faults_native.py"
    corpus = "tests/conformance/test_fastpath_corpus_native.py"
    assert (ROOT / faults).is_file()
    assert (ROOT / corpus).is_file()
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    job, native, go = jobs["fastpath-faults"], jobs["spanner-emulator"], jobs["fastpath-spanner"]
    assert job["needs"] == "scope" and job["if"] == "needs.scope.outputs.data_only != 'true'"
    assert "fastpath-faults" not in commit_scope.PATH_SCOPED_JOBS
    assert "fastpath-faults" not in commit_scope.SKIPPED_ON_PUSH
    observed_only = [
        ":100644 100644 0000000 1111111 M\ttests/terminal_corpus/observed_kinds.txt",
    ]
    assert not commit_scope.classify(observed_only)
    assert commit_scope.summarize(
        {"scope": {"result": "success"}, "fastpath-faults": {"result": "skipped"}},
        "false",
        "pull_request",
    ) == ["fastpath-faults: skipped"]
    assert job["services"] == native["services"]
    assert job["env"] == {
        "GOTOOLCHAIN": "local", "SPANNER_EMULATOR_HOST": native["env"]["SPANNER_EMULATOR_HOST"],
        "TR_CONFORMANCE_EMULATOR_SCHEMA": "1", "PART": "${{ matrix.part }}"}
    assert "continue-on-error" not in job and all("continue-on-error" not in step for step in after_checkout(job))
    assert all("if" not in step for step in after_checkout(job))
    # The Go that the module's own jobs use, and its modules fetched before the
    # build, which reaches no network (tests/conformance/fastpath_nodes.py).
    set_up = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/setup-go@")]
    assert set_up == [step for step in go["steps"] if str(step.get("uses", "")).startswith("actions/setup-go@")]
    runs = [step.get("run", "") for step in job["steps"]]
    [fetch] = [i for i, step in enumerate(job["steps"]) if "go mod download" in step.get("run", "")]
    assert shlex.split(job["steps"][fetch]["run"]) == ["../scripts/ci/fetch.sh", "go", "mod", "download"]
    assert job["steps"][fetch]["working-directory"] == "fastpath"
    nodes = (ROOT / "tests/conformance/fastpath_nodes.py").read_text()
    assert 'env["GOPROXY"] = "off"' in nodes
    assert 'env["GOSUMDB"] = "off"' in nodes
    assert 'env["GOTOOLCHAIN"] = "local"' in nodes

    # Offline build and Go test settings must override inherited environment variables.
    captured_env: dict[str, str] = {}

    def fake_run(_cmd: Any, *, env: dict[str, str], **_kwargs: Any) -> Any:
        captured_env.update(env)

    with monkeypatch.context() as mp:
        mp.setenv("GOPROXY", "https://proxy.example.invalid")
        mp.setenv("GOSUMDB", "sum.example.invalid")
        mp.setenv("GOTOOLCHAIN", "auto")
        mp.setattr(fastpath_nodes.shutil, "which", lambda _name: "/usr/bin/go")
        mp.setattr(fastpath_nodes.subprocess, "run", fake_run)
        fastpath_nodes.build_serve_binary(tmp_path)
    assert captured_env["GOPROXY"] == "off"
    assert captured_env["GOSUMDB"] == "off"
    assert captured_env["GOTOOLCHAIN"] == "local"

    captured_corpus_env: dict[str, str] = {}

    def fake_corpus_run(_cmd: Any, *, env: dict[str, str], **_kwargs: Any) -> Any:
        captured_corpus_env.update(env)

    with monkeypatch.context() as mp:
        mp.setenv("GOPROXY", "https://proxy.example.invalid")
        mp.setenv("GOSUMDB", "sum.example.invalid")
        mp.setenv("GOTOOLCHAIN", "auto")
        mp.setattr(test_fastpath_corpus_native.shutil, "which", lambda _name: "/usr/bin/go")
        mp.setattr(test_fastpath_corpus_native.subprocess, "run", fake_corpus_run)
        test_fastpath_corpus_native._run_go_test("./internal/edge", "^TestSettleVectors$", vectors_path=None)
    assert captured_corpus_env["GOPROXY"] == "off"
    assert captured_corpus_env["GOSUMDB"] == "off"
    assert captured_corpus_env["GOTOOLCHAIN"] == "local"

    # Each part runs its cases by name, and then checks that they ran.
    assert job["strategy"] == {"fail-fast": False, "matrix": {"part": list(fastpath_nodes.PARTS)}}
    tests = [i for i, run in enumerate(runs) if "uv run pytest" in run]
    assert len(tests) == 1 and fetch < tests[0] == len(runs) - 2
    assert runs[tests[0]].splitlines() == [
        "set -euo pipefail",
        'cases="$(python3 -m tests.conformance.fastpath_nodes cases "${PART}")"',
        'mapfile -t cases <<<"${cases}"',
        'uv run pytest -q -rsx --durations=0 --durations-min=1 "${cases[@]}" --junitxml=fastpath-part.xml']
    assert runs[-1] == 'python3 -m tests.conformance.fastpath_nodes verify "${PART}" fastpath-part.xml'
    # The parts are every fault case and every corpus case, once.
    own = [case for part in fastpath_nodes.PARTS for case in fastpath_nodes.part_cases(part)]
    assert sorted(own) == sorted([f"{faults}::{case}" for case in fastpath_nodes.REQUIRED_FAULT_CASES]
                                 + [f"{corpus}::{case}" for case in fastpath_nodes.REQUIRED_CORPUS_CASES])
    for part in fastpath_nodes.PARTS:
        listed = subprocess.run([sys.executable, "-m", "tests.conformance.fastpath_nodes", "cases", part],  # noqa: S603
                                cwd=ROOT, capture_output=True, text=True, check=True)
        assert listed.stdout.splitlines() == fastpath_nodes.part_cases(part)

    def collect_names(args: list[str]) -> list[str]:
        collected: list[str] = []

        class _Collector:
            def pytest_collection_finish(self, session: pytest.Session) -> None:
                collected.extend(item.name for item in session.items)

        buf = io.StringIO()
        with monkeypatch.context() as mp:
            mp.chdir(ROOT)
            mp.delenv("PYTEST_ADDOPTS", raising=False)
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = pytest.main(
                    [
                        "--collect-only", "-q", "--assert=plain", f"--rootdir={ROOT}",
                        "-c", str(ROOT / "pyproject.toml"),
                        "-p", "no:cacheprovider", "-p", "no:cov", "-p", "no:xdist",
                        "-p", "no:split", "-p", "no:asyncio",
                        *args,
                    ],
                    plugins=[_Collector()],
                )
        assert rc == pytest.ExitCode.OK, buf.getvalue()
        return collected

    # The shared manifests match the exact cases pytest collects for the job.
    required = fastpath_nodes.REQUIRED_FAULT_CASES
    assert len(required) == 15 and len(set(required)) == 15
    assert collect_names([faults, "-k", "spanner-emulator"]) == list(required)

    required_corpus = fastpath_nodes.REQUIRED_CORPUS_CASES
    assert len(required_corpus) == 8 and len(set(required_corpus)) == 8
    assert collect_names([corpus]) == list(required_corpus)

    def write_junit(
        path: Path,
        names: list[str],
        *,
        classname: str,
        skip_index: int | None = None,
    ) -> Path:
        root_el = ET.Element("testsuites")
        suite = ET.SubElement(
            root_el,
            "testsuite",
            tests=str(len(names)),
            skipped="1" if skip_index is not None else "0",
            failures="0",
            errors="0",
        )
        for idx, case_name in enumerate(names):
            tc = ET.SubElement(suite, "testcase", classname=classname, name=case_name)
            if idx == skip_index:
                ET.SubElement(tc, "skipped")
        ET.ElementTree(root_el).write(path, encoding="utf-8", xml_declaration=True)
        return path

    def verify(part: str, names: list[str], *, classname: str | None = None, skip_index: int | None = None) -> list[str]:
        report = write_junit(tmp_path / "part.xml", names, classname=classname or fastpath_nodes.PARTS[part][0],
                             skip_index=skip_index)
        return fastpath_nodes.verify_part(part, report)

    for part, (_, cases) in fastpath_nodes.PARTS.items():
        assert verify(part, list(cases)) == list(cases)
        with pytest.raises(AssertionError, match="skipped"):
            verify(part, list(cases), skip_index=0)
        for wrong in (cases[:-1], [*cases, "test_extra[spanner-emulator]"], [f"{cases[0]}0", *cases[1:]],
                      [cases[1], *cases[1:]]):
            with pytest.raises(AssertionError, match="matrix mismatch"):
                verify(part, list(wrong))
        with pytest.raises(AssertionError, match="classnames"):
            verify(part, list(cases), classname="tests.conformance.another")
    with pytest.raises(AssertionError, match="matrix mismatch"):
        verify("faults-1", list(fastpath_nodes.PARTS["faults-2"][1]))

    # Every other job that could collect either file leaves it out or cannot
    # reach the native environment that its tests require.
    conformance = [run for run in (step.get("run", "") for step in native["steps"]) if "--under tests/conformance" in run]
    assert len(conformance) == 1
    assert f"--except {faults} --except {corpus})" in conformance[0]
    for name, other in jobs.items():
        if name in ("fastpath-faults", "spanner-emulator"):
            continue
        other_runs = "\n".join(step.get("run", "") for step in other.get("steps", []))
        if "uv run pytest" not in other_runs:
            continue
        other_env = other.get("env", {})
        assert "SPANNER_EMULATOR_HOST" not in other_env, name
        assert "TR_CONFORMANCE_EMULATOR_SCHEMA" not in other_env, name


def test_p5_object_budgets_run_in_a_fresh_package_only_session() -> None:

    from tests.shadow_v2_gate_cache import PACKAGE_MODULES

    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    step = next(step for step in jobs["spanner-emulator"]["steps"]
                if step.get("name") == "P5 package object budgets")
    assert shlex.split(step["run"]) == [
        "uv", "run", "pytest", "-q", "tests/test_async_settle_shadow_v2_gate*.py",
        "-m", "not proof_oracle", "-n", "2",
        "--cov=trusted_router", "--cov-report=", "--cov-fail-under=0",
    ]
    assert {path.name for path in ROOT.glob("tests/test_async_settle_shadow_v2_gate*.py")} == PACKAGE_MODULES
    assert step["if"] == "matrix.part == 'budgets'"
    assert step["timeout-minutes"] == 22
    assert "continue-on-error" not in step


def test_provider_health_is_monitored_separately_from_release_correctness() -> None:
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    monitor = (ROOT / ".github/workflows/provider-catalog-health.yml").read_text(
        encoding="utf-8",
    )
    deploy = (ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
    refresh = (ROOT / ".github/workflows/refresh-prices.yml").read_text(encoding="utf-8")
    assert ci.count('-m "not provider_health and not proof_oracle"') == 3
    # The price refresh runs no local suite: it publishes only after the exact
    # generated SHA passes ci.yml, whose shards exclude provider_health, so one
    # provider delisting a model cannot stop every other provider's prices.
    assert "uv run pytest" not in refresh
    assert "gh workflow run ci.yml" in refresh
    assert "schedule:" in monitor
    assert "workflow_dispatch:" in monitor
    assert "-m provider_health" in monitor
    # Every provider_health check, wherever it lives. One failure must not
    # cancel the other half or hide an unrelated provider failure.
    job = yaml.safe_load(monitor)["jobs"]["catalog-health"]
    assert job["timeout-minutes"] == 10
    assert job["strategy"] == {"fail-fast": False, "matrix": {"shard": [1, 2]}}
    commands = [s["run"] for s in job["steps"] if s.get("name") == "Check time-sensitive provider state"]
    assert commands == [
        "uv run pytest -q -m provider_health --splits 2 --group ${{ matrix.shard }} --durations=10"
    ]
    assert "continue-on-error" not in monitor
    assert "provider-catalog-health.yml" not in deploy
    assert "--workflow ci.yml" in deploy


# proof-oracle's clock in ci.yml: the default one only. The on-demand
# workflow runs the post-cutover clock (tests/test_async_settle_proof_oracle.py
# holds that no endpoint the oracle settles changes between the two).
ORACLE_CLOCKS = ["default"]


def test_heavy_jobs_have_no_schedule_and_the_post_cutover_clock_runs_on_demand() -> None:
    # No scheduled run: ci.yml runs each heavy job on every event whose
    # changes reach it, pushes to main included, so no job skips because of
    # the event. post-cutover-daily.yml keeps the post-cutover suite, the
    # proof oracle's post-cutover clock and the model checks available by hand.
    import copy

    from scripts.ci.commit_scope import POST_CUTOVER_SHARDS, PUSH_SKIP_CONDITION, SKIPPED_ON_PUSH

    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    ci = workflow["jobs"]
    # Only the post-cutover suite skips by event: on a push to main.
    assert PUSH_SKIP_CONDITION == "github.event_name != 'push'"
    assert {name for name, job in ci.items() if "github.event_name" in str(job.get("if", ""))} == SKIPPED_ON_PUSH
    assert all(str(ci[name]["if"]).startswith(f"{PUSH_SKIP_CONDITION} && ") for name in SKIPPED_ON_PUSH)
    assert ci["proof-oracle"]["strategy"]["matrix"]["clock"] == ORACLE_CLOCKS
    daily = yaml.safe_load((ROOT / ".github/workflows/post-cutover-daily.yml").read_text())
    # All that a job inherits from the top level is the limit on a slow git
    # transfer, the same in both.
    assert "env" not in workflow and "env" not in daily
    assert "defaults" not in workflow and "defaults" not in daily
    # PyYAML reads the key `on` as True.
    triggers = daily.get("on", daily.get(True))
    # Dispatch only: no schedule, and no push or pull_request trigger. Not
    # named CI: deploy.yml's gate (`gh run list --workflow ci.yml`), the fast
    # path release (a workflow_run of "CI") and the price refresh read
    # ci.yml's runs only.
    assert set(triggers) == {"workflow_dispatch"}
    assert daily["name"] != "CI"
    assert daily["permissions"] == {"contents": "read"}
    jobs = daily["jobs"]
    assert set(jobs) == {"test-post-cutover", "proof-oracle", "proofs"}
    def comparable(job: dict) -> dict:
        # Everything but when the job runs and the oracle's clocks. ci.yml's
        # post-cutover job takes the whole suite's values when the scope job
        # selected no test files, and the on-demand job always has them.
        job = copy.deepcopy(job)
        job.pop("if", None)
        job.pop("needs", None)
        job.get("strategy", {}).get("matrix", {}).pop("clock", None)
        whole = {POST_CUTOVER_MATRIX: list(range(1, POST_CUTOVER_SHARDS + 1)),
                 "${{ needs.scope.outputs.post_cutover_tests }}": ""}
        matrix = job.get("strategy", {}).get("matrix", {})
        if isinstance(matrix.get("shard"), str):
            matrix["shard"] = whole.get(matrix["shard"], matrix["shard"])
        for key, value in job.get("env", {}).items():
            if isinstance(value, str):
                job["env"][key] = whole.get(value, value)
        return job

    for name in jobs:
        # The same jobs (steps, env, services, runner, timeout, permissions,
        # matrix), so the on-demand run checks what a pull request's run
        # checks, and nothing can let it pass without running.
        assert comparable(jobs[name]) == comparable(ci[name]), name
        assert jobs[name]["if"] == "github.repository == 'Lore-Hex/quill-router'", name
        assert "needs" not in jobs[name], name
        # No needs context exists in the on-demand run, so nothing may read one.
        assert "needs." not in json.dumps(jobs[name]), name
        assert "continue-on-error" not in jobs[name], name
        assert all("continue-on-error" not in step for step in after_checkout(jobs[name])), name
        assert "strategy" not in jobs[name] or jobs[name]["strategy"]["fail-fast"] is False, name
    assert jobs["proof-oracle"]["strategy"]["matrix"]["clock"] == ["post-cutover"]
    assert jobs["test-post-cutover"]["env"] == {"TEST_SHARDS": JOB_TOTAL, "POST_CUTOVER_TESTS": ""}
    assert jobs["test-post-cutover"]["strategy"]["matrix"]["shard"] == list(range(1, POST_CUTOVER_SHARDS + 1))


def test_the_model_checks_run_check_sh_as_it_is() -> None:
    # The daily job is held to this one whole (above), so this pins both. A
    # run line that could not fail (`./proofs/check.sh || true`) or a
    # continue-on-error would pass every run whatever the specs say.
    job = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["proofs"]
    steps = after_checkout(job)
    # Action names without their versions, which Dependabot moves.
    assert [str(step.get("uses", "")).split("@")[0] for step in steps] == [
        "actions/setup-java", ""]
    # The parts run every configuration, mutant and self-test
    # (tests/test_proof_shards.py).
    assert steps[-1]["run"] == "./proofs/check.sh ${{ matrix.part }}"
    # Green runs took up to 26 minutes (ci.yml's comment). The required CI
    # summary needs this job, so reaching the limit holds a merge.
    assert job["timeout-minutes"] == 55
    # Nothing beside its name and command: an `if` on the step would skip it
    # and leave the job green, and a shell, env or working-directory could
    # change what the command does.
    assert set(steps[-1]) == {"name", "run"}
    assert "continue-on-error" not in job
    assert all("continue-on-error" not in step for step in steps)


def test_proof_oracle_ci_split(request, tmp_path):

    import pytest

    from tests.proof_oracle_ci import (
        check_proof_oracle_paths,
        proof_oracle_command,
        proof_oracle_files,
    )

    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    job = jobs['proof-oracle']
    command = proof_oracle_command(job)
    # Keep the entire proof command mandatory. A stuck pytest process must
    # fail before GitHub cancels the job and suppresses the refresh's retry.
    assert job['timeout-minutes'] == 45
    assert command == ['timeout', '-k', '30', '2400',
                       'uv', 'run', 'pytest', '-q', '-n', '4', '--dist', 'loadgroup',
                       '-m', 'proof_oracle', '--store-durations',
                       '--durations-path=durations-${{', 'matrix.shard', '}}.json', '--clean-durations',
                       '${SHARD_FILES}']
    assert job['runs-on'] == 'ubuntu-24.04'
    assert job['timeout-minutes'] == 45
    shards = job['strategy']['matrix']['shard']
    assert job['strategy']['matrix'] == {'clock': ORACLE_CLOCKS, 'shard': list(range(1, len(shards) + 1))}
    # The test files on its command are the roots commit_scope.py reads the
    # oracle's imports from.
    from scripts.ci.commit_scope import ORACLE_TESTS
    assert proof_oracle_files(job) == list(ORACLE_TESTS)
    assert job['strategy']['fail-fast'] is False
    assert job['permissions'] == {'contents': 'read'}
    assert 'continue-on-error' not in job
    assert any(step.get('run') == 'uv sync --frozen' for step in job['steps'])
    assert all('google-github-actions/auth' not in step.get('uses', '') for step in job['steps'])
    assert all('/.github/actions/gcp-auth@' not in step.get('uses', '') for step in job['steps'])
    assert all('continue-on-error' not in step for step in after_checkout(job))
    pin = next(step for step in job['steps'] if 'TR_LIFECYCLE_CLOCK_OVERRIDE=' in step.get('run', ''))
    existing_pin = next(step for step in jobs['test-post-cutover']['steps']
                        if 'TR_LIFECYCLE_CLOCK_OVERRIDE=' in step.get('run', ''))
    assert pin['run'] == existing_pin['run']
    assert pin['if'] == "matrix.clock == 'post-cutover'"
    for name in ('test', 'test-post-cutover'):
        commands = [shlex.split(step['run']) for step in jobs[name]['steps']
                    if 'uv run pytest' in step.get('run', '')]
        assert len(commands) == 1
        tokens = commands[0]
        assert tokens[tokens.index('-m') + 1] == 'not provider_health and not proof_oracle'
    check_proof_oracle_paths({item.path for item in request.session.items
                              if item.get_closest_marker('proof_oracle')})
    # Negative control: moving/adding a marked file cannot silently drop it.
    with pytest.raises(AssertionError, match='missing from dedicated CI job'):
        check_proof_oracle_paths({tmp_path / 'test_unrouted_oracle.py'})


def test_ci_and_production_use_the_same_python() -> None:
    # CI previously took whatever Python the runner image shipped; a 3.11 image
    # would silently skip PEP 695 cases that production (3.12) exercises.
    pinned = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    assert pinned == "3.12"
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert dockerfile.splitlines()[0] == f"FROM python:{pinned}-slim-bookworm"
    refresh = (ROOT / ".github/workflows/refresh-prices.yml").read_text(encoding="utf-8")
    assert f'python-version: "{pinned}"' in refresh

def test_every_ci_job_pins_the_ubuntu_24_04_runner_image():
    # ubuntu-latest moved to ubuntu-26.04 on 2026-10-20. On that image the bundle package's
    # tracemalloc guards measured ~7.95 MB against their 2 MB bound and the fastpath TLC model checks
    # failed, on main and on every PR; on 24.04 (system CPython 3.12.3, the interpreter the suite and
    # the local gates are calibrated on) they pass. Move the pin deliberately, re-measuring those guards.
    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    short = {"scope", "coverage", "ci"}
    dedicated = ("${{ github.repository == 'Lore-Hex/quill-router' && github.ref == 'refs/heads/main' "
                 "&& (github.event_name == 'push' || github.event_name == 'workflow_dispatch') "
                 "&& 'tr-ci-short' || 'ubuntu-24.04' }}")
    assert short <= jobs.keys()
    for name, job in jobs.items():
        assert job['runs-on'] == (dedicated if name in short else 'ubuntu-24.04'), name


def test_ci_cancels_the_run_it_supersedes_on_a_branch_but_never_on_main():
    # 2026-10-20: 60 queued runs starved every main run's coverage job for hours; the deploy gate
    # needs its commit's run to conclude, so nothing shipped. One run per branch, newest wins.
    # Main is exempt: a later docs-only push starts no deploy, and cancelling the earlier commit's
    # run would make that commit's deploy gate refuse a valid rollout (review of #1921).
    workflow = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())
    assert workflow['concurrency'] == {
        'group': "ci-${{ github.workflow }}-${{ github.ref }}-${{ github.ref == 'refs/heads/main' && github.sha || 'head' }}",
        'cancel-in-progress': "${{ github.ref != 'refs/heads/main' }}",
        'queue': "${{ github.ref == 'refs/heads/main' && 'max' || 'single' }}"}


def test_coverage_releases_cancelled_runs_without_accepting_partial_tests():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    coverage = jobs["coverage"]
    assert coverage["if"] == "${{ !cancelled() && needs.scope.outputs.data_only != 'true' }}"
    assert coverage["needs"] == ["test", "test-heavy", "scope"]
    assert "continue-on-error" not in coverage
    command = next(step["run"] for step in coverage["steps"]
                   if step.get("name") == "Combine and enforce the floor")
    assert '${{ needs.test.result }}' in command
    assert '!= "success"' in command
    assert "exit 1" in command
    assert "--fail-under=70" in command
    # The heavy lane's coverage counts when it ran; a skip (which the CI
    # summary accepts only with run_heavy=false) measures the eight alone,
    # and any other result fails the floor, as a failed shard does.
    flat = " ".join(command.split())
    assert 'case "${{ needs.test-heavy.result }}" in success) heavy="${HEAVY_SHARDS}" ;; skipped) heavy=0 ;; *)' in flat
    assert 'test "${shards}" -eq "${TEST_SHARDS}"' in command and 'test "${lane}" -eq "${heavy}"' in command
    assert "coverage-heavy-*) lane=$((lane + 1)) ;;" in command


ALWAYS_RUN_JOBS = {"scope", "lint", "production-import", "live-catalog", "ci"}


def test_data_only_commits_skip_only_the_jobs_that_read_no_catalog_data():
    # The hourly price refresh gates publication on this workflow's run of a
    # commit that touches only catalog data. On 2026-10-26 those 44-job runs
    # were among 19 queued runs while the organization's queue starved for two
    # hours. The scope job classifies the commit; a job skips only when its
    # `if` is the data-only condition, and every job that reads the data runs.
    from scripts.ci.commit_scope import (
        DATA_ONLY_CONDITION,
        PATH_SCOPED_JOBS,
        PUSH_SKIP_CONDITION,
        SKIPPED_FOR_DATA_ONLY,
        path_condition,
    )

    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    skipped = {name for name, job in jobs.items() if DATA_ONLY_CONDITION in str(job.get("if", ""))}
    assert skipped == SKIPPED_FOR_DATA_ONLY
    assert set(jobs) - skipped == ALWAYS_RUN_JOBS | {"base-ci"}
    # base-ci runs only when the data-only skips rest on a base whose own
    # push run had not concluded (test_base_ci_*).
    assert jobs["base-ci"]["needs"] == "scope"
    assert jobs["base-ci"]["if"] == "needs.scope.outputs.base_pending == 'true'"
    for name in skipped:
        needs = jobs[name]["needs"]
        assert "scope" in ([needs] if isinstance(needs, str) else needs), name
        # `!cancelled()` would let a job run after a failed scope; coverage
        # keeps it (it reports beside a red shard) and guards with the
        # condition, every other job must skip when scope fails.
        if name == "test-post-cutover":
            assert jobs[name]["if"] == (
                f"{PUSH_SKIP_CONDITION} && {DATA_ONLY_CONDITION} && {path_condition('run_post_cutover')}")
        elif name in PATH_SCOPED_JOBS:
            assert jobs[name]["if"] == f"{DATA_ONLY_CONDITION} && {path_condition(PATH_SCOPED_JOBS[name])}", name
        elif name != "coverage":
            assert jobs[name]["if"] == DATA_ONLY_CONDITION, name
    for name in ALWAYS_RUN_JOBS:
        assert "if" not in jobs[name] or name == "ci", name
    # The jobs that read the published catalog: the tests that must hold for
    # it, lint's catalog history check and the production import. The suites
    # that skip read the frozen one, and CI churns the live files before the
    # Python ones run.
    commands = {name: "\n".join(step.get("run", "") for step in job.get("steps", []))
                for name, job in jobs.items()}
    assert {name for name, text in commands.items()
            if "not provider_health and not proof_oracle" in text} == {"test", "test-post-cutover", "test-heavy"}
    assert "update_model_changes.py --check" in commands["lint"]
    assert "import trusted_router.main" in commands["production-import"]
    live = jobs["live-catalog"]
    assert live["env"] == {"TR_TEST_CATALOG": "live"} and "-m live_catalog" in commands["live-catalog"]
    for name in ("test", "test-heavy", "test-post-cutover", "proof-oracle"):
        steps = [step.get("run", "") for step in jobs[name]["steps"]]
        churn = steps.index("uv run python -m tests.frozen_catalog --churn-live")
        assert churn < min(at for at, text in enumerate(steps) if "uv run pytest" in text), name
        assert "TR_TEST_CATALOG" not in jobs[name].get("env", {}), name
    for name in ("browser", "browser-post-cutover"):
        assert "npm run test:browser" in commands[name]
        assert jobs[name]["env"] == {"TR_TEST_CATALOG": "frozen"}, name


def test_a_data_only_commit_still_reports_every_required_check():
    # main's branch protection requires these by name. With `test` skipped,
    # live-catalog's shards carry them, or a data-only pull request could
    # never merge. (The price refresh posts them itself, for a run that passed.)
    live = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["live-catalog"]
    refresh = (ROOT / ".github/workflows/refresh-prices.yml").read_text()
    assert 'for context in "lint" "test (1)" "test (2)" "test (3)" "CI"; do' in refresh
    assert live["strategy"]["matrix"]["shard"] == [1, 2, 3]
    assert live["name"] == (
        "${{ needs.scope.outputs.data_only == 'true' && 'test' || 'live-catalog' }} (${{ matrix.shard }})")


def test_the_browser_smoke_also_runs_past_every_scheduled_cutover():
    # A spec that expects the near side of a scheduled suspension fails on the
    # day it arrives (#2852): browser-post-cutover is `browser` with
    # test-post-cutover's own clock pin before the specs, and nothing else.
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    browser, post = jobs["browser"], jobs["browser-post-cutover"]
    pin = next(step for step in jobs["test-post-cutover"]["steps"]
               if "TR_LIFECYCLE_CLOCK_OVERRIDE=" in step.get("run", ""))
    assert {key: value for key, value in post.items() if key != "steps"} == \
        {key: value for key, value in browser.items() if key != "steps"}
    assert post["steps"].index(pin) < next(
        index for index, step in enumerate(post["steps"]) if "npm run test:browser" in step.get("run", "")
    )
    without_pin = [step for step in post["steps"] if step != pin]
    assert [step.get("run") or step.get("uses") for step in without_pin] == \
        [step.get("run") or step.get("uses") for step in browser["steps"]]
    assert [{k: v for k, v in step.items() if k != "name"} for step in without_pin] == \
        [{k: v for k, v in step.items() if k != "name"} for step in browser["steps"]]
    assert "browser-post-cutover" in jobs["ci"]["needs"]
    # The specs read the same pin (tests/browser/lifecycle_clock.js).
    clock = (ROOT / "tests/browser/lifecycle_clock.js").read_text()
    assert "process.env.TR_LIFECYCLE_CLOCK_OVERRIDE" in clock


def test_path_scoped_jobs_skip_only_on_their_own_flag():
    # Each heavy job that reads a known part of the tree carries one flag,
    # set by the scope job, in its `if`, and nothing else in ci.yml reads a
    # flag. summarize() accepts a job's skip only when that flag is `false`,
    # so a job and its condition must name the same flag.
    import re

    from scripts.ci.commit_scope import PATH_FLAGS, PATH_SCOPED_JOBS

    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    jobs = yaml.safe_load(workflow)["jobs"]
    readers = {name: re.findall(r"needs\.scope\.outputs\.(run_\w+)", str(job.get("if", "")))
               for name, job in jobs.items()}
    assert {name: flags for name, flags in readers.items() if flags} == {
        name: [flag] for name, flag in PATH_SCOPED_JOBS.items()}
    # Read only in an `if` (the summary reads the flags from NEEDS).
    assert set(re.findall(r"needs\.scope\.outputs\.(run_\w+)", workflow)) == set(PATH_FLAGS)
    assert workflow.count("needs.scope.outputs.run_") == len(PATH_SCOPED_JOBS)
    assert jobs["scope"]["outputs"] == {
        "data_only": "${{ steps.scope.outputs.data_only }}",
        "base": "${{ steps.scope.outputs.base }}",
        "base_pending": "${{ steps.scope.outputs.base_pending }}",
        "post_cutover_tests": "${{ steps.scope.outputs.post_cutover_tests }}",
        "post_cutover_shards": "${{ steps.scope.outputs.post_cutover_shards }}",
        "draft": "${{ steps.scope.outputs.draft }}",
        **{flag: f"${{{{ steps.scope.outputs.{flag} }}}}" for flag in PATH_FLAGS}}
    # Run unless the flag is exactly false: a missing output runs the job.
    for name, flag in PATH_SCOPED_JOBS.items():
        assert f"needs.scope.outputs.{flag} != 'false'" in jobs[name]["if"], name


def test_the_complete_matrix_is_one_dispatch_or_one_label_away():
    # A dispatch runs every job unless it asks for scope=paths, which only
    # the price refresh's publication gate does; a pull request labeled
    # ci:full runs every job. Adding a label starts no run: with
    # cancel-in-progress, a `labeled` trigger would cancel the pull
    # request's run on any label. The scope job reads the labels through the
    # API when it runs, so a push or a re-run after labeling honours it.
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["workflow_dispatch"] == {"inputs": {"scope": {
        "description": "full runs every job; paths skips a path-scoped job none of whose inputs changed",
        "type": "choice", "options": ["full", "paths"], "default": "full"}}}
    # GitHub's default activity types, and ready_for_review: a draft skips
    # the path-scoped jobs, so marking it ready must run them.
    assert triggers["pull_request"] == {
        "branches": ["main"], "types": ["opened", "synchronize", "reopened", "ready_for_review"]}
    assert "labeled" not in json.dumps(triggers)
    scope = workflow["jobs"]["scope"]
    assert scope["env"]["DISPATCH_SCOPE"] == "${{ inputs.scope }}"
    assert scope["env"]["PR_NUMBER"] == "${{ github.event.pull_request.number }}"
    # Not the event payload's labels, which a re-run would repeat.
    assert "github.event.pull_request.labels" not in json.dumps(scope)
    script = next(step for step in scope["steps"] if step.get("id") == "scope")["run"]
    flat = " ".join(script.split())
    assert ('if [ "${EVENT_NAME}" = workflow_dispatch ] && [ "${DISPATCH_SCOPE}" != paths ]; then'
            in script)
    assert ('elif [ "${EVENT_NAME}" = pull_request ]; then '
            "# The labels as they are now") in flat
    assert ('if ! labels=$(gh api "repos/${GITHUB_REPOSITORY}/issues/${PR_NUMBER}/labels?per_page=100" '
            "\\ --jq '.[].name'); then full=\"the pull request's labels could not be read\"") in flat
    assert "elif grep -qxF 'ci:full' <<< \"${labels}\"; then" in script
    refresh = (ROOT / ".github/workflows/refresh-prices.yml").read_text()
    # The snapshot's round dispatch and an accepted snapshot's own run: both
    # on the refresh branch, both scope=paths.
    starts = [i for i in range(len(refresh)) if refresh.startswith("gh workflow run ci.yml", i)]
    assert len(starts) == 2
    expected = ["gh", "workflow", "run", "ci.yml", "--ref", '"${BRANCH}"',
                "--repo", '"${GITHUB_REPOSITORY}"', "-f", "scope=paths"]
    for start in starts:
        words = [w for w in refresh[start:].split() if w != "\\"]
        assert [w.rstrip(";") for w in words[:len(expected)]] == expected


def test_scope_classifies_the_commit_against_the_commit_it_supersedes():
    from scripts.ci.commit_scope import PATH_FLAGS

    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    scope = jobs["scope"]
    assert set(scope["outputs"]) == {"data_only", "base", "base_pending", "post_cutover_tests", "post_cutover_shards",
                                     "draft", *PATH_FLAGS}
    assert scope["permissions"] == {"contents": "read", "actions": "read", "pull-requests": "read"}
    assert "needs" not in scope
    step = next(step for step in scope["steps"] if step.get("id") == "scope")
    script = step["run"]
    assert 'push) base="${PUSH_BEFORE}" ;;' in script
    assert 'pull_request) base="${PR_BASE_SHA}" ;;' in script
    assert 'compare/main...${head}' in script and ".merge_base_commit.sha" in script
    assert scope["env"]["PUSH_BEFORE"] == "${{ github.event.before }}"
    assert scope["env"]["PR_BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    # No history is cloned: the base is fetched at depth 1 and the two trees
    # are compared. The classification is the committed script, not inline
    # shell, so tests/test_commit_scope.py can drive it.
    assert 'git fetch -q --depth=1 origin "${base}"' in script
    # --no-renames: a code file moved onto a data path must appear as the
    # deletion of its code path. --raw: modes and status reach the classifier.
    assert 'git -c core.quotePath=true diff --no-renames --raw "${base}" "${head}" > changed-paths.txt' in script
    assert 'if [ "$(python3 scripts/ci/commit_scope.py classify < changed-paths.txt)" = "true" ]' in script
    # The induction: data_only only when the base commit's own tree passed a
    # completed ci.yml run (push or dispatch; a pull_request run checks a
    # merge commit). The summary job makes that conclusion mean every job
    # that ran passed and every skip was legitimate.
    assert '"repos/${GITHUB_REPOSITORY}/actions/workflows/ci.yml/runs?head_sha=${base}&per_page=100"' in script
    validated = ('select(.status == "completed" and .conclusion == "success" and '
                 '(.event == "push" or .event == "workflow_dispatch"))')
    # The base, the parent of a commit already on main, and the ten latest.
    assert script.count(validated) == 3
    assert 'if [ "${validated:-0}" -gt 0 ]; then' in script
    # Twice: a validated base, or a dispatch whose base's own push run is
    # still running (base_pending, which base-ci then requires to succeed).
    assert script.count("data_only=true") == 2
    assert script.index("classify < changed-paths.txt") < script.index("data_only=true")
    assert script.count("base_pending=true") == 1
    assert ('[.workflow_runs[] | select(.status != "completed" and .event == "push")] | length'
            in script)
    assert 'if [ "${base_validated}" != true ] && [ "${EVENT_NAME}" = workflow_dispatch ]; then' in script
    assert script.count("data_only=false") == 1
    assert 'echo "data_only=${data_only}" >> "$GITHUB_OUTPUT"' in script
    # Every path that cannot be classified runs the complete matrix.
    for guard in ('[ -z "${base}" ]', '"0000000000000000000000000000000000000000"',
                  '[ "${base}" = "${head}" ]', "! git fetch"):
        assert guard in script, guard
    # The path-scoped jobs compare with REF: a pull request's base, or the
    # base when its own run passed, otherwise the newest of the latest
    # validated commits that is an ancestor of the base; none found, or REF
    # unfetchable, runs them all.
    assert ('if [ "${EVENT_NAME}" = pull_request ] || [ "${base_validated}" = true ] '
            '|| [ "${base_pending}" = true ]; then') in script
    assert '"repos/${GITHUB_REPOSITORY}/actions/workflows/ci.yml/runs?status=success&per_page=50"' in script
    assert '| .head_sha] | .[:10] | .[]' in script
    assert 'relation=$(gh api "repos/${GITHUB_REPOSITORY}/compare/${candidate}...${base}" --jq \'.status\' || true)' in script
    assert 'if [ "${relation}" = ahead ] || [ "${relation}" = identical ]; then' in script
    assert 'elif ! git fetch -q --depth=1 origin "${ref}"; then' in script
    assert 'python3 scripts/ci/commit_scope.py jobs --full < /dev/null | tee -a "$GITHUB_OUTPUT"' in script
    assert 'git -c core.quotePath=true diff --no-renames --raw "${ref}" "${head}" > scoped-paths.txt' in script
    # Two commands continue over a line: compare them with single spaces.
    flat = " ".join(script.split())
    # --text: a file .gitattributes marks binary still shows its lines;
    # no external diff driver or textconv rewrites them. Outside src/, all
    # of which runs the post-cutover suite whole.
    assert ("git -c core.quotePath=true diff --no-renames --no-color --text --no-ext-diff --no-textconv \\ "
            "-U0 \"${ref}\" \"${head}\" -- . ':(exclude)src' > scoped-lines.patch") in flat
    assert ('python3 scripts/ci/commit_scope.py jobs --event "${EVENT_NAME}" --lines scoped-lines.patch \\ '
            '< scoped-paths.txt | tee -a "$GITHUB_OUTPUT"') in flat
    assert "set -euo pipefail" in script


def test_summary_job_derives_the_run_conclusion_from_every_job():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    summary = jobs["ci"]
    assert summary["name"] == "CI"
    assert set(summary["needs"]) == set(jobs) - {"ci"}
    assert summary["if"] == "${{ !cancelled() }}"
    # NEEDS carries every job's result and the scope job's outputs (its
    # path-scoped flags among them).
    assert summary["env"] == {"NEEDS": "${{ toJSON(needs) }}",
                              "DATA_ONLY": "${{ needs.scope.outputs.data_only }}",
                              "EVENT_NAME": "${{ github.event_name }}"}
    assert [step["run"] for step in summary["steps"] if "run" in step] == [
        "python3 scripts/ci/commit_scope.py summarize"]
    assert "continue-on-error" not in summary


def test_data_only_paths_are_exactly_what_the_refresh_stages_minus_code_and_go_inputs():
    from scripts.ci.commit_scope import DATA_ONLY_PATHS

    workflow = yaml.safe_load((ROOT / ".github/workflows/refresh-prices.yml").read_text())
    step = next(step for step in workflow["jobs"]["refresh"]["steps"]
                if step.get("name") == "Commit, verify, and push if changed")
    script = step["run"]
    staged = script[script.index("git add \\"):script.index("if git diff --cached --quiet")]
    paths = staged.replace("\\", " ").split()[2:]
    assert len(paths) == 12
    # Parser code requires the full CI.
    excluded = {"scripts/pricing/parsers/"}
    assert excluded <= set(paths)
    # The two staged directories admit only what the refresh writes in them:
    # one manifest per provider, and what scripts/generate_provider_og.py
    # writes (one PNG per provider and its manifest).
    og = (ROOT / "scripts/generate_provider_og.py").read_text()
    assert 'OUT_DIR = STATIC_DIR / "og" / "providers"' in og
    assert 'OUT_DIR / f"{facts.slug}.png"' in og
    assert 'MANIFEST_PATH = OUT_DIR / "manifest.json"' in og
    directory_patterns = {
        "src/trusted_router/data/provider_models/": {
            "src/trusted_router/data/provider_models/*.json"},
        "src/trusted_router/static/og/providers/": {
            "src/trusted_router/static/og/providers/*.png",
            "src/trusted_router/static/og/providers/manifest.json"},
    }
    expected: set[str] = set()
    for path in paths:
        if path in excluded:
            continue
        expected |= directory_patterns[path] if path.endswith("/") else {path}
    # Both ways: a pattern the refresh does not stage (frontend/src/*.ts) and
    # a staged file the classifier forgot both fail here.
    assert set(DATA_ONLY_PATHS) == expected
    assert len(DATA_ONLY_PATHS) == len(expected)


def test_required_checks_are_named_alike_everywhere() -> None:
    # main's required checks are written down in three places: the price
    # refresh posts one status per check before it pushes to main, the security
    # audit holds them as a minimum, and ci.yml produces them. A name missing
    # from the refresh's list stops every hourly push at the protected branch.
    import importlib.util
    import itertools
    import re

    refresh = (ROOT / ".github/workflows/refresh-prices.yml").read_text()
    loops = re.findall(r'^ *for context in ((?:"[^"\n]+" ?)+); do$', refresh, flags=re.MULTILINE)
    assert len(loops) == 1
    posted = re.findall(r'"([^"]+)"', loops[0])
    assert len(posted) == len(set(posted))

    spec = importlib.util.spec_from_file_location(
        "repo_security_coverage", ROOT / "scripts/security/check_repo_security_coverage.py")
    assert spec is not None and spec.loader is not None
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    assert set(posted) == audit.PROTECTED_REPOS["quill-router"]

    # The check names ci.yml's jobs report: a job's name, plus its matrix
    # values in parentheses. An axis written as an expression (the proof
    # oracle's clock list) is not a list here, so that job's names are not
    # derived; a required check from such a job would need its own expansion.
    produced = set()
    for key, job in yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"].items():
        name = job.get("name", key)
        matrix = {axis: values for axis, values in job.get("strategy", {}).get("matrix", {}).items()
                  if axis not in ("include", "exclude")}
        if not matrix:
            produced.add(name)
            continue
        if not all(isinstance(values, list) for values in matrix.values()):
            continue
        for combination in itertools.product(*matrix.values()):
            produced.add(f"{name} ({', '.join(str(value) for value in combination)})")
    assert set(posted) <= produced
    assert "CI" in posted


def test_a_passing_tests_temporary_directory_is_not_kept() -> None:
    # The deploy script tests copy the repository once per test, so a full run
    # writes tens of gigabytes under the system temporary directory. With
    # pytest's default every directory of the last three runs stays, and
    # several sessions running the suite on one machine fill the disk.
    options = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    assert options["tmp_path_retention_policy"] == "failed"
    assert options["tmp_path_retention_count"] == 3


# The per-test footprint map and the shadow selection (scripts/ci/testmap.py,
# scripts/ci/testmap_recorder.py, .github/workflows/testmap.yml). Shadow mode:
# nothing it produces decides what runs, and nothing it does can fail a ci.yml
# job or hold a deploy.


def _steps_named(job: dict, *words: str) -> list[dict]:
    return [step for step in job["steps"] if all(w.lower() in str(step.get("name", "")).lower() for w in words)]


def _commands(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_no_ci_yml_job_runs_a_test_under_the_recorder() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    jobs = yaml.safe_load(workflow)["jobs"]
    assert "TR_TESTMAP_OUT" not in _commands(workflow)
    assert "testmap_recorder" not in workflow
    # The only map steps are the coverage job's two report-only ones on a pull request.
    assert {name: [s.get("name") for s in job["steps"] if "testmap" in json.dumps(s)]
            for name, job in jobs.items() if "testmap" in json.dumps(job.get("steps", []))} == {
        "coverage": ["Shadow test selection (report only)", "Failures outside the shadow selection (report only)"]}
    # tests/conftest.py loads the recorder under that variable only, before
    # any application import.
    conftest = (ROOT / "tests/conftest.py").read_text()
    guard = 'if os.environ.get("TR_TESTMAP_OUT"):\n    import scripts.ci.testmap_recorder'
    assert conftest.count(guard) == 1
    assert conftest.index(guard) < conftest.index("import tests.lifecycle_freeze") < conftest.index("from trusted_router")


def test_the_shadow_selection_is_report_only_and_off_the_scope_job() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    scope, coverage, test = jobs["scope"], jobs["coverage"], jobs["test"]
    # Nothing waits on it: not in scope, which every path-scoped job needs.
    assert "testmap" not in json.dumps(scope)
    shadow = _steps_named(coverage, "shadow")
    assert [s["name"] for s in shadow] == ["Shadow test selection (report only)",
                                           "Failures outside the shadow selection (report only)",
                                           "Upload the shadow test selection"]
    for step in shadow:
        assert step["if"] == "github.event_name == 'pull_request'" and step["continue-on-error"] is True
        assert step["timeout-minutes"] == 5
        assert "id" not in step
    assert "testmap.py shadow" in shadow[0]["run"] and '--base "${PR_BASE_SHA}"' in shadow[0]["run"]
    assert shadow[0]["env"]["PR_BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert shadow[1]["run"] == ("python3 scripts/ci/testmap.py compare --selection selection.json.gz"
                                " --failures test-failures")
    # The comparison reads the test shards' failure records, never their logs:
    # a red run with a missing record says "unavailable", not zero.
    # The heavy lane's records count against its own result (testmap.py
    # tells them apart by their artifacts' test-failures-heavy- names).
    assert shadow[1]["env"] == {"TEST_RESULT": "${{ needs.test.result }}",
                                "HEAVY_RESULT": "${{ needs.test-heavy.result }}"}
    collect = next(s for s in coverage["steps"] if s.get("name") == "Collect every shard's failed tests")
    assert collect["if"] == "github.event_name == 'pull_request'" and collect["continue-on-error"] is True
    assert collect["uses"] == "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093"
    assert collect["with"] == {"pattern": "test-failures-*", "path": "test-failures"}
    assert coverage["steps"].index(collect) < coverage["steps"].index(shadow[1])
    # One step of the test job uploads the failure record: after the tests,
    # whatever their outcome, bounded, and unable to fail the job.
    uploads = [s for s in test["steps"] if "test-failures" in json.dumps(s)]
    assert len(uploads) == 1
    upload = uploads[0]
    tests_step = next(s for s in test["steps"] if "uv run pytest" in s.get("run", ""))
    assert test["steps"].index(upload) > test["steps"].index(tests_step)
    assert upload["if"] == "always()" and upload["continue-on-error"] is True
    assert upload["timeout-minutes"] == 5
    assert upload["with"]["name"] == "test-failures-${{ matrix.shard }}"
    assert upload["with"]["path"] == "${{ runner.temp }}/test-failures/failures.json"
    conftest = (ROOT / "tests/conftest.py").read_text()
    assert ('if os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_TEMP"):\n'
            '    pytest_plugins = [*globals().get("pytest_plugins", []), "scripts.ci.failure_record"]') in conftest
    assert shadow[2]["with"]["name"] == "test-selection" and shadow[2]["with"]["path"] == "selection.json.gz"
    floor = next(s for s in coverage["steps"] if s.get("name") == "Combine and enforce the floor")
    assert all(coverage["steps"].index(s) < coverage["steps"].index(floor) for s in shadow)
    assert coverage["permissions"] == {"contents": "read", "actions": "read", "pull-requests": "read"}
    # What runs is unchanged: every shard, whatever the selection says.
    assert test["strategy"]["matrix"]["shard"] == list(range(1, int(test["env"]["TEST_SHARDS"]) + 1))
    from scripts.ci.commit_scope import DATA_ONLY_CONDITION

    assert test["needs"] == "scope" and test["if"] == DATA_ONLY_CONDITION


def _testmap() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/testmap.yml").read_text())


def test_the_map_has_its_own_workflow_that_nothing_gates_on() -> None:
    from scripts.ci import testmap

    workflow = _testmap()
    assert testmap.MAP_WORKFLOW == ".github/workflows/testmap.yml"
    assert workflow["name"] == "Test map" != "CI"
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "23 */3 * * *"}]
    assert workflow["concurrency"] == {"group": "testmap-${{ github.ref }}", "cancel-in-progress": False}
    assert workflow["permissions"] == {"contents": "read"}
    # No deploy gate, release script or required check can see it: they read
    # ci.yml's runs, the workflow named CI, or the required check names.
    readers = [path.relative_to(ROOT).as_posix()
               for path in [*(ROOT / ".github/workflows").glob("*.y*ml"), *(ROOT / "scripts").rglob("*.py"),
                            *(ROOT / "scripts").rglob("*.sh")]
               if "testmap.yml" in path.read_text(errors="replace") or "Test map" in path.read_text(errors="replace")]
    # ci.yml only names it where its pull request runs read the map (report only).
    assert sorted(readers) == [".github/workflows/ci.yml", ".github/workflows/testmap.yml",
                               "scripts/ci/testmap.py", "scripts/ci/testmap_recorder.py"]
    refresh = (ROOT / ".github/workflows/refresh-prices.yml").read_text()
    import re
    required = set(re.findall(r'"([^"]+)"', re.findall(r'for context in ((?:"[^"\n]+" ?)+); do', refresh)[0]))
    produced = {job.get("name", key) for key, job in workflow["jobs"].items()}
    produced |= {f"{job.get('name', key)} ({shard})" for key, job in workflow["jobs"].items()
                 for shard in job.get("strategy", {}).get("matrix", {}).get("shard", [])}
    assert not produced & required and not any(name in {"CI", "test", "lint"} for name in produced)


def test_every_map_job_and_step_is_bounded() -> None:
    for name, job in _testmap()["jobs"].items():
        assert isinstance(job["timeout-minutes"], int) and job["timeout-minutes"] <= 35, name
        for step in job["steps"]:
            assert isinstance(step.get("timeout-minutes"), int), (name, step.get("name", step.get("uses")))
    assert _testmap()["jobs"]["record"]["timeout-minutes"] == 35


def test_the_map_records_ci_yml_s_test_selection_in_eight_shards_and_merges_only_green() -> None:
    from scripts.ci import testmap

    jobs = _testmap()["jobs"]
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["test"]
    record = jobs["record"]
    assert jobs["changes"]["outputs"] == {"record": "${{ steps.decide.outputs.record }}"}
    decide = next(s for s in jobs["changes"]["steps"] if s.get("id") == "decide")
    assert "testmap.py needed" in decide["run"] and '>> "$GITHUB_OUTPUT"' not in decide["run"]
    assert 'tee -a "$GITHUB_OUTPUT"' in decide["run"]
    assert record["needs"] == "changes" and record["if"] == "needs.changes.outputs.record == 'true'"
    assert record["strategy"] == {"fail-fast": False, "matrix": {"shard": list(range(1, testmap.SHARDS + 1))}}
    # Its own shards (pytest-split's), off every pull request's path.
    assert {**record["env"], "TEST_SHARDS": ci["env"]["TEST_SHARDS"]} == ci["env"]
    assert int(record["env"]["TEST_SHARDS"]) == testmap.SHARDS
    assert {name: {k: v for k, v in service.items()} for name, service in record["services"].items()} == {
        name: {k: v for k, v in service.items()} for name, service in ci["services"].items()}
    step = next(s for s in record["steps"] if "uv run pytest" in s.get("run", ""))
    assert step["env"] == {"TR_TESTMAP_OUT": "${{ runner.temp }}/testmap-raw"}
    assert '-m "not provider_health and not proof_oracle"' in step["run"]
    assert "--splits ${{ env.TEST_SHARDS }} --group ${{ matrix.shard }}" in step["run"]
    assert "--cov" not in step["run"] and "--store-durations" not in step["run"]
    upload = next(s for s in record["steps"] if s.get("with", {}).get("name", "").startswith("testmap-fragment"))
    assert upload["with"]["name"] == "testmap-fragment-${{ matrix.shard }}"
    merge = jobs["merge"]
    assert merge["needs"] == "record" and merge["if"] == "needs.record.result == 'success'"
    command = next(s["run"] for s in merge["steps"] if "testmap.py merge" in s.get("run", ""))
    assert f"--shards {testmap.SHARDS}" in command
    for flag in ('--commit "${GITHUB_SHA}"', '--ref "${GITHUB_REF}"', '--event "${GITHUB_EVENT_NAME}"',
                 '--run-id "${GITHUB_RUN_ID}"'):
        assert flag in command
    upload = next(s for s in merge["steps"] if s.get("with", {}).get("name") == testmap.ARTIFACT)
    assert upload["with"] == {"name": testmap.ARTIFACT, "path": "testmap.json.gz", "retention-days": 14}
    assert "continue-on-error" not in json.dumps(jobs)


def test_the_heavy_check_of_each_map_is_a_job_of_its_own_after_the_upload() -> None:
    # The heavy lane's drift check: each new map of main against the lane's
    # scope at the same commit. A red check names what the scope misses and
    # leaves the map usable (testmap.py's run_problem accepts a run whose only
    # failed job is this one, after the merge job that uploads the map). On
    # main it opens or updates the heavy lane's scope issue, and a pass closes
    # it, so the drift is seen without anyone watching this workflow.
    from scripts.ci import testmap

    workflow = _testmap()
    jobs = workflow["jobs"]
    merge, check = jobs["merge"], jobs["heavy-scope"]
    assert merge["name"] == testmap.MAP_JOB and check["name"] == testmap.HEAVY_CHECK_JOB
    # Main only: a map recorded on another branch is no map the selection
    # uses, and a run that skips this job keeps its own conclusion.
    assert check["needs"] == "merge"
    assert check["if"] == "needs.merge.result == 'success' && github.ref == 'refs/heads/main'"
    assert not any("testmap.py heavy" in step.get("run", "") for step in merge["steps"])
    download = next(step for step in check["steps"] if "download-artifact" in step.get("uses", ""))
    assert download["with"] == {"name": testmap.ARTIFACT}
    # Only this job may write issues; the workflow reads contents only.
    assert workflow["permissions"] == {"contents": "read"}
    assert check["permissions"] == {"contents": "read", "issues": "write"}
    # The token reaches the two issue steps only: not the check, which runs
    # the repository's code.
    assert "env" not in check
    # actions/checkout persists the job token in git config by default, where
    # the check could read it: this checkout must not.
    checkouts = [step for step in check["steps"] if "actions/checkout" in step.get("uses", "")]
    assert len(checkouts) == 1 and checkouts[0].get("with", {}).get("persist-credentials") is False
    runs = {step["name"]: step for step in check["steps"] if "run" in step}
    assert {name for name, step in runs.items() if "GH_TOKEN" in json.dumps(step)} == {
        "Open or update the heavy lane's scope issue", "Close the heavy lane's scope issue"}
    assert all(step.get("env") in (None, {"GH_TOKEN": "${{ github.token }}"}) for step in check["steps"])
    assert list(runs) == ["The heavy lane's scope covers what its tests ran",
                          "Open or update the heavy lane's scope issue", "Close the heavy lane's scope issue"]
    the_check, opens, closes = runs.values()
    assert the_check["run"] == "python3 scripts/ci/testmap.py heavy --map testmap.json.gz --report heavy-scope.md"
    assert the_check["id"] == "check" and "if" not in the_check
    assert opens["run"] == "python3 scripts/ci/testmap.py heavy-issue --outcome failure --report heavy-scope.md"
    assert opens["if"] == "failure() && steps.check.outcome != 'success'"
    assert closes["run"] == "python3 scripts/ci/testmap.py heavy-issue --outcome success"
    assert closes["if"] == "success()"
    # Nothing else may fail a run and keep its map.
    assert set(jobs) == {"changes", "record", "merge", "heavy-scope"}


def _extract_ci_pytest_args(run_cmd: str) -> list[str] | None:
    """Extract pytest arguments from a single-command step regardless of launcher spelling."""
    import re

    tokens = shlex.split(re.sub(r"\$\{\{[^}]+\}\}", "1", run_cmd))
    if not tokens or any(tok in {"&&", "||", ";", "|"} for tok in tokens):
        return None
    i = 2 if tokens[:2] == ["uv", "run"] else 0
    if i < len(tokens) and Path(tokens[i]).name == "pytest":
        return tokens[i + 1 :]
    if i + 2 < len(tokens) and Path(tokens[i]).name.startswith("python") and tokens[i + 1 : i + 3] == ["-m", "pytest"]:
        return tokens[i + 3 :]
    return None


def _strip_ci_pytest_execution_args(expanded: list[str]) -> list[str]:
    """Strip execution-only pytest flags while preserving all test selection flags."""
    exec_val = {"-n", "--dist", "--splits", "--group", "--splitting-algorithm", "--durations-path", "--cov", "--cov-report"}
    exec_solo = {"-q", "--store-durations", "--clean-durations"}
    selection_args: list[str] = []
    it = iter(expanded)
    for tok in it:
        if tok in exec_val:
            next(it, None)
        elif tok not in exec_solo and not any(tok.startswith(f"{f}=") for f in exec_val):
            selection_args.append(tok)
    return selection_args


def _extract_ci_pytest_selection_args(workflow: dict) -> list[str]:
    """Validate mandatory CI test-job gating and return pytest selection arguments."""
    from scripts.ci import commit_scope

    triggers = workflow.get("on") or workflow.get(True)
    assert isinstance(triggers, dict)
    for event in ("push", "pull_request"):
        assert "paths" not in triggers[event] and "paths-ignore" not in triggers[event], event
    jobs = workflow["jobs"]
    test_job = jobs["test"]
    # It skips for a data-only commit alone: the suite reads a frozen catalog.
    assert test_job["if"] == commit_scope.DATA_ONLY_CONDITION
    assert "continue-on-error" not in test_job and "test" in jobs["ci"]["needs"]
    assert all("test" not in s for s in (commit_scope.SKIPPED_ON_PUSH, commit_scope.PATH_SCOPED_JOBS))

    pytest_steps = [(s, a) for s in test_job["steps"] if (a := _extract_ci_pytest_args(str(s.get("run", "")))) is not None]
    assert len(pytest_steps) == 1
    pytest_step, raw_args = pytest_steps[0]
    assert "if" not in pytest_step and "continue-on-error" not in pytest_step

    expanded = [
        arg for tok in raw_args
        # The shards together run every test file but the heavy lane's
        # (tests/test_shard_files.py), which is what these arguments select.
        for arg in ([f"--ignore={p}" for p in commit_scope.HEAVY_TESTS] if tok == "${SHARD_FILES}" else [tok])
    ]
    assert "${SHARD_FILES}" in raw_args
    return _strip_ci_pytest_execution_args(expanded)


def _extract_post_cutover_pytest_selection_args(
    workflow: dict,
    selected_tests: tuple[str, ...] = (),
) -> list[str]:
    """Validate test-post-cutover gating and return pytest selection arguments."""
    from scripts.ci import commit_scope

    jobs = workflow["jobs"]
    job = jobs["test-post-cutover"]
    assert "continue-on-error" not in job and "test-post-cutover" in jobs["ci"]["needs"]
    job_if = str(job.get("if", ""))
    assert commit_scope.PUSH_SKIP_CONDITION in job_if
    assert commit_scope.path_condition("run_post_cutover") in job_if

    pytest_steps = [(s, a) for s in job["steps"] if (a := _extract_ci_pytest_args(str(s.get("run", "")))) is not None]
    assert len(pytest_steps) == 1
    pytest_step, raw_args = pytest_steps[0]
    assert "if" not in pytest_step and "continue-on-error" not in pytest_step
    assert "${SHARD_FILES}" in raw_args

    expanded = [
        arg for tok in raw_args
        for arg in (list(selected_tests) if tok == "${SHARD_FILES}" else [tok])
    ]
    return _strip_ci_pytest_execution_args(expanded)


def _is_unconditional_disable_marker(mark: pytest.Mark) -> bool:
    """Return True for collection-time unconditional skip/skipif/xfail disable markers.

    Mirrors pytest's condition selection (keyword `condition` takes precedence over
    positional args; empty conditions are unconditional) while keeping the
    collection-only boundary by checking literal `is True` rather than evaluating
    arbitrary expressions.
    """
    if mark.name == "skip":
        return True
    if mark.name not in ("skipif", "xfail"):
        return False
    conditions = (mark.kwargs["condition"],) if "condition" in mark.kwargs else mark.args
    return not conditions or any(cond is True for cond in conditions)


def _assert_ci_job_collects_terminal_corpus(
    workflow: dict,
    *,
    job_name: str = "test",
    selected_tests: tuple[str, ...] = (),
) -> list[str]:
    """Collect every tests/test_terminal_corpus_*.py via isolated pytest.main using a CI job's selection args."""
    import contextlib
    import io
    import os

    if job_name == "test":
        selection_args = _extract_ci_pytest_selection_args(workflow)
    elif job_name == "test-post-cutover":
        selection_args = _extract_post_cutover_pytest_selection_args(workflow, selected_tests)
    else:
        raise ValueError(f"unsupported CI job for terminal corpus check: {job_name!r}")

    all_corpus_files = sorted(ROOT.glob("tests/test_terminal_corpus_*.py"))
    all_corpus_rels = {p.relative_to(ROOT).as_posix() for p in all_corpus_files}
    assert {
        "tests/test_terminal_corpus_observed.py",
        "tests/test_terminal_corpus_older.py",
        "tests/test_terminal_corpus_async_v1_answers.py",
    } <= all_corpus_rels
    if selected_tests:
        selected_set = set(selected_tests)
        expected_corpus_files = [
            p for p in all_corpus_files if p.relative_to(ROOT).as_posix() in selected_set
        ]
        assert expected_corpus_files, f"no terminal corpus files in selected_tests={selected_tests!r}"
    else:
        expected_corpus_files = all_corpus_files

    expected_rels = {p.relative_to(ROOT).as_posix() for p in expected_corpus_files}
    allowed = {p for p in expected_corpus_files} | {p.resolve() for p in expected_corpus_files}
    keep_dirs = {ROOT, ROOT.resolve(), ROOT / "tests", (ROOT / "tests").resolve()}

    pinned_nodes = tuple(
        nodeid
        for nodeid in (
            "tests/test_terminal_corpus_async_v1_answers.py::test_recorded_answers_match_real_handler",
            "tests/test_terminal_corpus_older.py::test_replay_matches_golden_digest_and_canonical_contract",
            "tests/test_terminal_corpus_observed.py::test_corpus_covers_every_observed_kind_and_gaps_catches_removal",
        )
        if nodeid.split("::", 1)[0] in expected_rels
    )

    class _Recorder:
        def __init__(self) -> None:
            self.before_hooks: list[str] = []
            self.after_hooks: list[str] = []
            self.deselected: list[str] = []
            self.pinned_markers: dict[str, list[pytest.Mark]] = {}

        @pytest.hookimpl(tryfirst=True)
        def pytest_ignore_collect(self, collection_path: Path) -> bool | None:
            # Skip non-corpus paths before pytest evaluates every --ignore flag;
            # return None for keep_dirs and expected corpus files so --ignore/--ignore-glob still run on them.
            p = Path(collection_path)
            return None if (p in keep_dirs or p in allowed) else True

        @pytest.hookimpl(tryfirst=True)
        def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
            self.before_hooks = [item.nodeid for item in items]

        def pytest_deselected(self, items: list[pytest.Item]) -> None:
            self.deselected.extend(item.nodeid for item in items)

        def pytest_collection_finish(self, session: pytest.Session) -> None:
            self.after_hooks = [item.nodeid for item in session.items]
            for item in session.items:
                if item.nodeid in pinned_nodes:
                    self.pinned_markers[item.nodeid] = list(item.iter_markers())

    recorder, buf = _Recorder(), io.StringIO()
    prev_cwd, prev_addopts = os.getcwd(), os.environ.pop("PYTEST_ADDOPTS", None)
    try:
        os.chdir(ROOT)
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = pytest.main(
                [
                    "--collect-only", "-q", "--assert=plain", f"--rootdir={ROOT}", "-c", str(ROOT / "pyproject.toml"),
                    "-p", "no:cacheprovider", "-p", "no:cov", "-p", "no:xdist", "-p", "no:split", "-p", "no:asyncio",
                    *selection_args,
                ],
                plugins=[recorder],
            )
    finally:
        os.chdir(prev_cwd)
        if prev_addopts is not None:
            os.environ["PYTEST_ADDOPTS"] = prev_addopts
    assert rc in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED), buf.getvalue()
    assert not recorder.deselected, f"corpus items deselected by CI {job_name} selection: {recorder.deselected}"
    removed_by_hooks = sorted(set(recorder.before_hooks) - set(recorder.after_hooks))
    assert not removed_by_hooks, f"corpus items removed by pytest collection hooks in {job_name}: {removed_by_hooks}"
    selected_files = {nodeid.split("::", 1)[0] for nodeid in recorder.after_hooks}
    for path in expected_corpus_files:
        rel = path.relative_to(ROOT).as_posix()
        assert rel in selected_files, f"{rel} not collected by CI {job_name} pytest selection"
    for nodeid in pinned_nodes:
        assert nodeid in recorder.after_hooks, f"{nodeid} missing after pytest collection hooks in {job_name}"
        disallowed = [
            mark.name
            for mark in recorder.pinned_markers.get(nodeid, ())
            if _is_unconditional_disable_marker(mark)
        ]
        assert not disallowed, f"{nodeid} carries unconditional skip/skipif/xfail markers: {disallowed}"
    return recorder.after_hooks


def _assert_mandatory_ci_collects_async_v1_corpus(workflow: dict) -> list[str]:
    """Collect the entire terminal corpus (including async-v1) under CI's mandatory test job."""
    return _assert_ci_job_collects_terminal_corpus(workflow, job_name="test")


def test_ci_pytest_selection_arg_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify CI pytest launcher parsing and selection-argument extraction without nested sessions."""
    import copy

    from scripts.ci import commit_scope

    for cmd, expected in (
        ("uv run pytest -q -m foo", ["-q", "-m", "foo"]),
        ("uv run python -m pytest -q -m foo", ["-q", "-m", "foo"]),
        (".venv/bin/python -m pytest -k bar", ["-k", "bar"]),
        ("uv run pytest -q && echo ok", None),
    ):
        assert _extract_ci_pytest_args(cmd) == expected

    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    base_args = _extract_ci_pytest_selection_args(workflow)
    assert "-m" in base_args and "not provider_health and not proof_oracle" in base_args
    assert not any("test_terminal_corpus_async_v1_" in arg for arg in base_args)

    def _with_run(transform: Any) -> dict:
        mutated = copy.deepcopy(workflow)
        step = next(s for s in mutated["jobs"]["test"]["steps"] if _extract_ci_pytest_args(str(s.get("run", ""))) is not None)
        step["run"] = transform(str(step["run"]))
        return mutated

    assert _extract_ci_pytest_selection_args(_with_run(lambda r: r.replace("uv run pytest", "uv run python -m pytest", 1))) == base_args
    narrowed = tuple("src/trusted_router/**" if p == "src/**" else p for p in commit_scope.POST_CUTOVER_INPUTS)
    with monkeypatch.context() as mp:
        mp.setattr(commit_scope, "POST_CUTOVER_INPUTS", narrowed)
        assert _extract_ci_pytest_selection_args(workflow) == base_args
    for extra, expected_tok in (
        (" --ignore=tests/test_terminal_corpus_async_v1_answers.py", "--ignore=tests/test_terminal_corpus_async_v1_answers.py"),
        (" --ignore-glob='**/test_terminal_corpus_async_v1_*'", "--ignore-glob=**/test_terminal_corpus_async_v1_*"),
        (' -k "not answers"', "not answers"),
        (" --deselect=tests/test_terminal_corpus_async_v1_answers.py::test_recorded_answers_match_real_handler",
         "--deselect=tests/test_terminal_corpus_async_v1_answers.py::test_recorded_answers_match_real_handler"),
    ):
        assert expected_tok in _extract_ci_pytest_selection_args(_with_run(lambda r, e=extra: r + e))
    with monkeypatch.context() as mp:
        mp.setattr(commit_scope, "HEAVY_TESTS", (*commit_scope.HEAVY_TESTS, "tests/test_terminal_corpus_async_v1_answers.py"))
        assert "--ignore=tests/test_terminal_corpus_async_v1_answers.py" in _extract_ci_pytest_selection_args(workflow)


def test_mandatory_ci_pytest_selection_collects_async_v1_corpus(monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirm focused CI pytest collection keeps every collected async-v1 corpus item across hooks.

    Proves: the mandatory CI test job's selection arguments (with shard, worker,
    and coverage flags stripped, isolated from outer PYTEST_ADDOPTS and pinned
    to pyproject.toml at ROOT) collect every async-v1 corpus test file, retain
    every item seen at a tryfirst pytest_collection_modifyitems hook through
    pytest_collection_finish, and reject unconditional skip/xfail markers on
    the recorded-answer test node. Does not execute the tests or simulate
    pytest-split sharding (checked separately in this module).
    """
    import tests.conftest as conftest_mod

    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))

    # Positive collection under hostile outer PYTEST_ADDOPTS and non-root cwd to verify isolation.
    with monkeypatch.context() as mp:
        mp.chdir(ROOT / "tests")
        mp.setenv("PYTEST_ADDOPTS", "-k mandatory_ci_pytest_selection --rootdir=tests --strict-config")
        assert _assert_mandatory_ci_collects_async_v1_corpus(workflow)

    # Negative control: removing any corpus item seen at the tryfirst modifyitems hook (after yield) must fail.
    @pytest.hookimpl(hookwrapper=True)
    def _drop_boundaries_hook(items: list[pytest.Item]) -> Any:
        yield
        items[:] = [it for it in items if it.name != "test_literal_decision_boundary_witnesses_in_generated_corpus"]

    with monkeypatch.context() as mp:
        mp.setattr(conftest_mod, "pytest_collection_modifyitems", _drop_boundaries_hook)
        with pytest.raises(
            AssertionError,
            match="corpus items removed by pytest collection hooks.*test_literal_decision_boundary_witnesses_in_generated_corpus",
        ):
            _assert_mandatory_ci_collects_async_v1_corpus(workflow)

    # Representative end-to-end collection controls across skip, skipif, and xfail.
    for marker in (
        pytest.mark.skip(reason="disabled"),
        pytest.mark.skipif(True, reason="off"),
        pytest.mark.xfail(reason="expected failure"),
    ):
        @pytest.hookimpl(hookwrapper=True)
        def _mark_answers_hook(items: list[pytest.Item], *, _m: pytest.MarkDecorator = marker) -> Any:
            yield
            for it in items:
                if it.name == "test_recorded_answers_match_real_handler":
                    it.add_marker(_m)

        with monkeypatch.context() as mp:
            mp.setattr(conftest_mod, "pytest_collection_modifyitems", _mark_answers_hook)
            with pytest.raises(AssertionError, match="unconditional skip/skipif/xfail markers"):
                _assert_mandatory_ci_collects_async_v1_corpus(workflow)

    @pytest.hookimpl(hookwrapper=True)
    def _mark_allowed_hook(items: list[pytest.Item]) -> Any:
        yield
        for it in items:
            if it.name == "test_recorded_answers_match_real_handler":
                it.add_marker(pytest.mark.skipif(False, reason="never"))

    with monkeypatch.context() as mp:
        mp.setattr(conftest_mod, "pytest_collection_modifyitems", _mark_allowed_hook)
        assert _assert_mandatory_ci_collects_async_v1_corpus(workflow)

    # Exercise all marker condition combinations directly without extra nested pytest sessions.
    for decorator in (
        pytest.mark.skip(reason="disabled"),
        pytest.mark.skipif(True, reason="off"),
        pytest.mark.skipif(False, True, reason="off"),
        pytest.mark.skipif(reason="off"),
        pytest.mark.skipif(condition=True, reason="off"),
        pytest.mark.skipif(False, condition=True, reason="off"),
        pytest.mark.xfail(reason="expected failure"),
        pytest.mark.xfail(True, reason="expected failure"),
        pytest.mark.xfail(False, True, reason="expected failure"),
        pytest.mark.xfail(condition=True, reason="expected failure"),
    ):
        assert _is_unconditional_disable_marker(decorator.mark) is True, decorator
    for decorator in (
        pytest.mark.skipif(False, reason="never"),
        pytest.mark.skipif(True, condition=False, reason="keyword overrides positional"),
        pytest.mark.skipif("sys.platform == 'linux'", reason="string expr outside literal boundary"),
        pytest.mark.xfail(False, reason="never"),
        pytest.mark.xfail(True, condition=False, reason="keyword overrides positional"),
        pytest.mark.usefixtures(),
    ):
        assert _is_unconditional_disable_marker(decorator.mark) is False, decorator


def _mutate_ci_workflow_job_pytest_text(
    raw_yaml: str,
    *,
    job_name: str,
    old_fragment: str,
    new_fragment: str,
) -> dict:
    """Replace one fragment in a copy of ci.yml's text inside `job_name` and re-parse it."""
    anchor = (
        "      - name: Tests and coverage\n"
        if job_name == "test"
        else "      - name: Tests with every scheduled cutover already past\n"
    )
    start = raw_yaml.index(anchor)
    next_step = raw_yaml.index("      - name: Upload this shard's durations\n", start)
    segment = raw_yaml[start:next_step]
    assert segment.count(old_fragment) == 1, (job_name, old_fragment)
    mutated_yaml = raw_yaml[:start] + segment.replace(old_fragment, new_fragment, 1) + raw_yaml[next_step:]
    assert mutated_yaml != raw_yaml
    return yaml.safe_load(mutated_yaml)


def test_observed_corpus_files_start_the_corpus_ci_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every terminal corpus test file is collected in test and test-post-cutover and rejects selection exclusions."""
    from datetime import UTC, datetime

    from scripts.ci import commit_scope

    raw_yaml = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw_yaml)

    corpus_files = sorted(
        p.relative_to(ROOT).as_posix() for p in ROOT.glob("tests/test_terminal_corpus_*.py")
    )
    assert "tests/test_terminal_corpus_observed.py" in corpus_files
    assert "tests/test_terminal_corpus_older.py" in corpus_files
    for rel in corpus_files:
        assert rel not in commit_scope.HEAVY_TESTS, rel

    # Both the ordinary `test` job and full `test-post-cutover` job collect every corpus file on disk.
    test_collected = _assert_ci_job_collects_terminal_corpus(workflow, job_name="test")
    post_collected = _assert_ci_job_collects_terminal_corpus(workflow, job_name="test-post-cutover")
    assert {n.split("::", 1)[0] for n in test_collected} == set(corpus_files)
    assert {n.split("::", 1)[0] for n in post_collected} == set(corpus_files)

    # Moving any corpus file into HEAVY_TESTS takes it from the shards and fails the guard.
    with monkeypatch.context() as mp:
        mp.setattr(commit_scope, "HEAVY_TESTS", (*commit_scope.HEAVY_TESTS, "tests/test_terminal_corpus_observed.py"))
        with pytest.raises(AssertionError, match="tests/test_terminal_corpus_observed.py not collected"):
            _assert_ci_job_collects_terminal_corpus(workflow, job_name="test")

    # Plant each of -k, --deselect, -m, and --ignore in a copy of ci.yml's text for BOTH jobs.
    base_marker = '-m "not provider_health and not proof_oracle"'
    planted_exclusions: tuple[tuple[str, str], ...] = (
        ("-k", f'{base_marker} -k "not test_terminal_corpus_observed"'),
        (
            "--deselect",
            f"{base_marker} --deselect=tests/test_terminal_corpus_observed.py::test_corpus_covers_every_observed_kind_and_gaps_catches_removal",
        ),
        ("-m", '-m "proof_oracle"'),
        ("--ignore", f"{base_marker} --ignore=tests/test_terminal_corpus_observed.py"),
    )
    for job_name in ("test", "test-post-cutover"):
        for flag_name, replacement in planted_exclusions:
            mutated = _mutate_ci_workflow_job_pytest_text(
                raw_yaml,
                job_name=job_name,
                old_fragment=base_marker,
                new_fragment=replacement,
            )
            with pytest.raises(AssertionError, match="deselected|not collected") as exc_info:
                _assert_ci_job_collects_terminal_corpus(mutated, job_name=job_name)
            assert exc_info.value is not None, (job_name, flag_name)

    # Post-cutover selection for observed corpus files runs every corpus test file (whole suite or narrowed).
    for path in (
        "tests/terminal_corpus/observed_kinds.txt",
        "tests/terminal_corpus/observed.py",
    ):
        raw_record = f":100644 100644 {'a' * 7} {'b' * 7} M\t{path}"
        assert not commit_scope.classify([raw_record]), path
        reason, selected = commit_scope.post_cutover_plan(
            [commit_scope.Change("M", path)],
            ROOT,
            "pull_request",
            f"diff --git a/{path} b/{path}\n@@ -1 +1 @@\n+ordinary line\n",
            datetime.now(UTC),
        )
        assert reason is not None, path
        assert selected == () or set(corpus_files) <= set(selected), (path, selected)
        _assert_ci_job_collects_terminal_corpus(
            workflow,
            job_name="test-post-cutover",
            selected_tests=selected,
        )

    # Narrowed post-cutover selection when editing test_terminal_corpus_observed.py collects it
    # and still rejects -k, --deselect, and -m (--ignore is overridden by explicit positional paths
    # in pytest, and is already rejected in full test-post-cutover above).
    obs_test = "tests/test_terminal_corpus_observed.py"
    reason_obs, selected_obs = commit_scope.post_cutover_plan(
        [commit_scope.Change("M", obs_test)],
        ROOT,
        "pull_request",
        f"diff --git a/{obs_test} b/{obs_test}\n@@ -1 +1 @@\n+ordinary line\n",
        datetime.now(UTC),
    )
    assert reason_obs is not None
    assert selected_obs == () or obs_test in selected_obs
    _assert_ci_job_collects_terminal_corpus(
        workflow,
        job_name="test-post-cutover",
        selected_tests=selected_obs,
    )
    for flag_name, replacement in planted_exclusions:
        if flag_name == "--ignore" and selected_obs:
            continue
        mutated = _mutate_ci_workflow_job_pytest_text(
            raw_yaml,
            job_name="test-post-cutover",
            old_fragment=base_marker,
            new_fragment=replacement,
        )
        with pytest.raises(AssertionError, match="deselected|not collected") as exc_info:
            _assert_ci_job_collects_terminal_corpus(
                mutated,
                job_name="test-post-cutover",
                selected_tests=selected_obs,
            )
        assert exc_info.value is not None, flag_name
