"""The apply workflow applies a plan only of infrastructure that main still has.

A run applies the commit that it was started for. One of an earlier commit,
that waited behind another or was started again, has what a later change took
out, and its plan would put that back. scripts/deploy/check_apply_is_of_main.py
refuses it, after each plan is made and before that plan is applied, by the
files that the plan is made from: a later commit that changes none of them
refuses nothing. A run that it refuses asks for a run of the workflow on main,
since the later change's own run may never apply what main has.

The repositories here are real ones, in a temporary folder: an origin, an
author who pushes main to it, and a shallow checkout below a working folder,
as the job has it. `gh` is never GitHub's here: every run of the script finds
first a stand-in that writes down what it was asked and answers as the test
says."""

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
from scripts.deploy import check_apply_is_of_main as check

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy" / "check_apply_is_of_main.py"
WORKFLOW = ROOT / ".github" / "workflows" / "infra-apply.yml"
CALL = 'python3 src/scripts/deploy/check_apply_is_of_main.py src "$GITHUB_REPOSITORY"'
REPOSITORY = "example-owner/example-repository"
ASKED = ["workflow", "run", "infra-apply.yml", "--repo", REPOSITORY, "--ref", "main", "-f", "operation=terraform"]
AGAIN = "gh " + " ".join(ASKED)
FIRST = check.FIRST
FAKE_GH = """import json, os, sys
with open(os.environ["FAKE_GH_ASKED"], "a", encoding="utf-8") as asked:
    asked.write(json.dumps(sys.argv[1:]) + "\\n")
sys.stdout.write("a line of gh's\\n")
sys.stderr.write("a complaint of gh's\\n")
sys.exit(int(os.environ["FAKE_GH_EXIT"]))
"""
MARKETS = "sites/token-exchange/markets.json"
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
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


class Ran:
    """One run of the script: how it ended, and what it asked gh for."""

    def __init__(self, done: subprocess.CompletedProcess[str], asked: list[list[str]]) -> None:
        self.returncode, self.stdout, self.stderr, self.asked = done.returncode, done.stdout, done.stderr, asked


def _run(work: Path, *args: str, gh_exits: int | None = 0) -> Ran:
    """Run the script as the job does. gh is a stand-in that exits as told, or,
    for None, is not there at all."""
    bin_dir = work / f"bin-{len(list(work.iterdir()))}"
    bin_dir.mkdir()
    git = shutil.which("git")
    assert git, "the script asks git"
    (bin_dir / "git").symlink_to(git)
    asked_file = bin_dir / "asked.jsonl"
    if gh_exits is not None:
        (bin_dir / "fake_gh.py").write_text(FAKE_GH, encoding="utf-8")
        gh = bin_dir / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir / "fake_gh.py"}" "$@"\n', encoding="utf-8")
        gh.chmod(0o700)
    done = subprocess.run(  # noqa: S603 - the repository's script on a temporary repository
        [sys.executable, "-B", str(SCRIPT), *(args or ("src", REPOSITORY))], cwd=work, capture_output=True, text=True,
        # Nothing of the machine's own path: only this git, and this gh or none. And no repository
        # but one below the working folder: git looks for one in every folder above the one it is
        # asked in, and the folder that a test is given can be inside a checkout of this repository.
        env={**GIT_ENV, "PATH": str(bin_dir), "FAKE_GH_ASKED": str(asked_file), "FAKE_GH_EXIT": str(gh_exits or 0),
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
    names the machine applies nothing once the removal's change is on main."""
    work = repositories.checkout()
    later = repositories.commit(files)
    refused = _run(work)
    assert refused.returncode == 1
    assert refused.stdout == ""
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {repositories.first}, and main, at {later}, "
        f"has since changed {path}.\n"
        "This plan is not applied. A run of this workflow on main was asked for, to apply what main has.\n"
        f"If that run is cancelled before it starts, start another: {AGAIN}\n"
        f"{FIRST}\n"
    )
    # It asked once, for the workflow's operation that plans and applies, on main.
    assert refused.asked == [ASKED]
    # A run of main's commit, started after it, is not refused, and asks for nothing.
    after = _run(repositories.checkout("later"))
    assert after.returncode == 0 and after.asked == []


@pytest.mark.parametrize(("gh_exits", "why"), [
    pytest.param(1, "gh exited 1", id="gh-refuses"),
    pytest.param(4, "gh exited 4", id="gh-is-not-allowed"),
    pytest.param(None, "gh did not answer (FileNotFoundError)", id="no-gh"),
])
def test_a_run_that_cannot_be_asked_for_is_said_so(repositories: Repositories, gh_exits: int | None, why: str) -> None:
    """The refusal stands whatever gh answers. It does not say that another
    run will apply what main has when none is known to have been asked for,
    nor that none will: gh can fail after the run was taken, and main can be
    applied already."""
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    refused = _run(work, gh_exits=gh_exits)
    assert refused.returncode == 1 and refused.stdout == ""
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {repositories.first}, and main, at {later}, "
        "has since changed infra.\n"
        f"This plan is not applied, and it is not known that a run of this workflow on main was asked for: {why}.\n"
        f"See whether a run of main as it is now has applied or waits. If none has, start one: {AGAIN}\n"
        f"{FIRST}\n"
    )
    assert refused.asked == ([] if gh_exits is None else [ASKED])


