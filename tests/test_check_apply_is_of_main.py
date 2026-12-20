"""The apply workflow applies a plan only of infrastructure that main still has.

A run applies the commit that it was started for. One of an earlier commit,
that waited behind another or was started again, has what a later change took
out, and its plan would put that back. scripts/deploy/check_apply_is_of_main.py
refuses it, after each plan is made and before that plan is applied, by the
files that the plan is made from: a later commit that changes none of them
refuses nothing.

The repositories here are real ones, in a temporary folder: an origin, an
author who pushes main to it, and a shallow checkout below a working folder,
as the job has it."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.deploy import check_apply_is_of_main as check

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy" / "check_apply_is_of_main.py"
WORKFLOW = ROOT / ".github" / "workflows" / "infra-apply.yml"
CALL = "python3 src/scripts/deploy/check_apply_is_of_main.py src"
MARKETS = "sites/token-exchange/markets.json"
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _git(where: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed arguments in a temporary repository
        ["git", "-C", str(where), *args],  # noqa: S607
        check=True, capture_output=True, text=True, env={**os.environ, **GIT_ENV},
    )
    return done.stdout.strip()


class Repositories:
    """An origin whose main has the workflow's paths and a file outside them."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.origin = tmp_path / "origin.git"
        self.origin.mkdir()
        _git(self.origin, "init", "--quiet", "--bare", "--initial-branch=main")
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


def _run(work: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - the repository's script on a temporary repository
        [sys.executable, str(SCRIPT), *(args or ("src",))], cwd=work, capture_output=True, text=True,
        env={**os.environ, **GIT_ENV},
    )


@pytest.fixture
def repositories(tmp_path: Path) -> Repositories:
    return Repositories(tmp_path)


def test_a_run_of_mains_commit_applies(repositories: Repositories) -> None:
    work = repositories.checkout()
    passed = _run(work)
    assert passed.returncode == 0, passed.stderr
    first = repositories.first
    assert passed.stdout == f"This run, of {first}, applies what main has at {first}.\n"
    assert passed.stderr == ""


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
    assert passed.stdout == f"This run, of {repositories.first}, applies what main has at {later}.\n"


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
    names the machine applies nothing once the removal's change is on main."""
    work = repositories.checkout()
    later = repositories.commit(files)
    refused = _run(work)
    assert refused.returncode == 1
    assert refused.stdout == ""
    assert f"this run is of {repositories.first}, and main, at {later}, has since changed {path}.\n" in refused.stderr
    assert "Nothing is applied." in refused.stderr
    # A run of main's commit, started after it, is not refused.
    assert _run(repositories.checkout("later")).returncode == 0


def test_both_paths_changed_are_both_named(repositories: Repositories) -> None:
    work = repositories.checkout()
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n", MARKETS: "[1]\n"})
    refused = _run(work)
    assert refused.returncode == 1 and f"has since changed infra, {MARKETS}.\n" in refused.stderr


def test_a_file_made_executable_is_a_change(repositories: Repositories) -> None:
    """The paths are compared as the objects that git has for them, which hold
    each file's mode as well as its bytes."""
    work = repositories.checkout()
    (repositories.author / "infra" / "tools" / "mask.py").chmod(0o755)
    later = repositories.commit({})
    assert _git(repositories.author, "diff", "--summary", repositories.first, later) == (
        "mode change 100644 => 100755 infra/tools/mask.py"
    )
    assert _run(work).returncode == 1


def test_main_put_back_as_the_run_has_it_is_what_the_run_applies(repositories: Repositories) -> None:
    """A change that is reverted leaves main with the paths that an earlier run
    has: that run's plan is the plan of main's commit, and it is applied."""
    work = repositories.checkout()
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    assert _run(work).returncode == 1
    back = repositories.commit({"infra/nodes.tf": "nodes = [17, 18]\n"})
    passed = _run(work)
    assert passed.returncode == 0, passed.stderr
    assert passed.stdout == f"This run, of {repositories.first}, applies what main has at {back}.\n"


def test_the_commits_are_compared_and_not_the_work_tree(repositories: Repositories) -> None:
    """The job edits files of its checkout before the plan (the quota contact's
    mask). What is compared is what was committed."""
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
    # The repository has no main.
    _git(repositories.origin, "branch", "--quiet", "-m", "main", "trunk")
    gone = _run(work)
    assert gone.returncode == 1 and gone.stdout == ""
    assert "main could not be compared with this run: git fetch did not answer" in gone.stderr
    # The repository does not answer.
    repositories.origin.rename(tmp_path / "moved.git")
    unreachable = _run(work)
    assert unreachable.returncode == 1 and "git fetch did not answer" in unreachable.stderr


def test_a_folder_that_is_no_checkout_refuses(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    refused = _run(tmp_path)
    assert refused.returncode == 1 and refused.stdout == ""
    assert "main could not be compared with this run: git rev-parse did not answer" in refused.stderr


@pytest.mark.parametrize("args", [("src", "more"), ("--help",), ("",)])
def test_it_takes_the_checkout_and_nothing_else(tmp_path: Path, args: tuple[str, ...]) -> None:
    refused = _run(tmp_path, *args)
    assert refused.returncode == 1 and refused.stdout == ""
    if len(args) != 1:
        assert "usage" in refused.stderr
    assert check.main([]) == 1


@pytest.mark.parametrize("answer", ["", "main", "1" * 39, "1" * 41, "A" * 40, "１" * 40, "1" * 40 + "\n" + "2" * 40])
def test_an_answer_that_is_not_one_object_is_not_taken(answer: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "git", lambda checkout, *args: answer)
    with pytest.raises(check.Unread, match="is not one object"):
        check.object_of("src", "HEAD^{commit}")


def _workflow() -> dict[object, object]:
    loaded: dict[object, object] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return loaded


def test_the_paths_compared_are_those_that_start_the_workflow() -> None:
    """A run is started by a change of these paths and of no other, so main can
    differ from a run in them only where a later run exists to apply it. And
    they are what a plan is made from: the root, and each file outside it that
    the root reads."""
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
    for the first apply and for the one retry. It comes after the guard against
    deletions and before the autoscaler's, which stays the last."""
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
    assert commands.index(deletions) < commands.index(CALL) == len(commands) - 2
    # Unconditional: no `if` of the guards is open where it stands.
    before = guards[: guards.index(CALL)]
    assert sum(line.startswith("if ") for line in before) == before.count("fi")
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
