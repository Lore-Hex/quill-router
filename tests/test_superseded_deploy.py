"""A superseded deploy ships unless the run waiting to replace it can deploy at once."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.patience import HANG

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/deploy.yml"


def _module():
    spec = importlib.util.spec_from_file_location(
        "superseded_deploy", ROOT / "scripts/deploy/superseded_deploy.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


superseded = _module()


def _workflow() -> dict:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    production = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())
    workflow["jobs"].update(production["jobs"])
    return workflow


def test_the_script_and_the_trigger_list_the_same_deploy_paths() -> None:
    workflow = _workflow()
    # PyYAML reads the bare key `on` as the boolean True.
    trigger = workflow.get("on", workflow.get(True))
    assert tuple(trigger["push"]["paths"]) == superseded.DEPLOY_PATHS


def test_every_image_input_is_a_deploy_path() -> None:
    # A change to anything the image copies must start a deploy; otherwise a
    # superseded run would ship an image main no longer matches.
    sources: list[str] = []
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        parts = line.split()
        if parts and parts[0] == "COPY" and not any(part.startswith("--from") for part in parts):
            sources.extend(parts[1:-1])
    assert "src" in sources and "scripts/entrypoint.sh" in sources
    for source in sources:
        probe = source if (ROOT / source).is_file() else f"{source}/probe"
        assert superseded.touches_deploy_paths([probe]), source


@pytest.mark.parametrize(
    ("files", "relevant"),
    [
        (["docs/design/x.md"], False),
        (["tests/test_x.py", "clickhouse/023_x.sql"], False),
        (["src/trusted_router/main.py"], True),
        (["scripts/deploy/rollout.sh"], True),
        (["scripts/entrypoint.sh"], True),
        (["scripts/other_tool.sh"], False),
        (["frontend/src/app.ts"], True),
        (["frontend/package.json"], False),
        (["Dockerfile"], True),
        (["uv.lock"], True),
        ([".github/workflows/deploy.yml"], True),
        ([".github/workflows/ci.yml"], False),
        (["srcx/file.py"], False),
    ],
)
def test_touches_deploy_paths(files: list[str], relevant: bool) -> None:
    assert superseded.touches_deploy_paths(files) is relevant


def test_a_rename_counts_both_paths() -> None:
    compare = {
        "status": "ahead",
        "files": [{"filename": "docs/moved.py", "previous_filename": "src/trusted_router/moved.py"}],
    }
    assert superseded.changed_files(compare) == ["docs/moved.py", "src/trusted_router/moved.py"]
    assert superseded.may_deploy(compare) is False


@pytest.mark.parametrize(
    "compare",
    [
        {"status": "diverged", "files": [{"filename": "docs/x.md"}]},
        {"status": "behind", "files": []},
        {"status": "identical", "files": []},
        {"status": "ahead"},
        {"status": "ahead", "files": [{"filename": f"docs/{i}.md"} for i in range(300)]},
    ],
    ids=["diverged", "behind", "identical", "no-file-list", "truncated"],
)
def test_an_uncertain_comparison_never_deploys(compare: dict) -> None:
    assert superseded.changed_files(compare) is None
    assert superseded.may_deploy(compare) is False


def test_docs_only_changes_deploy() -> None:
    compare = {"status": "ahead", "files": [{"filename": "docs/a.md"}, {"filename": "tests/test_a.py"}]}
    assert superseded.may_deploy(compare) is True


def _fake_gh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout: str = "",
    exit_code: int = 0,
    responses: dict[str, tuple[str, int]] | None = None,
) -> Path:
    """Put a fake `gh` on PATH and return its call log.

    `responses` maps a substring of the argv to (stdout, exit code); the first
    matching entry answers, and `stdout`/`exit_code` answer anything unmatched.
    The stdout `SLEEP` makes the fake hang for six seconds instead.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"
    table: dict[str, list[object]] = {key: list(value) for key, value in (responses or {}).items()}
    table[""] = [stdout, exit_code]
    (tmp_path / "gh.json").write_text(json.dumps(table))
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys, time\n"
        'argv = " ".join(sys.argv[1:])\n'
        f'open({str(log)!r}, "a").write(argv + "\\n")\n'
        f'table = json.load(open({str(tmp_path / "gh.json")!r}))\n'
        "matches = [key for key in table if key and key in argv]\n"
        'out, code = table[matches[0] if matches else ""]\n'
        'if out == "SLEEP":\n'
        "    time.sleep(6)\n"
        "sys.stdout.write(out + '\\n')\n"
        "sys.exit(code)\n"
    )
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


SOURCE_MOVED = json.dumps({"status": "ahead", "files": [{"filename": "src/trusted_router/x.py"}]})
DESCENDS = json.dumps({"status": "ahead", "files": [{"filename": "src/trusted_router/x.py"}]})
THIS_RUN = {"databaseId": 1, "status": "in_progress", "headSha": "aaa", "headBranch": "main", "event": "push"}
# Newest first, as `gh run list` prints: the pending successor (a push run on main), then this run.
WAITING_RUN = json.dumps(
    [{"databaseId": 2, "status": "pending", "headSha": "bbb", "headBranch": "main", "event": "push"}, THIS_RUN]
)
# The lookups a skip needs, in order: has main moved on deploy paths, is a main push run waiting, does its
# commit descend from BASE, is that commit still on main (here: head's parent), is its CI green.
ON_MAIN = json.dumps({"status": "ahead", "files": [{"filename": "docs/later.md"}]})
READY = {
    "compare/aaa...ccc": (SOURCE_MOVED, 0),
    "--workflow deploy.yml": (WAITING_RUN, 0),
    "compare/aaa...bbb": (DESCENDS, 0),
    "compare/bbb...ccc": (ON_MAIN, 0),
    "--workflow ci.yml --commit bbb": ('[{"status": "completed", "conclusion": "success", "event": "push"}]', 0),
    "run view 2": (json.dumps({"jobs": [
        {"name": name, "conclusion": "success"} for name in ("gate-on-ci", "build-image")
    ]}), 0),
}
ARGS = ["--repo", "o/r", "--base", "aaa", "--head", "ccc"]
# A hanging fake sleeps 6 s; the timeout under test must be far below that and far above the fake's own
# interpreter start-up, which exceeded 0.3 s on a loaded machine (review round 3 saw three flakes).
HANG_TIMEOUT = 2.0


def _ci(status: str, conclusion: str = "") -> str:
    return json.dumps([{"status": status, "conclusion": conclusion, "event": "push"}])


def test_main_deploys_when_only_docs_moved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = _fake_gh(
        tmp_path, monkeypatch, stdout=json.dumps({"status": "ahead", "files": [{"filename": "docs/a.md"}]})
    )
    assert superseded.main(["--repo", "Lore-Hex/quill-router", "--base", "aaa", "--head", "bbb"]) == 0
    assert log.read_text().strip() == "api repos/Lore-Hex/quill-router/compare/aaa...bbb"


def test_main_skips_when_the_waiting_main_push_run_has_green_ci(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = _fake_gh(tmp_path, monkeypatch, responses=READY)
    assert superseded.main(ARGS) == 1
    calls = log.read_text().splitlines()
    assert calls[0] == "api repos/o/r/compare/aaa...ccc"
    assert "run list --repo o/r --workflow deploy.yml" in calls[1]
    assert calls[2] == "api repos/o/r/compare/aaa...bbb"
    assert calls[3] == "api repos/o/r/compare/bbb...ccc"
    assert "run list --repo o/r --workflow ci.yml --commit bbb" in calls[4]
    assert calls[5] == "run view 2 --repo o/r --json jobs"
    assert len(calls) == 6


def test_main_skips_when_the_waiting_commit_is_main_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    identical = json.dumps({"status": "identical", "files": []})
    _fake_gh(tmp_path, monkeypatch, responses={**READY, "compare/bbb...ccc": (identical, 0)})
    assert superseded.main(ARGS) == 1


@pytest.mark.parametrize(
    "ci",
    [_ci("in_progress"), _ci("queued"), _ci("completed", "failure"), "[]"],
    ids=["running", "queued", "red", "no-ci-run"],
)
def test_main_deploys_when_the_waiting_run_cannot_deploy_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ci: str
) -> None:
    # The waiting run's gate would hold (or refuse) for an unknown time; shipping BASE now is progress.
    _fake_gh(tmp_path, monkeypatch, responses={**READY, "--workflow ci.yml --commit bbb": (ci, 0)})
    assert superseded.main(ARGS) == 0