def test_the_plan_of_a_retry_is_all_that_a_refusal_speaks_of(repositories: Repositories) -> None:
    """The workflow's one retry plans again after a first apply that wrote a
    part. A refusal of that second plan says nothing of what the first apply
    did: only that this plan is not applied."""
    work = repositories.checkout()
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    for refused in (_run(work), _run(work, gh_exits=1)):
        assert "This plan is not applied" in refused.stderr
        assert "Nothing is applied" not in refused.stderr and "applies nothing" not in refused.stderr


def test_both_paths_changed_are_both_named(repositories: Repositories) -> None:
    work = repositories.checkout()
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n", MARKETS: "[1]\n"})
    refused = _run(work)
    assert refused.returncode == 1 and f"has since changed infra, {MARKETS}.\n" in refused.stderr
    assert refused.asked == [ASKED]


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
    # What main has is not known, so no run is asked for, and the text says so.
    assert lacking.stderr.endswith("This plan is not applied, and no other run was asked for.\n")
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


@pytest.mark.parametrize("args", [
    ("src",), ("src", REPOSITORY, "more"), ("--help",), ("",),
    # The second is a repository's name and nothing that gh could read as an option or as another host's.
    ("src", ""), ("src", "repository"), ("src", "-R/x"), ("src", "--repo=a/b"), ("src", "a/b/c"), ("src", "a/"),
    ("src", "/b"), ("src", "a b/c"), ("src", "a/b\n"), ("src", "host.example/a/b"), ("src", "a/-b"),
])
def test_it_takes_the_checkout_and_the_repository_and_nothing_else(
    repositories: Repositories, args: tuple[str, ...],
) -> None:
    """Whatever else it is given, it compares nothing and asks for nothing: also
    when main has moved, where a run with the right arguments would ask."""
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
    a plan of what main no longer has is one that the guard against deletions
    or a restricted release's refuses as well, and a run that one of those
    refused first would end having asked for nothing. The autoscaler's stays
    the last."""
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


def test_the_run_that_is_asked_for_is_one_that_plans_and_applies_main() -> None:
    """What the script asks gh for is this workflow, by its file's name, on
    main, with the operation that the apply job runs for. The job may ask: it
    has the permission that a dispatch needs, and the step has the token."""
    assert check.dispatch(REPOSITORY) == ["gh", *ASKED]
    assert check.WORKFLOW == WORKFLOW.name
    workflow = _workflow()
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    operation = triggers["workflow_dispatch"]["inputs"]["operation"]
    name, _, value = check.OPERATION.partition("=")
    assert name == "operation" and value in operation["options"] and operation["default"] == value
    # Nothing else must be said for a dispatch to be taken.
    assert all(not spec.get("required") for other, spec in triggers["workflow_dispatch"]["inputs"].items() if other != name)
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
    # The run that is asked for waits its turn with every other apply, and cancels none that runs.
    assert workflow["concurrency"]["cancel-in-progress"] is False


def test_the_run_that_is_asked_for_is_restricted_by_no_title() -> None:
    """A dispatch applies whatever main has: no release token of a commit's
    title restricts it (infra/tools/release_scope.py). So it applies a change
    that a restricted release's own run could not: one that waits beside the
    release's."""
    for token in release_scope.TOKENS:
        assert release_scope.scope("push", f"[{token}] a title")[release_scope.TOKENS[token]] is True
        assert not any(release_scope.scope("workflow_dispatch", f"[{token}] a title").values())


