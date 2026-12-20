"""The apply workflow applies a plan only of infrastructure that main still has.

A run applies the commit that it was started for. One of an earlier commit,
that waited behind another or was started again, has what a later change took
out, and its plan would put that back. scripts/deploy/check_apply_is_of_main.py
refuses it, after each plan is made and before that plan is applied, by the
files that the plan is made from: a later commit that changes none of them
refuses nothing. A run that it refuses looks for the run that the later
change's push started, and starts that run again where it has ended otherwise
than in success, since it may never apply what main has. It starts no other
run.

The repositories here are real ones, in a temporary folder: an origin, an
author who pushes main to it, and a shallow checkout below a working folder,
as the job has it. `gh` is never GitHub's here: a run of the script finds a
stand-in that writes down what it was asked and answers as the test says, or,
where the test says so, no `gh` at all."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from infra.tools import release_scope
from infra.tools.release_scope import TOKENS
from scripts.deploy import check_apply_is_of_main as check

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy" / "check_apply_is_of_main.py"
WORKFLOW = ROOT / ".github" / "workflows" / "infra-apply.yml"
CALL = 'python3 src/scripts/deploy/check_apply_is_of_main.py src "$GITHUB_REPOSITORY"'
REPOSITORY = "example-owner/example-repository"
LISTED = [
    "run", "list", "--repo", REPOSITORY, "--workflow", "infra-apply.yml", "--branch", "main",
    "--event", "push", "--limit", "1", "--json", "databaseId,headSha,status,conclusion",
]
RUN = 4242
STARTED = ["run", "rerun", str(RUN), "--repo", REPOSITORY]
AGAIN = "gh " + " ".join(STARTED)
SEE = (
    "See whether a run of this workflow that a push to main started is of what main has at these paths, "
    "and has applied it or has not ended. If one is and has ended without applying it, start that run "
    f"again: gh run rerun ID --repo {REPOSITORY}\n"
    "A run that is started again is of the commit that it was of, restricted as that commit's title "
    "restricts it. If no push made a run of what main has, infra/README.md says what applies it.\n"
)
# The stand-in answers the list of runs with what the test gives it, and each of the two
# commands with the exit that the test gives it.
FAKE_GH = """import json, os, sys
with open(os.environ["FAKE_GH_ASKED"], "a", encoding="utf-8") as asked:
    asked.write(json.dumps(sys.argv[1:]) + "\\n")
exits = json.loads(os.environ["FAKE_GH_EXITS"])
if sys.argv[2] == "list":
    sys.stdout.write(os.environ["FAKE_GH_LISTED"])
else:
    sys.stdout.write("a line of gh's\\n")