@pytest.mark.parametrize("own_status", ["in_progress", "queued"])
def test_main_deploys_when_no_newer_run_is_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_status: str
) -> None:
    # The newer run was cancelled, or the listing shows only this run itself: skipping would leave main undeployed.
    runs = json.dumps([{**THIS_RUN, "status": own_status}])
    log = _fake_gh(tmp_path, monkeypatch, responses={**READY, "--workflow deploy.yml": (runs, 0)})
    assert superseded.main(ARGS) == 0
    assert "ci.yml" not in log.read_text()


@pytest.mark.parametrize(
    "waiting",
    [
        {"databaseId": 2, "status": "pending", "headSha": "bbb", "headBranch": "main", "event": "workflow_dispatch"},
        {"databaseId": 2, "status": "pending", "headSha": "bbb", "headBranch": "feature/x", "event": "push"},
    ],
    ids=["manual-dispatch", "side-branch"],
)
def test_main_deploys_when_the_waiting_run_cannot_advance_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waiting: dict
) -> None:
    # A dispatch (of any revision) or a side-branch run is not main's successor even with green CI.
    runs = json.dumps([waiting, THIS_RUN])
    log = _fake_gh(tmp_path, monkeypatch, responses={**READY, "--workflow deploy.yml": (runs, 0)})
    assert superseded.main(ARGS) == 0
    assert "ci.yml" not in log.read_text()


@pytest.mark.parametrize("status", ["diverged", "behind", "identical"])
def test_main_deploys_when_the_waiting_commit_does_not_descend_from_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    lineage = json.dumps({"status": status, "files": []})
    log = _fake_gh(tmp_path, monkeypatch, responses={**READY, "compare/aaa...bbb": (lineage, 0)})
    assert superseded.main(ARGS) == 0
    assert "ci.yml" not in log.read_text()


@pytest.mark.parametrize("status", ["diverged", "behind"])
def test_main_deploys_when_the_waiting_commit_has_left_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    # A rerun of a run whose commit a force-push removed: it would refuse at its own ancestry check,
    # so skipping for it would leave main undeployed.
    gone = json.dumps({"status": status, "files": []})
    log = _fake_gh(tmp_path, monkeypatch, responses={**READY, "compare/bbb...ccc": (gone, 0)})
    assert superseded.main(ARGS) == 0
    assert "ci.yml" not in log.read_text()


@pytest.mark.parametrize(
    "failing",
    ["--workflow deploy.yml", "compare/aaa...bbb", "compare/bbb...ccc", "--workflow ci.yml --commit bbb"],
    ids=["run-list-fails", "lineage-fails", "on-main-fails", "ci-lookup-fails"],
)
def test_main_deploys_when_a_successor_lookup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    # "Unknown" reads as "not known to be ready": BASE ships at the cost of at most one extra rollout.
    _fake_gh(tmp_path, monkeypatch, responses={**READY, failing: ("", 1)})
    assert superseded.main(ARGS) == 0


@pytest.mark.parametrize(
    "hanging",
    ["--workflow deploy.yml", "compare/aaa...bbb", "compare/bbb...ccc", "--workflow ci.yml --commit bbb"],
    ids=["run-list-hangs", "lineage-hangs", "on-main-hangs", "ci-lookup-hangs"],
)
def test_main_deploys_when_a_successor_lookup_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hanging: str, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(superseded, "GH_TIMEOUT_SECONDS", HANG_TIMEOUT)
    _fake_gh(tmp_path, monkeypatch, responses={**READY, hanging: ("SLEEP", 0)})
    assert superseded.main(ARGS) == 0
    assert f"timed out after {HANG_TIMEOUT} s" in capsys.readouterr().err


def test_main_skips_when_the_comparison_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The compare decides whether BASE is even on main; unknown there never deploys.
    monkeypatch.setattr(superseded, "GH_TIMEOUT_SECONDS", HANG_TIMEOUT)
    _fake_gh(tmp_path, monkeypatch, responses={"compare/aaa...ccc": ("SLEEP", 0)})
    assert superseded.main(ARGS) == 1
    assert "timed out" in capsys.readouterr().err


@pytest.mark.parametrize(("status", "exit_code"), [("identical", 0), ("ahead", 0), ("behind", 1), ("diverged", 1)])
def test_ancestry_mode_deploys_only_while_base_is_on_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, exit_code: int
) -> None:
    compare = json.dumps({"status": status, "files": [{"filename": "src/trusted_router/x.py"}]})
    log = _fake_gh(tmp_path, monkeypatch, responses={"compare/aaa...ccc": (compare, 0)})
    assert superseded.main(["--mode", "ancestry", *ARGS]) == exit_code
    # Ancestry asks one question of one endpoint; it never consults runs or CI.
    assert log.read_text().strip() == "api repos/o/r/compare/aaa...ccc"


@pytest.mark.parametrize(("stdout", "exit_code"), [("", 1), ("not json", 0), ("SLEEP", 0)], ids=["gh-fails", "garbage", "hangs"])
def test_ancestry_mode_never_deploys_on_an_unknown_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str, exit_code: int
) -> None:
    monkeypatch.setattr(superseded, "GH_TIMEOUT_SECONDS", HANG_TIMEOUT)
    _fake_gh(tmp_path, monkeypatch, stdout=stdout, exit_code=exit_code)
    assert superseded.main(["--mode", "ancestry", *ARGS]) == 1


SERVER_ERROR = "gh: Server Error (HTTP 502)\n"


def _scripted_gh(
    monkeypatch: pytest.MonkeyPatch, *answers: tuple[int, str, str] | Exception
) -> tuple[list[list[str]], list[float]]:
    """Answer each gh call with the next (exit code, stdout, stderr), or raise it; return the calls and waits.

    The deadline's clock starts at 0 and moves only with the retry waits.
    """
    calls: list[list[str]] = []
    waits: list[float] = []
    queue = list(answers)

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        code, stdout, stderr = answer
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(superseded, "_monotonic", lambda: sum(waits))
    monkeypatch.setattr(superseded, "_sleep", waits.append)
    return calls, waits


@pytest.mark.parametrize("deadline", [None, 600.0], ids=["no-deadline", "deadline"])
def test_a_transient_server_error_is_retried_once_then_answers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], deadline: float | None
) -> None:
    calls, waits = _scripted_gh(monkeypatch, (1, "", SERVER_ERROR), (0, '{"status": "ahead"}', ""))
    assert superseded._gh_json(["api", "repos/o/r/compare/a...b"], deadline) == {"status": "ahead"}
    assert calls == [["gh", "api", "repos/o/r/compare/a...b"]] * 2 and waits == [1.0]
    assert "retrying gh api in 1 s (retry 1)" in capsys.readouterr().err


def test_a_truncated_github_response_is_retried_then_answers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The 2026-11-25 deploy failure: a 504, then a retry whose body GitHub cut short.
    calls, waits = _scripted_gh(
        monkeypatch,
        (1, "", "gh: We couldn't respond to your request in time. (HTTP 504)"),
        (1, "", "unexpected end of JSON input"),
        (0, '{"status": "ahead"}', ""),
    )
    assert superseded._gh_json(["api", "repos/o/r/compare/a...b"], 600.0) == {"status": "ahead"}
    assert len(calls) == 3 and waits == [1.0, 2.0]
    assert "retrying gh api in 2 s (retry 2)" in capsys.readouterr().err


@pytest.mark.parametrize("stderr", [
    SERVER_ERROR,
    "HTTP 500: Internal Server Error (https://api.github.com/repos/o/r/actions/runs)",
    "HTTP 502: Bad Gateway (https://api.github.com/repos/o/r/actions/runs)",
    "gh: Service Unavailable (HTTP 503)",
    "HTTP 504: Gateway Timeout (https://api.github.com/repos/o/r/compare/a...b)",
    "gh: HTTP 502",
    "unexpected end of JSON input",
])
def test_a_persistent_server_error_fails_closed_after_bounded_retries(
    monkeypatch: pytest.MonkeyPatch, stderr: str
) -> None:
    # A fourth answer would succeed: only the bound stops the retries.
    calls, waits = _scripted_gh(monkeypatch, *[(1, "", stderr)] * 3, (0, "{}", ""))
    assert superseded._gh_json(["run", "list"], 600.0) is None
    assert len(calls) == 3 and waits == [1.0, 2.0]


@pytest.mark.parametrize("failure", [
    (1, "", "gh: API rate limit exceeded for installation ID 1. (HTTP 403)"),
    (1, "", "gh: You have exceeded a secondary rate limit. (HTTP 403)"),
    (1, "", "gh: Too Many Requests (HTTP 429)"),
    (1, "", "gh: Not Found (HTTP 404)"),
    (1, "", "gh: Server Error (HTTP 403)"),
    (1, "", ""),
    (0, "<html>502 Bad Gateway</html>", ""),
    subprocess.TimeoutExpired(["gh"], 60),
], ids=["rate-limit", "secondary-rate-limit", "429", "404", "4xx-wins-over-5xx-wording", "silent-failure",
        "not-json", "timeout"])