def test_the_readme_says_what_starting_an_old_run_again_applies() -> None:
    """The run that is asked for applies whatever main has, and the check asks
    for it of any run of an earlier commit: also of one that was applied long
    ago and that somebody starts again. A restricted release that its own
    check refused is then applied with nothing to restrict it, so the
    operating instructions say that it is not left on main."""
    readme = " ".join((ROOT / "infra" / "README.md").read_text(encoding="utf-8").split())
    for sentence in (
        # Why the check asks: the later change's own run can be one that never applies main.
        "it may be a restricted release (`[...-only]` in its title), whose check can refuse a plan that has the "
        "earlier change in it as well, or it may have lost the one waiting place of the workflow's concurrency "
        "group to a later run.",
        "The run that is asked for is a dispatch, and so restricted by no title: its plan is of everything that "
        "main has and that is not yet applied, and it applies that plan if the other checks let it through.",
        "A restricted release is held to its restriction by its own run alone.",
        "One that is merged while an earlier change of these paths is not yet applied is applied with it, "
        "unrestricted.",
        # Nor is a release merged beside a run of what was applied long ago.
        "So can one be that is merged while a run of the workflow's apply job runs or waits, a dispatch of what "
        "was applied long ago as much as any other: that run comes to this check with the release on main, is "
        "refused, and asks for a run that no title restricts, which can take the waiting place of the "
        "release's own.",
        "A run that was asked for and is not listed yet does the same when it comes: GitHub lists a dispatch, "
        "or a run started again, some time after it was asked for, by this check or by a person.",
        "A restricted release is therefore merged only when no run of the workflow runs or waits, whichever of "
        "its jobs the run is of, and every run that was asked for is listed and has ended; a run that this "
        "check refused says in its log whether it asked for one.",
        "Until the release's own run has ended nobody starts a run and no other change of these paths is "
        "merged, a mend of the release neither: its own run, coming to this check after such a change, is "
        "refused and asks the same.",
        "One that its own check refused is not applied only until the next run that applies main: the next "
        "ordinary push, a dispatch, or the run that this check asks for.",
        "The check asks whenever a run of a commit whose `infra/**` or `markets.json` main has changed since is "
        "started again and comes to it, also one whose own change was applied long ago, so starting an old run "
        "again can put into production a restricted release that was refused and left on main.",
        "A restricted release that its check refused is therefore reverted on main, or mended there, before any "
        "other change of these paths is merged, before any earlier run is started again, and before a run of "
        "main is started by hand.",
        "That holds also when a message of this check says to start one: the message was written for main as it "
        "was then, and says so.",
        "It is the first check of a plan, before the one against deletions and those of a restricted release, "
        "which can refuse such a plan as well and ask for nothing.",
        # A run that ended with nothing applied and nothing asked for, wherever it ended: before its plan,
        # or at this check, which a plan comes to before any check of a restricted release.
        "A run can also end with nothing applied and nothing asked for: before its plan is made, because "
        "another apply holds the state's lock or a provider fails, or at this check, because main could not "
        "be read.",
        "When what stopped it is over, see whether a run of main as it is now has applied or waits.",
        "If none has, start one by hand, unless main has a restricted release that no run has applied: its "
        "own run did not, at whatever point that run ended, and no later run of main did.",
        "A run started by hand has nothing to restrict it and can apply such a release whole, whether its check "
        "refused it, was never made, or let through a plan that was then not applied.",
        "So would its own run started again, wherever main has changed at these paths since: this check would "
        "refuse that run and ask for an unrestricted run of main.",
        "Whether main has changed is not judged from a checkout, which may be behind, so neither run is "
        "started.",
        "The release is treated as one that its check refused: it is reverted on main, or mended there, before "
        "anything else.",
        "The commit that reverts it has a title of its own, with no `[...-only]` in it: the title that git "
        "writes for a revert quotes the release's, and its run would be restricted as the release's was.",
        # What a revert takes out: all of it, the mend with what it was to mend.
        "A revert takes out, in the one change, every restricted release that no run has applied: a release "
        "that was to mend another goes together with the one that it was to mend.",
        "A revert of the mend alone puts the first release back as it was, and the revert's run, which no title "
        "restricts, can apply what that release's check refused.",
    ):
        assert readme.count(sentence) == 1, sentence
    assert "and if none has, start one." not in readme
    # A revert under the title that git writes for it is restricted as the release was, and one under a
    # title of its own is not.
    for token, name in release_scope.TOKENS.items():
        assert release_scope.scope("push", f'Revert "A release [{token}] (#1)"\n\nThis reverts commit 0.')[name] is True
        assert not any(release_scope.scope("push", f"Take the release of #1 out again\n\nIt was [{token}].").values())
    # No instruction is left that starts a restricted release's own run again, or that judges main by a
    # checkout's copy of it: such a copy may be behind, and the run that it lets start is then refused
    # by this check, which asks for a run of main that nothing restricts.
    for gone in ("gh run rerun", "origin/main", "git diff --quiet", "start that same run again",
                 "no run that ended so was a restricted release's own"):
        assert gone not in readme, gone
    # A run that cannot read main ends at this check with nothing asked for, as the instructions say.
    script = (ROOT / "scripts" / "deploy" / "check_apply_is_of_main.py").read_text(encoding="utf-8")
    refused = script[script.index("    except Unread as exc:") :]
    assert "ask_for_main" not in refused[: refused.index("return 1")]
    # A run started again is restricted as it was at first: the scope is read from the event and
    # from the pushed commit's message alone, which a run started again has as it had them, and
    # from nothing that counts attempts.
    workflow = (ROOT / ".github" / "workflows" / "infra-apply.yml").read_text(encoding="utf-8")
    reads = workflow[workflow.index("- name: Read the release scope from the commit title") :]
    reads = reads[: reads.index("- name: Apply reviewed plan")]
    assert [line.strip() for line in reads.splitlines()[1:] if line.strip()] == [
        "env:",
        "EVENT_NAME: ${{ github.event_name }}",
        "HEAD_COMMIT_MESSAGE: ${{ github.event.head_commit.message }}",
        'run: python3 src/infra/tools/release_scope.py >> "$GITHUB_ENV"',
    ]
    assert "run_attempt" not in workflow.lower()
    scope_source = (ROOT / "infra" / "tools" / "release_scope.py").read_text(encoding="utf-8")
    assert sorted(set(re.findall(r'os\.environ\.get\("(\w+)"', scope_source))) == ["EVENT_NAME", "HEAD_COMMIT_MESSAGE"]
    # Both messages that say to start a run say what is done first, and name these instructions.
    assert check.FIRST == (
        "A run that is started so is restricted by no title: its plan is of everything that main has when it "
        "starts. If main has a restricted release that no run has applied, start none. While that release's own "
        "run has not ended, wait for it, and merge no change of these paths. Once it has ended and did not apply "
        "the release, for whatever reason, revert on main every such release, in one change, or mend it there, "
        "before starting a run, and do not start such a release's own run again (infra/README.md)."
    )
    # Nothing is left that says a restriction holds for a release merged with nothing waiting.
    assert "checked only if it is merged when nothing waits" not in readme
    # The script asks of every run that it refuses for this, whatever number its attempt has.
    source = (ROOT / "scripts" / "deploy" / "check_apply_is_of_main.py").read_text(encoding="utf-8")
    assert "RUN_ATTEMPT" not in source and source.count("why = ask_for_main(repository)") == 1
    assert source.count('f"{FIRST}",') == 2 and source.count("start one: {again}") == 1
    assert source.count("start another: {again}") == 1