sys.stderr.write("a complaint of gh's\\n")
sys.exit(exits[sys.argv[2]])
"""
MARKETS = "sites/token-exchange/markets.json"
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    # And no file of the developer's that says what git leaves out of an `add`: without a
    # configuration git still reads one below the home folder.
    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.excludesFile", "GIT_CONFIG_VALUE_0": os.devnull,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _git(where: Path, *args: str) -> str:
    # Nothing of git's own from the machine's environment: an index, a folder or a work tree
    # that it names (GIT_INDEX_FILE, GIT_DIR, as inside a hook) would be the one written to.
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    done = subprocess.run(  # noqa: S603 - fixed arguments in a temporary repository
        ["git", "-C", str(where), *args],  # noqa: S607
        check=True, capture_output=True, text=True, env={**inherited, **GIT_ENV},
    )
    return done.stdout.strip()


class Repositories:
    """An origin whose main has the workflow's paths and a file outside them."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.origin = tmp_path / "origin.git"
        self.origin.mkdir()
        _git(self.origin, "init", "--quiet", "--bare", "--initial-branch=main")
        # As GitHub does, it gives a commit that is asked for by its id.
        _git(self.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.author = tmp_path / "author"
        self.author.mkdir()
        _git(self.author, "init", "--quiet", "--initial-branch=main")
        _git(self.author, "remote", "add", "origin", self.origin.as_uri())
        self.first = self.commit({
            "infra/nodes.tf": "nodes = [17, 18]\n", "infra/tools/mask.py": "pass\n",
            MARKETS: "[]\n", "src/app.py": "pass\n",
        })

    def commit(self, files: dict[str, str | None]) -> str:
        """Main moves: the author writes (or, for None, removes) the files and pushes."""
        for name, text in files.items():
            path = self.author / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        _git(self.author, "add", "--all")
        _git(self.author, "commit", "--quiet", "--allow-empty", "-m", "a change")
        _git(self.author, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        return _git(self.author, "rev-parse", "HEAD")

    def checkout(self, name: str = "work") -> Path:
        """The job's: a shallow checkout of main as it is now, at src below a working folder."""
        work = self.tmp_path / name
        work.mkdir()
        _git(work, "clone", "--quiet", "--depth=1", self.origin.as_uri(), "src")
        return work


def listed(sha: str, status: str = "completed", conclusion: str = "failure", run: object = RUN) -> str:
    """gh's list of one run, as it prints it."""
    return json.dumps([{"conclusion": conclusion, "databaseId": run, "headSha": sha, "status": status}])


class Ran:
    """One run of the script: how it ended, and what it asked gh for."""

    def __init__(self, done: subprocess.CompletedProcess[str], asked: list[list[str]]) -> None:
        self.returncode, self.stdout, self.stderr, self.asked = done.returncode, done.stdout, done.stderr, asked


def _run(work: Path, *args: str, runs: str | None = "[]", list_exits: int = 0, rerun_exits: int = 0) -> Ran:
    """Run the script as the job does. gh is a stand-in that lists `runs` and
    exits as told, or, where `runs` is None, is not there at all."""
    bin_dir = work / f"bin-{len(list(work.iterdir()))}"
    bin_dir.mkdir()
    git = shutil.which("git")
    assert git, "the script asks git"
    (bin_dir / "git").symlink_to(git)
    asked_file = bin_dir / "asked.jsonl"
    if runs is not None:
        (bin_dir / "fake_gh.py").write_text(FAKE_GH, encoding="utf-8")
        gh = bin_dir / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{bin_dir / "fake_gh.py"}" "$@"\n', encoding="utf-8")
        gh.chmod(0o700)
    done = subprocess.run(  # noqa: S603 - the repository's script on a temporary repository
        [sys.executable, "-B", str(SCRIPT), *(args or ("src", REPOSITORY))], cwd=work, capture_output=True, text=True,
        # Nothing of the machine's own path: only this git, and this gh or none. And no repository
        # but one below the working folder: git looks for one in every folder above the one it is
        # asked in, and the folder that a test is given can be inside a checkout of this repository.
        env={**GIT_ENV, "PATH": str(bin_dir), "FAKE_GH_ASKED": str(asked_file), "FAKE_GH_LISTED": runs or "",
             "FAKE_GH_EXITS": json.dumps({"list": list_exits, "rerun": rerun_exits}),
             "GIT_CEILING_DIRECTORIES": str(work.resolve())},
    )
    asked = [json.loads(line) for line in asked_file.read_text(encoding="utf-8").splitlines()] if asked_file.exists() else []
    return Ran(done, asked)


@pytest.fixture
def repositories(tmp_path: Path) -> Repositories:
    return Repositories(tmp_path)


def test_a_run_of_mains_commit_applies(repositories: Repositories) -> None:
    work = repositories.checkout()
    passed = _run(work)
    assert passed.returncode == 0, passed.stderr
    first = repositories.first
    assert passed.stdout == f"This run, of {first}, has at these paths what main has at {first}.\n"
    assert passed.stderr == ""
    assert passed.asked == []


def test_a_later_commit_that_changes_none_of_the_paths_refuses_nothing(repositories: Repositories) -> None:
    """Most commits of main change no infrastructure and start no run of the
    workflow. A run that one of them overtook is still the one that applies
    what main has, and nothing else would. Paths beside the workflow's, whose
    names only begin as they do, are such changes too."""
    work = repositories.checkout()
    later = repositories.commit({
        "src/app.py": "print()\n", "infrastructure/other.tf": "x\n", "infra.md": "x\n",
        "sites/token-exchange/markets.json.bak": "{}\n", "sites/other/markets.json": "{}\n",
    })
    passed = _run(work)
    assert passed.returncode == 0, passed.stderr
    assert passed.stdout == f"This run, of {repositories.first}, has at these paths what main has at {later}.\n"
    assert passed.asked == []


@pytest.mark.parametrize(("files", "path"), [
    pytest.param({"infra/nodes.tf": "nodes = [18]\n"}, "infra", id="an-entry-taken-out"),
    pytest.param({"infra/more/new.tf": "x\n"}, "infra", id="a-file-added-below"),
    pytest.param({"infra/tools/mask.py": None}, "infra", id="a-file-removed"),
    pytest.param({MARKETS: "[1]\n"}, MARKETS, id="the-file-outside-the-root"),
])
def test_a_later_change_of_a_path_refuses_the_run(
    repositories: Repositories, files: dict[str, str | None], path: str,
) -> None:
    """The removal of a machine is such a change: a run of a commit that still
    names the machine applies nothing once the removal's change is on main.
    The later change's own run had ended without applying it, cancelled as a
    run is that loses the group's waiting place, and is started again."""
    work = repositories.checkout()
    later = repositories.commit(files)
    refused = _run(work, runs=listed(later, conclusion="cancelled"))
    assert refused.returncode == 1
    assert refused.stdout == ""
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {repositories.first}, and main, at {later}, "
        f"has since changed {path}.\n"
        f"This plan is not applied. Main's own run, {RUN} of {later}, had ended (cancelled) and was started again, "
        "to apply what main has.\n"
        f"If that run is cancelled before it starts, start it again: {AGAIN}\n"
    )
    # It read the newest run that a push to main started, and started that one again: nothing else.
    assert refused.asked == [LISTED, STARTED]
    # A run of main's commit, started after it, is not refused, and asks gh nothing.
    after = _run(repositories.checkout("later"))
    assert after.returncode == 0 and after.asked == []


def test_mains_own_run_is_known_by_what_it_plans_from(repositories: Repositories) -> None:
    """Main moves every hour by commits that change no infrastructure, and
    none of them starts a run. Main's own run is of the last commit that
    changed the paths: it has at them what main has, whatever main's newest
    commit is, and it is the one that is started again."""
    work = repositories.checkout()
    change = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    newest = repositories.commit({"src/app.py": "print()\n"})
    refused = _run(work, runs=listed(change, conclusion="failure"))
    assert refused.returncode == 1 and refused.asked == [LISTED, STARTED]
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {repositories.first}, and main, at {newest}, "
        "has since changed infra.\n"
        f"This plan is not applied. Main's own run, {RUN} of {change}, had ended (failure) and was started again, "
        "to apply what main has.\n"
        f"If that run is cancelled before it starts, start it again: {AGAIN}\n"
    )