def test_anything_but_a_transient_server_error_is_never_retried(
    monkeypatch: pytest.MonkeyPatch, failure: tuple[int, str, str] | Exception
) -> None:
    # A second answer would succeed: only the classification stops a retry.
    calls, waits = _scripted_gh(monkeypatch, failure, (0, "{}", ""))
    assert superseded._gh_json(["api", "repos/o/r/compare/a...b"], 600.0) is None
    assert len(calls) == 1 and waits == []


@pytest.mark.parametrize(("spare", "attempts"), [(0.5, 1), (2.5, 2)], ids=["no-room-for-a-retry", "room-for-one"])
def test_a_retry_needs_time_for_its_wait_and_a_whole_call_before_the_deadline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], spare: float, attempts: int
) -> None:
    # The first wait (1 s) and a call fit only when the spare exceeds 1 s; the second (2 s) never fits.
    calls, waits = _scripted_gh(monkeypatch, *[(1, "", SERVER_ERROR)] * 3, (0, "{}", ""))
    assert superseded._gh_json(["api", "x"], superseded.GH_TIMEOUT_SECONDS + spare) is None
    assert len(calls) == attempts and waits == [1.0] * (attempts - 1)
    assert "no time left to retry gh api" in capsys.readouterr().err


MAIN_SHA = "0123456789abcdef0123456789abcdef01234567"
MAIN_REF = json.dumps({"ref": "refs/heads/main", "object": {"type": "commit", "sha": MAIN_SHA}})


def test_main_head_prints_only_mains_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log = _fake_gh(tmp_path, monkeypatch, stdout=MAIN_REF)
    assert superseded.main(["--mode", "main-head", "--repo", "o/r"]) == 0
    assert capsys.readouterr().out == MAIN_SHA + "\n"
    assert log.read_text().strip() == "api repos/o/r/git/ref/heads/main"


def test_main_head_rides_out_a_transient_server_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The 2026-11-18 failure mode: one GitHub 502 on this read failed the whole job.
    calls, waits = _scripted_gh(monkeypatch, (1, "", SERVER_ERROR), (0, MAIN_REF, ""))
    assert superseded.main(["--mode", "main-head", "--repo", "o/r"]) == 0
    assert capsys.readouterr().out == MAIN_SHA + "\n"
    assert len(calls) == 2 and waits == [1.0]


@pytest.mark.parametrize("answers", [
    [(1, "", SERVER_ERROR)] * 3,
    [(1, "", "gh: Not Found (HTTP 404)")],
    [(0, "<html>502 Bad Gateway</html>", "")],
    [(0, json.dumps({"object": {"type": "commit"}}), "")],
    [(0, json.dumps({"object": {"sha": MAIN_SHA[:9]}}), "")],
    [(0, json.dumps({"object": {"sha": MAIN_SHA.upper()}}), "")],
    [(0, json.dumps({"object": {"sha": MAIN_SHA + "\nproceed=true"}}), "")],
    [(0, json.dumps({"object": MAIN_SHA}), "")],
    [(0, json.dumps([MAIN_REF]), "")],
], ids=["persistent-5xx", "404", "not-json", "no-sha", "short-sha", "not-lowercase-hex", "trailing-junk",
        "object-not-a-dict", "not-a-dict"])
def test_main_head_prints_nothing_and_fails_when_it_cannot_read_a_commit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answers: list[tuple[int, str, str]]
) -> None:
    # A spare success after each script shows the failure is the answer, not a short queue.
    _scripted_gh(monkeypatch, *answers, (0, MAIN_REF, ""))
    assert superseded.main(["--mode", "main-head", "--repo", "o/r"]) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("mode", ["supersede", "ancestry", "cancel-older"])
def test_every_other_mode_still_requires_a_base(mode: str) -> None:
    with pytest.raises(SystemExit) as exit_info:
        superseded.main(["--mode", mode, "--repo", "o/r", "--head", "ccc"])
    assert exit_info.value.code == 2


def _main_head_step(job: str) -> str:
    run = _workflow()["jobs"][job]["steps"][1]["run"]
    assert run.startswith("set -euo pipefail\n")
    assert "gh api" not in run
    return run


@pytest.mark.skipif(shutil.which("bash") is None, reason="the step needs bash")
@pytest.mark.parametrize(("job", "release_env"), [
    ("confirm-current-main", "GITHUB_SHA"), ("confirm-still-on-main", "RELEASE_COMMIT"),
])
def test_an_unreadable_main_head_fails_the_step_without_writing_a_decision(
    tmp_path: Path, job: str, release_env: str
) -> None:
    # Both jobs read main's head through the retrying script; when even that fails, the step must
    # stop there (finalize-cloud then decides the lease) and never fall through to a decision.
    lookup = 'python3 scripts/deploy/superseded_deploy.py --mode main-head --repo "${GITHUB_REPOSITORY}"'
    run = _main_head_step(job)
    assert run.count(lookup) == 1 and run.index(lookup) < run.index('--head "${latest_sha}"')
    bash = shutil.which("bash")
    assert bash is not None

    def step(stub: str) -> tuple[int, str]:
        script = (run.replace(lookup, stub)
                  .replace('python3 -m scripts.deploy.release_train yield-to-incident --head "$latest_sha"', "false")
                  .replace("${{ github.event_name }}", "push").replace("${{ inputs.track_main }}", "true"))
        assert "${{" not in script
        output = tmp_path / "github_output"
        output.write_text("")
        result = subprocess.run(  # noqa: S603 - the workflow's own step, lookup stubbed
            [bash, "-c", script],
            env={**os.environ, "GITHUB_OUTPUT": str(output), "GITHUB_REPOSITORY": "o/r", release_env: MAIN_SHA},
            capture_output=True, text=True,
        )
        return result.returncode, output.read_text()

    # Control: when the lookup answers with the release itself, the step decides at once.
    code, decided = step(f"echo {MAIN_SHA}")
    assert code == 0 and decided.endswith("=true\n")
    code, decided = step("false")
    assert code != 0
    assert decided == ""


def _finalize_outcome(needs: dict) -> tuple[str, int]:
    """Run finalize-cloud's step with these `needs` results; return (outcome handed to release, exit code)."""

    job = _workflow()["jobs"]["finalize-cloud"]
    step = next(step for step in job["steps"] if step.get("name") == "Finalize cloud reservation")
    assert step["env"]["RESULTS"] == "${{ toJSON(needs) }}"
    script = step["run"].replace(
        "bash scripts/deploy/deploy_mutex.sh release", 'printf "release outcome=%s\\n" "$TR_DEPLOY_OUTCOME"'
    )
    assert "deploy_mutex.sh" not in script
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(  # noqa: S603 - the workflow's own step, release stubbed
        [bash, "-c", script], env={**os.environ, "RESULTS": json.dumps(needs)}, capture_output=True, text=True
    )
    outcome = result.stdout.split("release outcome=")[1].split()[0]
    return outcome, result.returncode


def _needs(**overrides: dict) -> dict:
    names = ("admit-cloud", "confirm-regions-ready", "migrate-schema", "sync-runtime-secrets", "sync-public-snapshots",
             "confirm-current-main", "confirm-still-on-main", "deploy", "rollout-secondaries",
             "public-surface-companion", "settle-drain-worker", "verify-cloud-complete", "select-release")
    assert set(names) == set(_workflow()["jobs"]["finalize-cloud"]["needs"])
    needs = {name: {"result": "success", "outputs": {}} for name in names}
    needs["confirm-current-main"]["outputs"] = {"proceed": "true"}
    needs["confirm-still-on-main"]["outputs"] = {"on_main": "true"}
    needs["select-release"]["outputs"] = {"proceed": "true"}
    needs.update(overrides)
    return needs


@pytest.mark.skipif(shutil.which("jq") is None or shutil.which("bash") is None, reason="the step needs bash and jq")
def test_finalize_releases_cleanly_after_an_ancestry_refusal() -> None:
    # Nothing shipped and the lease is not wanted by this run any more: release, do not block.
    skipped = {"result": "skipped", "outputs": {}}
    needs = _needs(**{
        "confirm-still-on-main": {"result": "success", "outputs": {"on_main": "false"}},
        "deploy": skipped, "rollout-secondaries": skipped, "public-surface-companion": skipped,
        "verify-cloud-complete": skipped, "settle-drain-worker": skipped, "sync-public-snapshots": skipped,
    })
    assert _finalize_outcome(needs) == ("success", 0)
    needs["sync-public-snapshots"] = {"result": "success", "outputs": {}}
    assert _finalize_outcome(needs) == ("failure", 1)