def test_a_revert_of_a_mend_alone_would_apply_what_the_releases_check_refused() -> None:
    """A restricted release that has more in it than its restriction allows is
    refused by its own check and by no other: the guard against deletions,
    which every run has, passes its plan. A release that mends it takes the
    rest out. A revert of that mend alone puts the first release back, and
    under a title of its own its run asks the release's check of nothing: it
    would apply what that check refused. So the instructions have a revert
    take out the mend together with what it was to mend."""
    matchers = [{"name": "exchange-new-york"}, {"name": "exchange-global"}]
    policy = {
        "error_service": "projects/quill-cloud-proxy/global/backendServices/token-exchange-not-found",
        "error_response_rule": [{"match_response_codes": ["404"], "path": "/token-exchange/new-york-not-found",
                                 "override_response_code": 404}],
    }
    reviewed = dict(matchers[0], default_custom_error_response_policy=[policy])

    def plan(after: list[dict[str, object]]) -> str:
        return json.dumps({"format_version": "1.2", "resource_changes": [{
            "address": "google_compute_url_map.control", "type": "google_compute_url_map", "change": {
                "actions": ["update"], "before": {"path_matcher": matchers, "fingerprint": "old"},
                "after": {"path_matcher": after}, "after_unknown": {"fingerprint": True}}}]})

    def asked(script: str, of: str) -> subprocess.CompletedProcess[str]:
        command = ["-m", script] if "/" not in script else [str(ROOT / script)]
        # -B: a module that is run so would have its imports' bytecode written beside them.
        return subprocess.run(  # noqa: S603 -- repository script with fixture input
            [sys.executable, "-B", *command], input=of, text=True, capture_output=True, cwd=ROOT,
        )

    # The release: the reviewed policy, and a route beside it that nobody reviewed for this release.
    release = plan([reviewed, dict(matchers[1], default_service="another")])
    # With its mend: the policy alone.
    mended = plan([reviewed, dict(matchers[1])])
    refused = asked("infra/tools/check_nyte_404_plan.py", release)
    assert refused.returncode != 0 and "URL map change outside the New York error policy" in refused.stderr
    assert asked("infra/tools/check_nyte_404_plan.py", mended).returncode == 0
    # The guards that every run has pass both: neither deletes, and neither changes an autoscaler,
    # so the last of them reads nothing but the plan.
    for plan_of in (release, mended):
        assert asked("scripts/deploy/check_terraform_plan.py", plan_of).returncode == 0
        last = asked("scripts.deploy.check_gateway_autoscaler_plan", plan_of)
        assert last.returncode == 0 and last.stdout == (
            "Terraform plan changes no region autoscaler; no rollout check needed.\n")
    # And the release's check is asked only of a run that its title restricts, which a revert under a
    # title of its own is not: main with the mend alone reverted has the release as it was.
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert workflow.count(
        '            if [[ "$NYTE_404_ONLY" == true ]]; then\n'
        "              terraform -chdir=src/infra show -json tfplan | python3 src/infra/tools/check_nyte_404_plan.py\n"
        "            fi\n") == 1
    assert workflow.count("check_nyte_404_plan.py") == 1
    assert not any(release_scope.scope("push", "Take the mend of #2 out again\n\nIt was [nyte-404-only].").values())
    assert release_scope.scope("push", "A release [nyte-404-only] (#1)")["NYTE_404_ONLY"] is True