@pytest.mark.parametrize("status", ["queued", "in_progress", "pending", "waiting", "requested"])
def test_a_run_of_mains_that_has_not_ended_is_left_to_come(repositories: Repositories, status: str) -> None:
    """It comes to this check itself. Nothing is started beside it: a run
    that joined the group now would take the waiting place that it may have."""
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    refused = _run(work, runs=listed(later, status=status, conclusion=""))
    assert refused.returncode == 1 and refused.asked == [LISTED]
    assert refused.stderr.splitlines()[1:] == [
        f"This plan is not applied. Main's own run, {RUN} of {later}, has not ended ({status}): nothing was started.",
        f"If that run is cancelled before it starts, start it again: {AGAIN}",
    ]


def test_a_run_of_mains_that_ended_in_success_has_applied_it(repositories: Repositories) -> None:
    """A run that somebody starts again long after its change was applied, and
    after main's later change was applied too, starts nothing."""
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    refused = _run(work, runs=listed(later, conclusion="success"))
    assert refused.returncode == 1 and refused.asked == [LISTED]
    assert refused.stderr.splitlines()[1:] == [
        f"This plan is not applied. Main's own run, {RUN} of {later}, ended in success: nothing was started.",
    ]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "startup_failure", "skipped", ""])
def test_a_run_of_mains_that_ended_otherwise_is_started_again(repositories: Repositories, conclusion: str) -> None:
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    refused = _run(work, runs=listed(later, conclusion=conclusion))
    assert refused.returncode == 1 and refused.asked == [LISTED, STARTED]
    assert f"had ended ({conclusion or 'no conclusion'}) and was started again" in refused.stderr


def test_a_run_that_is_not_of_what_main_has_is_not_started(repositories: Repositories) -> None:
    """GitHub lists a run some time after its push, and a push can make none.
    Until main's own run is listed, the newest that a push started is of an
    earlier change: of this run's own commit here. Starting that again would
    apply nothing, and it is not main's."""
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    for sha, conclusion in ((repositories.first, "success"), (repositories.first, "cancelled")):
        refused = _run(work, runs=listed(sha, conclusion=conclusion))
        assert refused.returncode == 1 and refused.asked == [LISTED]
        assert refused.stderr == (
            f"Refusing automated Terraform apply: this run is of {repositories.first}, and main, at {later}, "
            "has since changed infra.\n"
            f"This plan is not applied. Run {RUN}, the newest that a push to main started, is of {sha}, "
            "which has not at these paths what main has, so nothing was started.\n" + SEE
        )
    # And where no push has started any.
    none = _run(work, runs="[]")
    assert none.returncode == 1 and none.asked == [LISTED]
    assert none.stderr.splitlines()[1:] == [
        "This plan is not applied. No run of this workflow that a push to main started is listed, "
        "so nothing was started.", *SEE.splitlines(),
    ]


def test_a_run_whose_commit_the_repository_does_not_give_is_not_started(repositories: Repositories) -> None:
    work = repositories.checkout()
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    unknown = "1" * 40
    refused = _run(work, runs=listed(unknown))
    assert refused.returncode == 1 and refused.asked == [LISTED]
    assert refused.stderr.splitlines()[1:] == [
        f"This plan is not applied, and run {RUN}, the newest that a push to main started, could not be "
        "compared with main: git fetch did not answer (CalledProcessError). Nothing was started.",
        *SEE.splitlines(),
    ]