@pytest.mark.skipif(shutil.which("jq") is None or shutil.which("bash") is None, reason="the step needs bash and jq")
def test_finalize_blocks_the_lease_on_any_other_failure() -> None:
    assert _finalize_outcome(_needs()) == ("success", 0)
    skipped = {"result": "skipped", "outputs": {}}
    cases = {
        "worker failed": _needs(**{"settle-drain-worker": {"result": "failure", "outputs": {}}}),
        "worker skipped": _needs(**{"settle-drain-worker": skipped}),
        "snapshot job cancelled": _needs(**{"sync-public-snapshots": {"result": "cancelled", "outputs": {}}}),
        "deploy failed": _needs(**{"deploy": {"result": "failure", "outputs": {}}, "rollout-secondaries": skipped,
                                   "public-surface-companion": skipped, "verify-cloud-complete": skipped}),
        "ancestry job failed": _needs(**{"confirm-still-on-main": {"result": "failure", "outputs": {}},
                                         "deploy": skipped, "rollout-secondaries": skipped,
                                         "public-surface-companion": skipped, "verify-cloud-complete": skipped}),
        "schema failed": _needs(**{"migrate-schema": {"result": "failure", "outputs": {}},
                                   "confirm-still-on-main": skipped, "deploy": skipped,
                                   "rollout-secondaries": skipped, "public-surface-companion": skipped,
                                   "verify-cloud-complete": skipped}),
        "deploy skipped while on main": _needs(**{"deploy": skipped, "rollout-secondaries": skipped,
                                                  "public-surface-companion": skipped,
                                                  "verify-cloud-complete": skipped}),
    }
    for name, needs in cases.items():
        assert _finalize_outcome(needs) == ("failure", 1), name


SERVING_OR_SNAPSHOT_JOBS = ("deploy", "rollout-secondaries", "public-surface-companion", "settle-drain-worker",
                            "verify-cloud-complete", "sync-public-snapshots")


def _unstarted_train(selection: str = "success") -> dict:
    skipped = {"result": "skipped", "outputs": {}}
    return _needs(**{
        "select-release": {"result": selection, "outputs": {"proceed": "false"}},
        **{name: skipped for name in (*SERVING_OR_SNAPSHOT_JOBS, "confirm-regions-ready", "confirm-still-on-main",
                                      "migrate-schema", "sync-runtime-secrets")},
    })


@pytest.mark.skipif(shutil.which("jq") is None or shutil.which("bash") is None, reason="the step needs bash and jq")
@pytest.mark.parametrize("selection", ["success", "failure", "cancelled"])
def test_unstarted_or_already_delivered_train_releases_lease(selection):
    # A failed read/receipt upload stays a red job; there is no production
    # mutation to recover, so other releases can still get admission.
    assert _finalize_outcome(_unstarted_train(selection)) == ("success", 0)


@pytest.mark.skipif(shutil.which("jq") is None or shutil.which("bash") is None, reason="the step needs bash and jq")
@pytest.mark.parametrize("selection", ["success", "failure", "cancelled"])
@pytest.mark.parametrize("mutation", [*SERVING_OR_SNAPSHOT_JOBS, "migrate-schema", "sync-runtime-secrets"])
def test_unstarted_train_never_releases_after_an_unexpected_mutation(selection, mutation):
    needs = _unstarted_train(selection)
    needs[mutation] = {"result": "success", "outputs": {}}
    assert _finalize_outcome(needs) == ("failure", 1)


def test_skipped_selector_is_not_evidence_of_safe_coalescing():
    assert _finalize_outcome(_unstarted_train("skipped")) == ("failure", 1)


def _regions_refused(**overrides: dict) -> dict:
    skipped = {"result": "skipped", "outputs": {}}
    return _needs(**{"confirm-regions-ready": {"result": "failure", "outputs": {}},
                     **{name: skipped for name in SERVING_OR_SNAPSHOT_JOBS}, **overrides})


@pytest.mark.skipif(shutil.which("jq") is None or shutil.which("bash") is None, reason="the step needs bash and jq")
def test_finalize_releases_cleanly_when_a_region_was_refused_before_anything_rolled_out() -> None:
    # confirm-regions-ready failed, so `deploy` and everything behind it was skipped: nothing of this
    # run is left to verify. The run is still red, on that job.
    assert _finalize_outcome(_regions_refused()) == ("success", 0)
    # The ancestry answer does not matter once nothing rolled out.
    assert _finalize_outcome(_regions_refused(**{
        "confirm-still-on-main": {"result": "success", "outputs": {"on_main": "false"}}})) == ("success", 0)


@pytest.mark.skipif(shutil.which("jq") is None or shutil.which("bash") is None, reason="the step needs bash and jq")
def test_finalize_blocks_the_lease_when_a_refused_region_is_not_the_whole_story() -> None:
    failure = {"result": "failure", "outputs": {}}
    success = {"result": "success", "outputs": {}}
    skipped = {"result": "skipped", "outputs": {}}
    cases = {
        "schema failed too": _regions_refused(**{"migrate-schema": failure}),
        "secrets failed too": _regions_refused(**{"sync-runtime-secrets": failure}),
        "schema never ran": _regions_refused(**{"migrate-schema": skipped}),
        "secrets never ran": _regions_refused(**{"sync-runtime-secrets": skipped}),
        "schema was cancelled": _regions_refused(**{"migrate-schema": {"result": "cancelled", "outputs": {}}}),
        "secrets were cancelled": _regions_refused(
            **{"sync-runtime-secrets": {"result": "cancelled", "outputs": {}}}),
        "the check was skipped, not failed": _regions_refused(**{"confirm-regions-ready": skipped}),
        "the check was cancelled": _regions_refused(**{"confirm-regions-ready": {"result": "cancelled", "outputs": {}}}),
        **{f"{name} ran anyway": _regions_refused(**{name: success}) for name in SERVING_OR_SNAPSHOT_JOBS},
        **{f"{name} failed": _regions_refused(**{name: failure}) for name in SERVING_OR_SNAPSHOT_JOBS},
    }
    for name, needs in cases.items():
        assert _finalize_outcome(needs) == ("failure", 1), name


def test_base_on_main_reads_the_compare_status() -> None:
    assert superseded.base_on_main({"status": "identical"}) is True
    assert superseded.base_on_main({"status": "ahead"}) is True
    for compare in ({"status": "behind"}, {"status": "diverged"}, {}, None, "ahead"):
        assert superseded.base_on_main(compare) is False, compare


def _run(sha: str, status: str = "pending", branch: str = "main", event: str = "push") -> dict:
    return {"status": status, "headSha": sha, "headBranch": branch, "event": event}


def test_pending_successor_is_the_newest_waiting_main_push_other_than_this_run() -> None:
    runs = [_run("ccc"), _run("bbb", status="queued"), _run("aaa", status="in_progress")]
    assert superseded.pending_successor(runs, base="aaa") == "ccc"
    assert superseded.pending_successor([_run("zzz", status="completed")], base="aaa") is None
    assert superseded.pending_successor([_run("aaa", status="in_progress")], base="aaa") is None
    # GitHub may list the calling run as queued while this job runs; it is never its own successor.
    assert superseded.pending_successor([_run("aaa", status="queued")], base="aaa") is None
    # A dispatch or a side-branch run cannot advance main; the next eligible run still counts.
    assert superseded.pending_successor([_run("ddd", event="workflow_dispatch"), _run("ccc")], base="aaa") == "ccc"
    assert superseded.pending_successor([_run("ddd", branch="feature/x")], base="aaa") is None
    assert superseded.pending_successor({"not": "a list"}, base="aaa") is None


def test_gate_runs_keep_push_and_dispatch_runs_newest_first() -> None:
    runs = [{"event": "pull_request", "conclusion": "success"}, {"event": "push", "conclusion": "failure"},
            {"event": "workflow_dispatch", "conclusion": "success"}, "x"]
    assert superseded.gate_runs(runs) == [{"event": "push", "conclusion": "failure"},
                                         {"event": "workflow_dispatch", "conclusion": "success"}]
    assert superseded.gate_runs(None) is None
    assert superseded.ci_green(superseded.gate_runs(runs)) is False


def test_ci_green_needs_a_completed_successful_run() -> None:
    assert superseded.ci_green([{"status": "completed", "conclusion": "success"}]) is True
    for runs in ([], [{"status": "in_progress", "conclusion": ""}], [{"status": "completed", "conclusion": "failure"}], "x"):
        assert superseded.ci_green(runs) is False, runs