@pytest.mark.parametrize(("runs", "list_exits", "why"), [
    pytest.param("[]", 1, "gh exited 1", id="gh-refuses"),
    pytest.param("[]", 4, "gh exited 4", id="gh-is-not-allowed"),
    pytest.param(None, 0, "gh did not answer (FileNotFoundError)", id="no-gh"),
    pytest.param("", 0, "gh's list of runs is not JSON", id="nothing-printed"),
    pytest.param("a line of gh's\n", 0, "gh's list of runs is not JSON", id="not-json"),
    pytest.param("{}", 0, "gh's list of runs is not one run", id="an-object"),
    pytest.param("[[]]", 0, "gh's list of runs is not one run", id="a-list-in-the-list"),
    pytest.param(json.dumps([{}]), 0, "gh's list of runs is not one run", id="a-run-with-nothing"),
])
def test_a_list_of_runs_that_cannot_be_read_starts_nothing(
    repositories: Repositories, runs: str | None, list_exits: int, why: str,
) -> None:
    """The refusal stands whatever gh answers, and says what a person looks
    for. Nothing is started on an answer that is not one run."""
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    refused = _run(work, runs=runs, list_exits=list_exits)
    assert refused.returncode == 1 and refused.stdout == ""
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {repositories.first}, and main, at {later}, "
        "has since changed infra.\n"
        f"This plan is not applied, and main's own run could not be looked for: {why}.\n" + SEE
    )
    assert refused.asked == ([] if runs is None else [LISTED])


@pytest.mark.parametrize("row", [
    pytest.param({"databaseId": str(RUN)}, id="an-id-that-is-text"),
    pytest.param({"databaseId": True}, id="an-id-that-is-true"),
    pytest.param({"databaseId": 0}, id="an-id-of-zero"),
    pytest.param({"databaseId": -RUN}, id="an-id-below-zero"),
    pytest.param({"databaseId": 1.5}, id="an-id-that-is-no-whole-number"),
    pytest.param({"headSha": None}, id="no-commit"),
    pytest.param({"headSha": "main"}, id="a-name-for-a-commit"),
    pytest.param({"headSha": "--upload-pack=x"}, id="an-option-for-a-commit"),
    pytest.param({"status": ""}, id="no-status"),
    pytest.param({"status": None}, id="a-status-of-nothing"),
    pytest.param({"conclusion": 1}, id="a-conclusion-that-is-a-number"),
])
def test_a_run_that_is_not_listed_as_gh_lists_one_starts_nothing(
    repositories: Repositories, row: dict[str, object],
) -> None:
    """What is passed on to git and to gh is a commit's id and a run's number,
    and nothing that either could read as something else."""
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    whole = {"conclusion": "failure", "databaseId": RUN, "headSha": later, "status": "completed", **row}
    refused = _run(work, runs=json.dumps([whole]))
    assert refused.returncode == 1 and refused.asked == [LISTED]
    assert "main's own run could not be looked for: gh's list of runs is not one run.\n" in refused.stderr
    # Two runs are not one either: the command asks for one.
    two = _run(work, runs=json.dumps([whole | {"databaseId": RUN, "headSha": later, "status": "completed",
                                               "conclusion": "failure"}] * 2))
    assert two.asked == [LISTED] and "is not one run" in two.stderr
    # A run that has not ended is listed with no conclusion at all, or an empty one.
    for conclusion in (None, ""):
        waiting = _run(work, runs=json.dumps([{"conclusion": conclusion, "databaseId": RUN, "headSha": later,
                                               "status": "queued"}]))
        assert waiting.asked == [LISTED] and "has not ended (queued)" in waiting.stderr


@pytest.mark.parametrize(("rerun_exits", "why"), [
    pytest.param(1, "gh exited 1", id="gh-refuses"),
    pytest.param(4, "gh exited 4", id="gh-is-not-allowed"),
])
def test_a_run_that_cannot_be_started_again_is_said_so(repositories: Repositories, rerun_exits: int, why: str) -> None:
    """It does not say that main's own run will apply what main has when it
    is not known to have been started again, nor that it will not: gh can
    fail after the run was started, and somebody else can have started it."""
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    refused = _run(work, runs=listed(later), rerun_exits=rerun_exits)
    assert refused.returncode == 1 and refused.stdout == ""
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {repositories.first}, and main, at {later}, "
        "has since changed infra.\n"
        f"This plan is not applied, and it is not known that main's own run, {RUN} of {later}, was started again: "
        f"{why}.\n"
        f"See whether that run has applied what main has or has not ended. If neither, start it again: {AGAIN}\n"
    )
    assert refused.asked == [LISTED, STARTED]


def test_the_plan_of_a_retry_is_all_that_a_refusal_speaks_of(repositories: Repositories) -> None:
    """The workflow's one retry plans again after a first apply that wrote a
    part. A refusal of that second plan says nothing of what the first apply
    did: only that this plan is not applied."""
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    for refused in (_run(work), _run(work, list_exits=1), _run(work, runs=listed(later)),
                    _run(work, runs=listed(later), rerun_exits=1), _run(work, runs=listed(later, "queued", "")),
                    _run(work, runs=listed(later, conclusion="success")), _run(work, runs=listed(repositories.first))):
        assert refused.stderr.count("This plan is not applied") == 1
        assert "Nothing is applied" not in refused.stderr and "applies nothing" not in refused.stderr


def test_both_paths_changed_are_both_named(repositories: Repositories) -> None:
    work = repositories.checkout()
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n", MARKETS: "[1]\n"})
    refused = _run(work)
    assert refused.returncode == 1 and f"has since changed infra, {MARKETS}.\n" in refused.stderr
    assert refused.asked == [LISTED]


def test_a_file_made_executable_is_a_change(repositories: Repositories) -> None:
    """The root is compared as the tree that git has for it, which holds the
    mode of each file below it as well as its bytes. The one file outside the
    root is compared as its bytes alone: its own mode is in no object of its
    own, and Terraform reads only its text."""
    work = repositories.checkout()
    (repositories.author / "infra" / "tools" / "mask.py").chmod(0o755)
    later = repositories.commit({})
    assert _git(repositories.author, "diff", "--summary", repositories.first, later) == (
        "mode change 100644 => 100755 infra/tools/mask.py"
    )
    assert _run(work).returncode == 1
    outside = repositories.checkout("outside")
    (repositories.author / MARKETS).chmod(0o755)
    last = repositories.commit({})
    assert _git(repositories.author, "diff", "--summary", later, last) == f"mode change 100644 => 100755 {MARKETS}"
    passed = _run(outside)
    assert passed.returncode == 0 and passed.asked == []


def test_main_put_back_as_the_run_has_it_is_what_the_run_applies(repositories: Repositories) -> None:
    """A change that is reverted leaves main with the paths that an earlier run
    has: that run's plan is the plan of main's commit, and it is applied."""
    work = repositories.checkout()
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    assert _run(work).returncode == 1
    back = repositories.commit({"infra/nodes.tf": "nodes = [17, 18]\n"})
    passed = _run(work)
    assert passed.returncode == 0, passed.stderr
    assert passed.stdout == f"This run, of {repositories.first}, has at these paths what main has at {back}.\n"


def test_the_commits_are_compared_and_not_the_work_tree(repositories: Repositories) -> None:
    """The job leaves files in its checkout before the check, the saved plan
    among them, and a step could edit one. What is compared is what was
    committed."""
    work = repositories.checkout()
    (work / "src" / "infra" / "nodes.tf").write_text("masked\n", encoding="utf-8")
    (work / "src" / "infra" / "tfplan").write_text("a plan\n", encoding="utf-8")
    assert _run(work).returncode == 0
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    (work / "src" / "infra" / "nodes.tf").write_text("nodes = [18]\n", encoding="utf-8")
    assert _run(work).returncode == 1


def test_a_main_that_cannot_be_read_refuses(repositories: Repositories, tmp_path: Path) -> None:
    work = repositories.checkout()
    assert _run(work).returncode == 0
    # Main lacks one of the paths: there is nothing to compare it with.
    repositories.commit({MARKETS: None})
    lacking = _run(work)
    assert lacking.returncode == 1 and lacking.stdout == ""
    assert "main could not be compared with this run: git rev-parse did not answer" in lacking.stderr
    # What main has is not known, so no run is looked for, and the text says so.
    assert lacking.stderr.endswith("This plan is not applied, and no run was looked for or started.\n")
    assert lacking.asked == []
    # The repository has no main.
    _git(repositories.origin, "branch", "--quiet", "-m", "main", "trunk")
    gone = _run(work)
    assert gone.returncode == 1 and gone.stdout == "" and gone.asked == []
    assert "main could not be compared with this run: git fetch did not answer" in gone.stderr
    # The repository does not answer.
    repositories.origin.rename(tmp_path / "moved.git")
    unreachable = _run(work)
    assert unreachable.returncode == 1 and "git fetch did not answer" in unreachable.stderr
    assert unreachable.asked == []