@pytest.mark.parametrize(("stdout", "exit_code"), [("", 1), ("not json", 0)], ids=["gh-fails", "garbage"])
def test_main_skips_when_the_comparison_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str, exit_code: int
) -> None:
    _fake_gh(tmp_path, monkeypatch, stdout=stdout, exit_code=exit_code)
    assert superseded.main(["--repo", "o/r", "--base", "aaa", "--head", "bbb"]) == 1


def test_the_workflow_asks_the_script_before_skipping() -> None:
    job = _workflow()["jobs"]["confirm-current-main"]
    checkout = job["steps"][0]
    assert checkout["uses"] == "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    assert set(checkout["with"]["sparse-checkout"].splitlines()) == {
        "scripts/deploy/superseded_deploy.py", "scripts/deploy/release_train.py"}
    run = job["steps"][1]["run"]
    head = run.index("python3 scripts/deploy/superseded_deploy.py --mode main-head")
    current = run.index('if [ "${latest_sha}" = "${GITHUB_SHA}" ]')
    script = run.index("python3 scripts/deploy/superseded_deploy.py", current)
    skip = run.index('echo "proceed=false" >> "$GITHUB_OUTPUT"', script)
    assert head < run.index("yield-to-incident") < current
    assert head < current < script < skip
    assert '--base "${GITHUB_SHA}" --head "${latest_sha}"' in run


def test_the_check_runs_before_the_lease_and_before_every_production_mutation() -> None:
    jobs = _workflow()["jobs"]
    # The check holds nothing: it needs CI and the image, never the lease.
    assert set(jobs["confirm-current-main"]["needs"]) <= {"gate-on-ci", "build-image"}
    admit = jobs["admit-cloud"]
    assert "confirm-current-main" in admit["needs"]
    assert "needs.confirm-current-main.outputs.proceed == 'true'" in admit["if"]
    # Everything that mutates production sits behind the lease, so a skipped
    # run migrates no schema, rotates no secret and ships no revision.
    for name in ("migrate-schema", "sync-runtime-secrets", "deploy"):
        assert "admit-cloud" in jobs[name]["needs"], name
    assert "needs.confirm-current-main.outputs.proceed == 'true'" in jobs["deploy"]["if"]


def test_ancestry_is_rechecked_after_admission_without_giving_up_the_lease() -> None:
    jobs = _workflow()["jobs"]
    still = jobs["confirm-still-on-main"]
    # After the lease and the pre-deploy mutations, right where the old check stood.
    assert {"admit-cloud", "migrate-schema", "sync-runtime-secrets"} <= set(still["needs"])
    run = still["steps"][1]["run"]
    assert "superseded_deploy.py --mode ancestry" in run
    assert '--base "${RELEASE_COMMIT}" --head "${latest_sha}"' in run
    assert still["env"]["RELEASE_COMMIT"] == "${{ needs.select-release.outputs.commit }}"
    assert 'echo "on_main=false" >> "$GITHUB_OUTPUT"' in run
    assert "confirm-still-on-main" in jobs["deploy"]["needs"]
    assert "needs.confirm-still-on-main.outputs.on_main == 'true'" in jobs["deploy"]["if"]
    # A refusal here must still release the lease: finalize-cloud waits for this job and runs on always().
    final = jobs["finalize-cloud"]
    assert "confirm-still-on-main" in final["needs"]
    assert "always()" in final["if"] and "needs.admit-cloud.result == 'success'" in final["if"]


def test_the_admit_wait_outlasts_a_gateway_rollout() -> None:
    job = _workflow()["jobs"]["admit-cloud"]
    acquire = next(step for step in job["steps"] if step.get("id") == "acquire_mutex")
    wait = int(acquire["env"]["TR_DEPLOY_WAIT_SECONDS"])
    # Gateway rollouts held the gcp lease for about 2 h 20 min (2026-10-01/02);
    # with trust-page verification and a runner-queue wait before the release,
    # one hold reached 2 h 56 min (2026-10-21/22).
    assert wait >= 4 * 3600
    # The job must not time out before the wait does, and the lease must last
    # longer than the job that holds it.
    assert job["timeout-minutes"] * 60 > wait
    assert int(acquire["env"]["TR_DEPLOY_MUTEX_TTL_SECONDS"]) > job["timeout-minutes"] * 60


@pytest.mark.parametrize(
    "workflow",
    [
        ".github/workflows/deploy-production.yml",
        ".github/workflows/deploy-aws-control-plane.yml",
        ".github/workflows/deploy-azure-control-plane.yml",
    ],
)
def test_every_workflow_wait_passes_the_coordinators_own_check(workflow: str) -> None:
    from scripts.deploy import cloud_rollout

    text = yaml.safe_load((ROOT / workflow).read_text())
    waits = [
        env["TR_DEPLOY_WAIT_SECONDS"]
        for job in text["jobs"].values()
        for env in [job.get("env", {})] + [step.get("env", {}) for step in job.get("steps", [])]
        if "TR_DEPLOY_WAIT_SECONDS" in env
    ]
    assert waits, workflow
    for wait in waits:
        # The value the coordinator will read; a wait it refuses fails every
        # deploy at admission, with no competing lease at all.
        assert cloud_rollout.admission_wait({"TR_DEPLOY_WAIT_SECONDS": wait}) == int(wait)


def test_no_other_workflow_can_evict_a_pending_deploy() -> None:
    # Both serving lanes retain every pending run and never cancel an active
    # deployment. Unrelated workflows cannot join their production queue.
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        text = yaml.safe_load(path.read_text())
        groups = [text.get("concurrency")] + [job.get("concurrency") for job in text["jobs"].values()]
        names = [g["group"] if isinstance(g, dict) else g for g in groups if g]
        if path.name in {"deploy-production.yml", "deploy-public-docs.yml"}:
            assert names == ["deploy-trusted-router"]
            assert text["concurrency"]["queue"] == "max"
            assert text["concurrency"]["cancel-in-progress"] is False
        else:
            assert "deploy-trusted-router" not in names, path.name


@pytest.mark.parametrize("state", ["pending", "in_progress"])
def test_preparation_must_finish_before_superseding(tmp_path, monkeypatch, state):
    runs = json.dumps([{**json.loads(WAITING_RUN)[0], "status": state}, THIS_RUN])
    _fake_gh(tmp_path, monkeypatch, responses={**READY, "--workflow deploy.yml": (runs, 0),
        "run view 2": (json.dumps({"jobs": [{"name": "gate-on-ci", "conclusion": "success"},
                                           {"name": "build-image", "conclusion": ""}]}), 0)})
    assert superseded.main(ARGS) == 0


def test_prepared_in_progress_run_can_take_over(tmp_path, monkeypatch):
    runs = json.dumps([{**json.loads(WAITING_RUN)[0], "status": "in_progress"}, THIS_RUN])
    _fake_gh(tmp_path, monkeypatch, responses={**READY, "--workflow deploy.yml": (runs, 0)})
    assert superseded.main(ARGS) == 1


@pytest.mark.parametrize("result", ["success", "skipped", "failure"])
def test_late_preparation_never_downgrades_a_completed_newer_release(tmp_path, monkeypatch, result):
    runs = json.dumps([{**json.loads(WAITING_RUN)[0], "status": "completed", "conclusion": "success"}, THIS_RUN])
    jobs = [{"name": "rollout / " + name, "conclusion": result} for name in (
        "deploy", "rollout-secondaries", "public-surface-companion", "verify-cloud-complete", "finalize-cloud")]
    _fake_gh(tmp_path, monkeypatch, responses={**READY, "--workflow deploy.yml": (runs, 0),
                                             "run view 2": (json.dumps({"jobs": jobs}), 0)})
    assert superseded.main(ARGS) == (1 if result == "success" else 0)


def test_build_and_ci_prepare_outside_the_serialized_rollout():
    entry = yaml.safe_load(WORKFLOW.read_text())
    production = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())
    assert "concurrency" not in entry
    call = entry["jobs"]["rollout"]
    assert set(call["needs"]) == {"gate-on-ci", "build-image", "scope", "public-docs"}
    assert call["uses"] == "./.github/workflows/deploy-production.yml"
    assert call["with"]["sha"] == "${{ needs.build-image.outputs.sha }}"
    assert call["with"]["image"] == "${{ needs.build-image.outputs.image }}"
    assert call["with"]["hotfix"] == "${{ inputs.hotfix == true }}"
    assert production.get("on", production.get(True)).keys() == {"workflow_call"}
    assert production["concurrency"] == {"group": "deploy-trusted-router", "queue": "max", "cancel-in-progress": False}
    entry_build = entry["jobs"]["build-image"]
    assert entry_build["outputs"]["image"] == "${{ steps.build.outputs.image }}"
    build = next(step["run"] for step in entry_build["steps"] if step.get("id") == "build")
    assert 'image_summary.digest' in build and '@${DIGEST}' in build
    verify = production["jobs"]["build-image"]["steps"][-1]["run"]
    assert '"$(git rev-parse HEAD)" == "$GITHUB_SHA"' in verify
    assert '@sha256:[a-f0-9]{64}' in verify
    # The exact-SHA gate is also rechecked when the serialized rollout starts.
    before = entry["jobs"]["gate-on-ci"]["steps"][0]["run"]
    admitted = production["jobs"]["gate-on-ci"]["steps"][0]["run"]
    assert before == admitted