def test_a_folder_that_is_no_checkout_refuses(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    refused = _run(tmp_path)
    assert refused.returncode == 1 and refused.stdout == "" and refused.asked == []
    assert "main could not be compared with this run: git rev-parse did not answer" in refused.stderr


def test_no_run_here_finds_a_repository_above_its_working_folder(repositories: Repositories) -> None:
    """The folder that pytest gives a test can be inside a checkout, of this
    repository if `--basetemp` says so. git looks for a repository in every
    folder above the one it is asked in, so a run of the script on a folder
    that is no checkout would find that one, fetch into it, and pass. Every
    run here is kept below its working folder: the folder inside a
    repository that has main and an origin is still no checkout."""
    work = repositories.author / "inner"
    (work / "src").mkdir(parents=True)
    assert _git(work / "src", "rev-parse", "--verify", "HEAD") == repositories.first
    refused = _run(work)
    assert refused.returncode == 1 and refused.stdout == "" and refused.asked == []
    assert "main could not be compared with this run: git rev-parse did not answer" in refused.stderr
    # The repository above was asked nothing: nothing was fetched into it.
    assert not (repositories.author / ".git" / "FETCH_HEAD").exists()


def test_no_fixture_writes_to_an_index_that_the_environment_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """git takes its index from the environment where that names one, as it
    does inside a hook. A fixture's `git add` would then be written to that
    index, which is the developer's, with the fixture's files in it. No git
    of a fixture's or of a run's has anything of git's from the environment."""
    theirs = tmp_path / "theirs" / "index"
    theirs.parent.mkdir()
    monkeypatch.setenv("GIT_INDEX_FILE", str(theirs))
    ours = tmp_path / "ours"
    ours.mkdir()
    repositories = Repositories(ours)
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    passed = _run(repositories.checkout())
    assert passed.returncode == 0, passed.stderr
    assert passed.stdout == f"This run, of {later}, has at these paths what main has at {later}.\n"
    assert not theirs.exists()


def test_no_fixture_leaves_out_a_file_that_the_developers_ignore_file_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """git reads a list of files to leave out of an `add` from below the home
    folder, also where it is told to read no configuration. With `*.tf` there
    a fixture's first commit would lack the root's file, the later commit
    that changes it would change nothing, and a run that must be refused
    would pass. No git of a fixture's reads that list."""
    home = tmp_path / "home"
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".config" / "git" / "ignore").write_text("*.tf\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    ours = tmp_path / "ours"
    ours.mkdir()
    repositories = Repositories(ours)
    assert "infra/nodes.tf" in _git(repositories.author, "ls-files").splitlines()
    work = repositories.checkout()
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    assert _run(work).returncode == 1


@pytest.mark.parametrize("args", [
    ("src",), ("src", REPOSITORY, "more"), ("--help",), ("",),
    # The second is a repository's name and nothing that gh could read as an option or as another host's.
    ("src", ""), ("src", "repository"), ("src", "-R/x"), ("src", "--repo=a/b"), ("src", "a/b/c"), ("src", "a/"),
    ("src", "/b"), ("src", "a b/c"), ("src", "a/b\n"), ("src", "host.example/a/b"), ("src", "a/-b"),
])
def test_it_takes_the_checkout_and_the_repository_and_nothing_else(
    repositories: Repositories, args: tuple[str, ...],
) -> None:
    """Whatever else it is given, it compares nothing and asks gh nothing: also
    when main has moved, where a run with the right arguments would look for
    main's own run."""
    work = repositories.checkout()
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    refused = _run(work, *args)
    assert refused.returncode == 1 and refused.stdout == "" and refused.asked == []
    assert refused.stderr == "usage: check_apply_is_of_main.py CHECKOUT OWNER/REPOSITORY\n"
    assert check.main([]) == 1
    assert check.REPOSITORY.fullmatch("Lore-Hex/quill-router")


@pytest.mark.parametrize("answer", ["", "main", "1" * 39, "1" * 41, "A" * 40, "１" * 40, "1" * 40 + "\n" + "2" * 40])
def test_an_answer_that_is_not_one_object_is_not_taken(answer: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "git", lambda checkout, *args: answer)
    with pytest.raises(check.Unread, match="is not one object"):
        check.object_of("src", "HEAD^{commit}")


def _workflow() -> dict[object, object]:
    loaded: dict[object, object] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return loaded


def test_the_paths_compared_are_those_that_start_the_workflow() -> None:
    """A run is started by a change of these paths and of no other. And they
    are what a plan is made from: the root, and each file outside it that the
    root reads."""
    workflow = _workflow()
    # YAML 1.1 reads the key `on` as true.
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    started_by = [path.removesuffix("/**") for path in triggers["push"]["paths"]]
    assert tuple(started_by) == check.PATHS
    assert triggers["pull_request"]["paths"] == triggers["push"]["paths"]
    assert triggers["push"]["branches"] == ["main"]
    read = set()
    for source in sorted((ROOT / "infra").rglob("*.tf")):
        for outside in re.findall(r'\$\{path\.(?:module|root|cwd)\}/\.\./([^"]*)"', source.read_text(encoding="utf-8")):
            read.add(outside)
    assert read == {MARKETS}
    assert read <= set(check.PATHS)


def test_the_workflow_asks_after_each_plan_and_before_each_apply() -> None:
    """The check is one of the guards that every plan passes: inside
    guard_plan, which runs after a plan is made and right before it is applied,
    for the first apply and for the one retry. It is the first of the guards:
    a plan of what main no longer has can be one that the guard against
    deletions or a restricted release's refuses as well, and a run that one
    of those refused first would end having looked for nothing. The
    autoscaler's stays the last."""
    jobs = _workflow()["jobs"]
    assert isinstance(jobs, dict)
    steps = jobs["apply"]["steps"]
    step = next(s for s in steps if s.get("name") == "Apply reviewed plan")
    assert "if" not in step and "continue-on-error" not in step
    lines = [line.strip() for line in step["run"].splitlines()]
    assert lines.count(CALL) == 1
    guards = lines[lines.index("guard_plan() {") + 1 : lines.index("}")]
    commands = [line for line in guards if line and not line.startswith("#")]
    deletions = "terraform -chdir=src/infra show -json tfplan | python3 src/scripts/deploy/check_terraform_plan.py"
    autoscaler = (
        "terraform -chdir=src/infra show -json tfplan | (cd src && python3 -m scripts.deploy.check_gateway_autoscaler_plan)"
    )
    assert commands.index(CALL) == 0 and commands[1] == deletions and commands[-1] == autoscaler
    # Every other guard reads the plan, and so does nothing that this one asks about.
    assert all("tfplan" in line for line in commands[1:] if not line.startswith(("if ", "fi")))
    # A guard that refuses ends the step there: the step's shell stops at the
    # first command that fails, and nothing in the function turns that off
    # or returns.
    assert step["shell"] == "bash" and lines[0] == "set -euo pipefail"
    assert not any(line.split()[0] in ("return", "exit", "set", "trap") for line in commands)
    # Each plan that is applied passed the guards after it was made.
    order = [
        line.split(" 2>&1")[0] for line in lines
        if line in ("guard_plan", "terraform -chdir=src/infra plan -out=tfplan")
        or line.startswith("terraform -chdir=src/infra apply tfplan")
    ]
    assert order == [
        "guard_plan", "terraform -chdir=src/infra apply tfplan",
        "terraform -chdir=src/infra plan -out=tfplan", "guard_plan", "terraform -chdir=src/infra apply tfplan",
    ]
    # The plan that the first guards pass is the one made by the step before.
    names = [s.get("name") for s in steps]
    assert names.index("Plan static infrastructure") < names.index("Apply reviewed plan")
    # The checkout that the script asks is the job's own, of the run's commit:
    # no step names another, and it keeps the credentials that a fetch needs.
    checkout = steps[0]
    assert checkout["uses"].startswith("actions/checkout@") and checkout["with"] == {"path": "src"}


def test_the_run_that_is_started_again_is_a_pushs_own() -> None:
    """What the script asks gh for is the newest run of this workflow, by its
    file's name, that a push to main started, and then that run again by its
    number. It asks for no run of another kind: the script has no word of a
    dispatch. The job may ask: it has the permission that reading the runs
    and starting one again need, and the step has the token."""
    assert check.listing(REPOSITORY) == ["gh", *LISTED]
    assert check.starting(REPOSITORY, RUN) == ["gh", *STARTED]
    assert check.WORKFLOW == WORKFLOW.name
    source = SCRIPT.read_text(encoding="utf-8")
    code = source[source.index('"""', 3) + 3:]
    assert code.count("gh(") == 3 and code.count("gh(listing(repository))") == 1
    assert code.count("gh(starting(repository, run.id))") == 1
    for word in ("workflow_dispatch", '"workflow", "run"', "operation=", "--ref"):
        assert word not in code, word
    workflow = _workflow()
    # A push to main starts the workflow, and the apply job runs for it.
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict) and triggers["push"]["branches"] == ["main"]
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    apply = jobs["apply"]
    assert apply["if"] == (
        "${{ github.repository == 'Lore-Hex/quill-router' && github.ref == 'refs/heads/main' && "
        "(github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && inputs.operation == 'terraform')) }}"
    )
    assert apply["permissions"] == {"contents": "read", "id-token": "write", "actions": "write"}
    step = next(s for s in apply["steps"] if s.get("name") == "Apply reviewed plan")
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}"}
    # The run that is started again waits its turn with every other apply, and cancels none that runs.
    assert workflow["concurrency"]["cancel-in-progress"] is False


def test_a_run_that_is_started_again_is_restricted_as_its_push_was() -> None:
    """A release token in the title of the pushed commit restricts the apply
    (infra/tools/release_scope.py), and only a push is restricted so. The
    check starts again a run that a push started, which reads the same title
    of the same commit from the same event. It starts no dispatch, which no
    title restricts."""
    scope = next(s for s in _workflow()["jobs"]["apply"]["steps"]  # type: ignore[index]
                 if s.get("name") == "Read the release scope from the commit title")
    assert scope["env"] == {
        "EVENT_NAME": "${{ github.event_name }}",
        "HEAD_COMMIT_MESSAGE": "${{ github.event.head_commit.message }}",
    }
    assert scope["run"] == 'python3 src/infra/tools/release_scope.py >> "$GITHUB_ENV"'
    for token, name in TOKENS.items():
        assert release_scope.scope("push", f"[{token}] a title")[name] is True
        assert not any(release_scope.scope("workflow_dispatch", f"[{token}] a title").values())
    assert LISTED[LISTED.index("--event") + 1] == "push" and LISTED[LISTED.index("--branch") + 1] == "main"


def test_the_readme_says_what_a_refused_run_starts() -> None:
    """The operating instructions say what the check does after it refuses,
    what it leaves to a person, and that it starts nothing that a title does
    not restrict as before."""
    readme = " ".join((ROOT / "infra" / "README.md").read_text(encoding="utf-8").split())
    for sentence in (
        "A run applies the commit it was started for, so `scripts/deploy/check_apply_is_of_main.py` also refuses, "
        "after each plan is made, a run whose `infra/**` or `markets.json` is not then what main has: a run of an "
        "earlier commit that waited, or that somebody started again, does not apply its plan.",
        "It is the first check of a plan, before the one against deletions and those of a restricted release "
        "(`[...-only]` in the title of the pushed commit), which can refuse such a plan as well and look for "
        "nothing.",
        "A run that this check refuses starts no new run.",
        "The later change's push started a run of its own, main's own run: the newest run of the workflow that a "
        "push to main started, where that run's commit has at these paths what main has.",
        "Before it ends, the refused run looks for that run, because it may never apply what main has: it may "
        "have lost the one waiting place of the workflow's concurrency group to a later run, or have ended at a "
        "lock.",
        "If main's own run has ended otherwise than in success, the refused run starts it again (`gh run rerun`).",
        "If it has not ended, it comes to this check itself, and if it ended in success it has applied what main "
        "has: nothing is started.",
        "A run that is started again is of the commit that it was of and by the push that it was by, so a "
        "restricted release's own run is restricted again, by its title, however often it is started: this check "
        "starts nothing that a title does not restrict as before.",
        "Where no run of what main has is listed, nothing is started and the refusal says so.",
        "GitHub lists a run some time after its push, and a push can make none (`[skip ci]` in its message).",
        "What main has is applied then as it was before this check: by the push's own run once it is there, or "
        "by the next push or a dispatch by hand (`gh workflow run infra-apply.yml --ref main -f "
        "operation=terraform`), neither of which the title of an earlier push restricts.",
        "A restricted release is merged once what was merged before it at these paths is applied.",
        "A run of an earlier change that comes to this check after the release is merged is refused, the earlier "
        "change is then in the release's plan, and the release's own check can refuse that plan: nothing is "
        "applied until a later push or a dispatch by hand applies main, as when a restricted release's check "
        "refuses for any other reason.",
        "A run can also end with nothing applied and nothing looked for: before its plan is made, because "
        "another apply holds the state's lock or a provider fails, or at this check, because main could not be "
        "read.",
        "When what stopped it is over, see whether a run of main as it is now has applied or waits. If none has, "
        "start main's own run again, by its id (`gh run rerun ID --repo Lore-Hex/quill-router`, or \"Re-run all "
        "jobs\" on its page): it is restricted as it was.",
    ):
        assert readme.count(sentence) == 1, sentence
    # Nothing of the instructions that the earlier follow-up needed is left: it started a dispatch.
    for gone in ("reverted on main", "mended there", "restricted by no title", "is asked for"):
        assert gone not in readme, gone
    # The dispatch by hand that the README names is the workflow's own, with its default operation.
    triggers = _workflow().get("on", _workflow().get(True))
    assert isinstance(triggers, dict)
    operation = triggers["workflow_dispatch"]["inputs"]["operation"]
    assert operation["default"] == "terraform" and "terraform" in operation["options"]
    # And the script's words for a person end where the README begins.
    assert check.see(REPOSITORY) + "\n" == SEE
    assert "infra/README.md says what applies it." in SEE