@pytest.mark.parametrize("job,output", [("confirm-current-main", "proceed"), ("confirm-still-on-main", "on_main")])
@pytest.mark.parametrize("event,track_main,guarded", [
    ("push", "", True),
    ("workflow_dispatch", "true", True),
    ("workflow_dispatch", "false", False),
    ("workflow_dispatch", "", False),
])
def test_follow_main_dispatch_executes_both_workflow_guards(tmp_path, monkeypatch, job, output, event, track_main, guarded):
    script = _workflow()["jobs"][job]["steps"][1]["run"]
    script = script.replace("${{ github.event_name }}", event).replace("${{ inputs.track_main }}", track_main)
    assert "${{" not in script
    # main-head reads the ref as JSON and needs a full SHA; starting it with "ccc" keeps READY's
    # "compare/...ccc" keys matching (the fake answers by argv substring).
    responses = {**READY, "git/ref/heads/main": (json.dumps({"object": {"sha": "ccc" + "0" * 37}}), 0)}
    if output == "on_main":
        responses["compare/aaa...ccc"] = (json.dumps({"status": "diverged"}), 0)
    log = _fake_gh(tmp_path, monkeypatch, responses=responses)
    result = subprocess.run(  # noqa: S603 - actual workflow shell, only gh is faked
        ["bash", "-c", script], cwd=ROOT, capture_output=True, text=True,  # noqa: S607
        env={**os.environ, "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "aaa", "RELEASE_COMMIT": "aaa",
             "GITHUB_OUTPUT": str(tmp_path / "output")},
        timeout=HANG,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "output").read_text().strip() == f"{output}={'false' if guarded else 'true'}"
    assert log.exists() is guarded


@pytest.mark.parametrize("filename", ["deploy.yml", "deploy-production.yml"])
@pytest.mark.parametrize("track_main,hotfix,ci,result", [
    ("true", "true", "success", 1),
    ("true", "false", "failure", 1),
    ("true", "false", "success", 0),
    ("false", "true", "failure", 0),
])
def test_follow_main_dispatch_cannot_bypass_ci(tmp_path, monkeypatch, filename, track_main, hotfix, ci, result):
    workflow = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
    script = workflow["jobs"]["gate-on-ci"]["steps"][0]["run"]
    script = script.replace("${{ inputs.hotfix }}", hotfix).replace("${{ inputs.track_main }}", track_main)
    assert "${{" not in script
    log = _fake_gh(tmp_path, monkeypatch, stdout=json.dumps({"databaseId": 3, "status": "completed", "conclusion": ci}))
    ran = subprocess.run(  # noqa: S603 - actual workflow shell, only gh is faked
        ["bash", "-c", script], capture_output=True, text=True,  # noqa: S607
        env={**os.environ, "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "aaa"}, timeout=HANG,
    )
    assert ran.returncode == result, ran.stdout + ran.stderr
    assert log.exists() is (hotfix != "true")


def test_follow_main_dispatch_is_explicit_and_defaults_to_pinned_manual():
    entry = yaml.safe_load(WORKFLOW.read_text())
    production = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())
    for workflow, trigger in ((entry, "workflow_dispatch"), (production, "workflow_call")):
        setting = workflow.get("on", workflow.get(True))[trigger]["inputs"]["track_main"]
        assert setting["type"] == "boolean" and setting["default"] is False
    assert entry["jobs"]["rollout"]["with"]["track_main"] == "${{ inputs.track_main == true }}"
    assert entry["run-name"] == (
        "${{ inputs.emergency_incident != '' && format('Emergency main {0}', github.sha) "
        "|| inputs.track_main == true && format('Deploy latest main {0}', github.sha) "
        "|| format('Deploy revision {0}', github.sha) }}"
    )


@pytest.mark.parametrize("event,branch,title,eligible", [
    ("workflow_dispatch", "main", "Deploy latest main bbb", True),
    ("workflow_dispatch", "main", "Deploy revision bbb", False),
    ("workflow_dispatch", "main", "", False),
    ("workflow_dispatch", "main", "Deploy latest main ccc", False),
    ("workflow_dispatch", "main", "Deploy latest main bbb suffix", False),
    ("workflow_dispatch", "feature", "Deploy latest main bbb", False),
    ("schedule", "main", "Deploy latest main bbb", False),
])
def test_follow_main_dispatch_successor_requires_exact_mode_marker(tmp_path, monkeypatch, event, branch, title, eligible):
    run = {**json.loads(WAITING_RUN)[0], "event": event, "headBranch": branch, "displayTitle": title}
    log = _fake_gh(tmp_path, monkeypatch, responses={**READY, "--workflow deploy.yml": (json.dumps([run]), 0)})
    assert superseded.main(ARGS) == (1 if eligible else 0)
    assert superseded.pending_successor([run], base="aaa") == ("bbb" if eligible else None)
    assert "displayTitle" in log.read_text()


@pytest.mark.parametrize("lookup,response", [
    ("compare/aaa...bbb", {"status": "diverged"}),
    ("compare/bbb...ccc", {"status": "diverged"}),
    ("--workflow ci.yml --commit bbb", [{"status": "completed", "conclusion": "failure", "event": "push"}]),
    ("--workflow ci.yml --commit bbb", [{"status": "in_progress", "conclusion": ""}]),
    # A green pull_request run is no evidence that the successor's CI passed.
    ("--workflow ci.yml --commit bbb", [{"status": "completed", "conclusion": "success", "event": "pull_request"}]),
    ("run view 2", {"jobs": [{"name": "gate-on-ci", "conclusion": "success"}]}),
    ("run view 2", {"jobs": [{"name": "build-image", "conclusion": "success"}]}),
])
def test_follow_main_dispatch_still_requires_preparation_and_lineage(tmp_path, monkeypatch, lookup, response):
    run = {**json.loads(WAITING_RUN)[0], "event": "workflow_dispatch", "displayTitle": "Deploy latest main bbb"}
    _fake_gh(tmp_path, monkeypatch, responses={**READY, "--workflow deploy.yml": (json.dumps([run]), 0),
                                             lookup: (json.dumps(response), 0)})
    assert superseded.main(ARGS) == 0


@pytest.mark.parametrize("state,result,skip", [
    ("in_progress", "success", True),
    ("completed", "success", True),
    ("completed", "skipped", False),
    ("completed", "failure", False),
])
def test_follow_main_dispatch_does_not_confuse_partial_and_delivered_releases(tmp_path, monkeypatch, state, result, skip):
    run = {**json.loads(WAITING_RUN)[0], "event": "workflow_dispatch", "displayTitle": "Deploy latest main bbb",
           "status": state, "conclusion": "success" if state == "completed" else ""}
    names = ["rollout / " + name for name in superseded._DELIVERY_JOBS] if state == "completed" else [
        "gate-on-ci", "build-image"]
    jobs = [{"name": name, "conclusion": result} for name in names]
    _fake_gh(tmp_path, monkeypatch, responses={**READY, "--workflow deploy.yml": (json.dumps([run]), 0),
                                             "run view 2": (json.dumps({"jobs": jobs}), 0)})
    assert superseded.main(ARGS) == (1 if skip else 0)


# --mode cancel-older: a deploying push cancels the preparing deploys of older
# pushes it supersedes, and their CI runs that have not started a test shard.

CANCEL_ARGS = ["--mode", "cancel-older", "--repo", "o/r", "--base", "aaa"]
DELIVERY = ("deploy", "rollout-secondaries", "public-surface-companion", "verify-cloud-complete", "finalize-cloud")
DELIVERED_JOBS = json.dumps({"jobs": [{"name": f"rollout / {name}", "conclusion": "success"} for name in DELIVERY]})
SKIPPED_ROLLOUT = json.dumps({"jobs": [{"name": "gate-on-ci", "conclusion": "success"},
                                       {"name": "rollout / confirm-current-main", "conclusion": "success"},
                                       *[{"name": f"rollout / {name}", "conclusion": "skipped"} for name in DELIVERY]]})
OLDER_RUN = {"databaseId": 2, "status": "in_progress", "headSha": "bbb", "headBranch": "main", "event": "push"}
PREPARING = json.dumps({"jobs": [{"name": "cancel-superseded", "status": "completed", "conclusion": "success"},
                                 {"name": "gate-on-ci", "status": "in_progress", "conclusion": ""},
                                 {"name": "build-image", "status": "completed", "conclusion": "success"}]})
UNTESTED_CI = json.dumps({"jobs": [{"name": "scope", "status": "completed"}, {"name": "lint", "status": "in_progress"},
                                   {"name": "test (1)", "status": "queued"},
                                   {"name": "test-post-cutover (1)", "status": "in_progress"}]})


def _ago(seconds: float) -> str:
    import time
    from datetime import UTC, datetime

    return datetime.fromtimestamp(time.time() - seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cancel_responses(**overrides: tuple[str, int]) -> dict[str, tuple[str, int]]:
    # The fake answers with the first key found in the argv, in this order.
    responses = {
        "--status success": (json.dumps([{"databaseId": 90, "updatedAt": _ago(600)}]), 0),
        "run view 90 --repo": (DELIVERED_JOBS, 0),
        "--status cancelled --limit 100": ("[]", 0),
        "--workflow deploy.yml --branch main --event push": (json.dumps([THIS_RUN, OLDER_RUN]), 0),
        "compare/bbb...aaa --jq": (json.dumps({"status": "ahead"}), 0),
        "run view 2 --repo": (PREPARING, 0),
        "--workflow deploy.yml --commit bbb": (json.dumps([{"databaseId": 2, "status": "in_progress"}]), 0),
        "--workflow ci.yml --commit bbb --event push": (json.dumps([{"databaseId": 7, "status": "queued"}]), 0),
        "run view 7 --repo": (UNTESTED_CI, 0),
        "run cancel 2 --repo": ("", 0),
        "run cancel 7 --repo": ("", 0),
    }
    responses.update(overrides)
    return responses


def _run_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, deadline_after_calls: int | None = None,
                **overrides: tuple[str, int]) -> list[str]:
    """Run the mode against the fake; return its gh calls, each one the test expected."""
    responses = _cancel_responses(**overrides)
    log = _fake_gh(tmp_path, monkeypatch, responses=responses)
    if deadline_after_calls is not None:
        # Each gh call advances the clock 100 s; the deadline admits exactly that many calls.
        monkeypatch.setattr(superseded, "_monotonic",
                            lambda: 100.0 * (len(log.read_text().splitlines()) if log.exists() else 0))
        monkeypatch.setattr(superseded, "CANCEL_DEADLINE_SECONDS", 100.0 * deadline_after_calls - 50)
    assert superseded.main(CANCEL_ARGS) == 0
    calls = log.read_text().splitlines() if log.exists() else []
    # A call nothing expects would get the fake's empty answer and could pass
    # for the wrong reason (dropping `sha == this` would compare aaa...aaa).
    assert [call for call in calls if not any(key in call for key in responses)] == []
    return calls


def _cancels(calls: list[str]) -> list[str]:
    return [call.split(" --repo")[0] for call in calls if call.startswith("run cancel")]


def test_cancel_older_cancels_a_preparing_older_deploy_then_its_untested_ci(tmp_path, monkeypatch, capsys):
    calls = _run_cancel(tmp_path, monkeypatch)
    # The deploy first, so its gate never sees its CI cancelled; never this run.
    assert _cancels(calls) == ["run cancel 2", "run cancel 7"]
    assert "cancelled deploy run 2 of bbb, and its CI run 7" in capsys.readouterr().out
    # The compare asks for its status alone, not the files and patches.
    assert [call for call in calls if "compare/" in call] == ["api repos/o/r/compare/bbb...aaa --jq {status: .status}"]


@pytest.mark.parametrize("status", ["in_progress", "completed"])
def test_cancel_older_leaves_a_ci_run_already_testing(tmp_path, monkeypatch, status):
    testing = json.dumps({"jobs": [{"name": "test (3)", "status": status}]})
    assert _cancels(_run_cancel(tmp_path, monkeypatch, **{"run view 7 --repo": (testing, 0)})) == []


@pytest.mark.parametrize("answer", [
    (json.dumps([{"databaseId": 7, "status": "completed"}]), 0),  # CI concluded: the gate decides
    ("[]", 0),                                                    # no CI run found yet
    ("", 1),                                                      # lookup failed
])
def test_cancel_older_leaves_a_deploy_whose_ci_is_done_or_unknown(tmp_path, monkeypatch, answer):
    calls = _run_cancel(tmp_path, monkeypatch, **{"--workflow ci.yml --commit bbb --event push": answer})
    assert _cancels(calls) == []


@pytest.mark.parametrize("answer", [("{}", 0), (json.dumps({"jobs": None}), 0), ("", 1), ("not json", 0)])
def test_cancel_older_leaves_a_ci_run_whose_jobs_are_unknown(tmp_path, monkeypatch, answer):
    assert _cancels(_run_cancel(tmp_path, monkeypatch, **{"run view 7 --repo": answer})) == []


@pytest.mark.parametrize("job", ["rollout / gate-on-ci", "rollout / admit-cloud", "rollout / deploy", "a-new-job"])
def test_cancel_older_leaves_a_deploy_past_preparation(tmp_path, monkeypatch, job):
    jobs = json.dumps({"jobs": [*json.loads(PREPARING)["jobs"], {"name": job, "status": "in_progress"}]})
    assert _cancels(_run_cancel(tmp_path, monkeypatch, **{"run view 2 --repo": (jobs, 0)})) == []


@pytest.mark.parametrize("answer", [("{}", 0), (json.dumps({"jobs": None}), 0), ("", 1)])
def test_cancel_older_leaves_a_deploy_whose_jobs_are_unknown(tmp_path, monkeypatch, answer):
    assert _cancels(_run_cancel(tmp_path, monkeypatch, **{"run view 2 --repo": answer})) == []


@pytest.mark.parametrize("answer", [
    (json.dumps({"status": "behind"}), 0), (json.dumps({"status": "diverged"}), 0),
    (json.dumps({"status": "identical"}), 0), ("", 1), ("SLEEP", 0),
])
def test_cancel_older_leaves_a_commit_this_does_not_descend_from(tmp_path, monkeypatch, answer):
    monkeypatch.setattr(superseded, "GH_TIMEOUT_SECONDS", HANG_TIMEOUT)
    assert _cancels(_run_cancel(tmp_path, monkeypatch, **{"compare/bbb...aaa --jq": answer})) == []


@pytest.mark.parametrize("run", [
    {**OLDER_RUN, "event": "workflow_dispatch"},
    {**OLDER_RUN, "headBranch": "release"},
    {**OLDER_RUN, "headSha": "aaa"},
    {**OLDER_RUN, "status": "completed"},
    {**OLDER_RUN, "status": "action_required"},
    {**OLDER_RUN, "databaseId": None},
])
def test_cancel_older_only_cancels_other_older_main_pushes(tmp_path, monkeypatch, run):
    queue = (json.dumps([THIS_RUN, run]), 0)
    calls = _run_cancel(tmp_path, monkeypatch, **{"--workflow deploy.yml --branch main --event push": queue})
    assert _cancels(calls) == []


@pytest.mark.parametrize("others", [
    [{"databaseId": 2, "status": "in_progress"}, {"databaseId": 5, "status": "queued"}],  # a dispatch waits on it
    [{"databaseId": 2, "status": "in_progress"}, "not a run"],
])
def test_cancel_older_leaves_a_commit_another_deploy_reads(tmp_path, monkeypatch, others):
    calls = _run_cancel(tmp_path, monkeypatch, **{"--workflow deploy.yml --commit bbb": (json.dumps(others), 0)})
    assert _cancels(calls) == []


def test_an_unknown_answer_about_the_commits_other_deploys_cancels_nothing(tmp_path, monkeypatch):
    calls = _run_cancel(tmp_path, monkeypatch, **{"--workflow deploy.yml --commit bbb": ("", 1)})
    assert _cancels(calls) == []


def test_a_completed_other_deploy_of_the_commit_does_not_hold_it(tmp_path, monkeypatch):
    others = [{"databaseId": 2, "status": "in_progress"}, {"databaseId": 5, "status": "completed"}]
    calls = _run_cancel(tmp_path, monkeypatch, **{"--workflow deploy.yml --commit bbb": (json.dumps(others), 0)})
    assert _cancels(calls) == ["run cancel 2", "run cancel 7"]


@pytest.mark.parametrize("override", [
    {"--status success": ("[]", 0)},                    # no successful deploy run
    {"--status success": ("", 1)},                      # lookup failed
    {"run view 90 --repo": (SKIPPED_ROLLOUT, 0)},       # green, but superseded: nothing delivered
    {"run view 90 --repo": (json.dumps({"jobs": [      # a partial delivery
        *[{"name": f"rollout / {name}", "conclusion": "success"} for name in DELIVERY[:-1]],
        {"name": "rollout / finalize-cloud", "conclusion": "failure"}]}), 0)},
    {"--status cancelled --limit 100": ("", 1)},                    # the cancellations are unknown
])
def test_cancel_older_cancels_nothing_without_a_known_delivery_and_window(tmp_path, monkeypatch, override):
    calls = _run_cancel(tmp_path, monkeypatch, **override)
    assert _cancels(calls) == []
    # It stops before it reads the queue.
    assert not any("--event push" in call for call in calls)


@pytest.mark.parametrize(("first_cancel_ago", "cancels"), [(3 * 3600, True), (5 * 3600, False)])
def test_the_cancel_window_runs_from_the_first_cancellation_after_a_delivery(
        tmp_path, monkeypatch, first_cancel_ago, cancels):
    delivered = (json.dumps([{"databaseId": 90, "updatedAt": _ago(6 * 3600)}]), 0)
    cancelled = (json.dumps([{"databaseId": 31, "updatedAt": _ago(first_cancel_ago - 1800)},
                             {"databaseId": 30, "updatedAt": _ago(first_cancel_ago)},
                             # Before the delivery: not part of this window.
                             {"databaseId": 20, "updatedAt": _ago(9 * 3600)}]), 0)
    calls = _run_cancel(tmp_path, monkeypatch, **{"--status success": delivered, "--status cancelled --limit 100": cancelled})
    assert _cancels(calls) == (["run cancel 2", "run cancel 7"] if cancels else [])


def test_the_window_closes_at_its_first_cancellation_while_cancelling_goes_on(tmp_path, monkeypatch):
    delivered = (json.dumps([{"databaseId": 90, "updatedAt": _ago(6 * 3600)}]), 0)
    # The newest cancellation is an hour old; the first, five. Measured from
    # the newest, the window would slide forever and never bound starvation.
    cancelled = (json.dumps([{"databaseId": 31, "updatedAt": _ago(3600)},
                             {"databaseId": 30, "updatedAt": _ago(5 * 3600)}]), 0)
    calls = _run_cancel(tmp_path, monkeypatch, **{"--status success": delivered,
                                                 "--status cancelled --limit 100": cancelled})
    assert _cancels(calls) == []


def test_the_delivery_is_the_newest_run_that_delivered(tmp_path, monkeypatch):
    runs = (json.dumps([{"databaseId": 91, "updatedAt": _ago(300)}, {"databaseId": 90, "updatedAt": _ago(600)}]), 0)
    calls = _run_cancel(tmp_path, monkeypatch, **{"--status success": runs, "run view 91 --repo": (SKIPPED_ROLLOUT, 0)})
    assert _cancels(calls) == ["run cancel 2", "run cancel 7"]


def test_the_deadline_holds_during_the_delivery_scan(tmp_path, monkeypatch):
    calls = _run_cancel(tmp_path, monkeypatch, deadline_after_calls=2)
    assert len(calls) == 2 and _cancels(calls) == []


def test_the_deadline_holds_before_each_candidate(tmp_path, monkeypatch, capsys):
    calls = _run_cancel(tmp_path, monkeypatch, deadline_after_calls=4)
    # The window and the queue were read; no candidate was looked at.
    assert len(calls) == 4 and not any("compare/" in call for call in calls)
    assert "out of time; leaving the remaining runs alone" in capsys.readouterr().out


def test_a_deploy_is_not_cancelled_without_time_to_cancel_its_ci_too(tmp_path, monkeypatch, capsys):
    # Nine calls read the window, the queue and the candidate; two cancels need
    # two calls' worth of time, and only half of one is left.
    calls = _run_cancel(tmp_path, monkeypatch, deadline_after_calls=10)
    assert len(calls) == 9 and _cancels(calls) == []
    assert "not enough time left to cancel a deploy and its CI" in capsys.readouterr().out


def test_the_deadline_caps_each_call(tmp_path, monkeypatch):
    # With time for the pair checked but the CI cancel out of time, the deploy
    # is cancelled and the CI call never runs past the deadline.
    # Twice this fits the 50 s the clock leaves, and no real call nears it.
    monkeypatch.setattr(superseded, "GH_TIMEOUT_SECONDS", 20)
    calls = _run_cancel(tmp_path, monkeypatch, deadline_after_calls=10)
    assert _cancels(calls) == ["run cancel 2"]


def test_cancel_older_leaves_the_ci_when_the_deploy_cancel_fails(tmp_path, monkeypatch):
    calls = _run_cancel(tmp_path, monkeypatch, **{"run cancel 2 --repo": ("", 1)})
    assert _cancels(calls) == ["run cancel 2"]


def test_cancel_older_always_exits_zero_and_says_why(tmp_path, monkeypatch, capsys):
    _fake_gh(tmp_path, monkeypatch, exit_code=1)
    assert superseded.main(CANCEL_ARGS) == 0

    def broken(*args: object) -> list[str]:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(superseded, "cancel_older", broken)
    assert superseded.main(CANCEL_ARGS) == 0
    assert "::warning::superseded_deploy cancel-older stopped: RuntimeError: unexpected" in capsys.readouterr().out


def test_the_other_modes_still_need_a_head():
    with pytest.raises(SystemExit):
        superseded.main(["--repo", "o/r", "--base", "aaa"])
    with pytest.raises(SystemExit):
        superseded.main(["--mode", "ancestry", "--repo", "o/r", "--base", "aaa"])


def test_the_cancel_job_runs_beside_the_deploy_and_never_fails_its_run():
    entry = yaml.safe_load(WORKFLOW.read_text())
    jobs = entry["jobs"]
    job = jobs["cancel-superseded"]
    # A push only: a manual dispatch supersedes nothing.
    assert job["if"] == "github.repository == 'Lore-Hex/quill-router' && github.event_name == 'push'"
    # The only job that may cancel runs; the workflow's own token stays read-only.
    assert job["permissions"] == {"actions": "write", "contents": "read"}
    assert entry["permissions"]["actions"] == "read"
    assert all(name == "cancel-superseded" or "actions" not in other.get("permissions", {})
               or other["permissions"]["actions"] == "read" for name, other in jobs.items())
    # Nothing waits for it, and it waits for nothing.
    assert "needs" not in job
    for name, other in jobs.items():
        needs = other.get("needs", [])
        assert "cancel-superseded" not in ([needs] if isinstance(needs, str) else needs), name
    run = next(step["run"] for step in job["steps"] if "run" in step)
    assert "superseded_deploy.py --mode cancel-older" in run
    assert '--base "${GITHUB_SHA}"' in run
    # A failed job fails the run, and reconcile_cloud_releases.py reads a
    # failed run as an undelivered release: the job continues on error (a
    # failed step, checkout or runner), the step cannot fail, and every gh call
    # is capped at the deadline, inside the timeout with room for the checkout.
    assert job["continue-on-error"] is True
    # A job that times out is cancelled, which continue-on-error does not
    # cover; each step's own timeout makes a hang a step failure first.
    steps = job["steps"]
    assert all(isinstance(step.get("timeout-minutes"), int) for step in steps)
    assert sum(step["timeout-minutes"] for step in steps) < job["timeout-minutes"]
    script_step = next(step for step in steps if "run" in step)
    assert script_step["timeout-minutes"] * 60 >= superseded.CANCEL_DEADLINE_SECONDS + 60
    assert run.rstrip().endswith('|| echo "::warning::cancel-older exited non-zero; nothing was cancelled after that point"')
    assert job["timeout-minutes"] * 60 >= superseded.CANCEL_DEADLINE_SECONDS + 120
    checkout = job["steps"][0]
    assert checkout["with"]["sparse-checkout"] == "scripts/deploy/superseded_deploy.py"


def test_ci_names_its_test_shards_as_cancel_older_reads_them():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    # No `name:`, so GitHub names each shard "test (N)" from the matrix.
    assert "name" not in jobs["test"]
    assert list(jobs["test"]["strategy"]["matrix"]) == ["shard"]
    assert superseded._TEST_SHARD_PREFIX == "test ("
    # And the delivery set is the cloud reconciler's.
    from scripts.deploy.reconcile_cloud_releases import REQUIRED_JOBS

    assert superseded._DELIVERY_JOBS == REQUIRED_JOBS
    # Every job deploy.yml runs before the reusable rollout, its own canceller included.
    assert superseded._PREPARATION_JOBS == set(yaml.safe_load(WORKFLOW.read_text())["jobs"]) - {"rollout", "public-docs"}
    # A public publisher can mutate production; never cancel it as preparation.
    assert not superseded.preparing([{"name": "public-docs / deploy-public-docs", "conclusion": None}])
