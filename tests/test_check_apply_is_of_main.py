"""The apply workflow applies a plan only of main's newest change of its infrastructure.

A run applies the commit that it was started for. One of an earlier commit,
that waited behind another or was started again, has what a later change took
out, and its plan would put that back. scripts/deploy/check_apply_is_of_main.py
refuses it, after each plan is made and before that plan is applied, by the
files that the plan is made from: a later commit of main that changes none of
them refuses nothing, and one that changes them refuses every run of an
earlier commit, also where a commit after it puts them back. The script
starts no run and makes no call of GitHub's API: where it refuses, it says
what a person does, and names the commit whose run applies what main has.

The repositories here are real ones, in a temporary folder: an origin, an
author who pushes main to it, and a shallow checkout below a working folder,
as the job has it. `gh` is never GitHub's here: every run of the script finds
first a stand-in that writes down what it was asked, and no run of the script
asks it anything."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.deploy import check_apply_is_of_main as check

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy" / "check_apply_is_of_main.py"
WORKFLOW = ROOT / ".github" / "workflows" / "infra-apply.yml"
CALL = 'python3 src/scripts/deploy/check_apply_is_of_main.py src "$GITHUB_REPOSITORY"'
REPOSITORY = "example-owner/example-repository"
OWN_RUN = (
    "What main has at these paths, infra and sites/token-exchange/markets.json, is applied by main's own run: "
    "the run of this workflow that the push of main's newest commit that changed them started."
)


def _what_now(commit: str) -> str:
    """What a refusal that names main's newest change of the paths says to a person, word for word."""
    return (
        "This plan is not applied, and this run starts no other.\n"
        f"{OWN_RUN} That commit is {commit}, by main as this run fetched it. Its run, and how it ended:\n"
        f"  gh run list --repo github.com/{REPOSITORY} --workflow infra-apply.yml --event push --commit {commit}\n"
        "If that run ended in success, it has applied that commit, which has at these paths what main had when "
        "this run fetched main. If it has not ended, or none is listed, look again later. If it ended otherwise, "
        "and that commit has this check (its .github/workflows/infra-apply.yml runs "
        "scripts/deploy/check_apply_is_of_main.py), start it again, which restricts it as that commit's title "
        "did:\n"
        f"  gh run rerun ID --repo github.com/{REPOSITORY}\n"
        "Where a run that is started again makes a plan, it asks this again, and can be refused in its turn: the "
        "newest refusal is the one to go by. A run of a commit that does not have this check applies without "
        "it, and is not started again from this text. Where no run is listed for that commit, start none in its "
        "place: infra/README.md says when a push made no run, and what applies main then.\n"
    )


# What a run that could not read main says, which names no commit.
WHAT_UNREAD = (
    "This plan is not applied, and this run starts no other.\n"
    f"{OWN_RUN} Which commit that is was not read here. Once main can be read, this run is started again, by "
    'its id or by "Re-run all jobs" on its page, where a push started it and its commit itself changed one of '
    "these paths:\n"
    f"  gh run rerun ID --repo github.com/{REPOSITORY}\n"
    "Where it makes a plan then, it asks this again. No other run that could not read main is started again "
    "from this text: no title "
    "restricts a dispatch by hand, the first time or again, and the title that restricts a run of a commit that "
    "left these paths alone is that commit's, and not that of the change that it would apply "
    "(infra/README.md). Start no other run again for this.\n"
)
# And what a run of a commit that main does not have says.
WHAT_NOT_MAINS = (
    "This plan is not applied, and this run starts no other.\n"
    "While main does not have this run's commit, no run of it applies anything. What main has at these "
    "paths, infra and sites/token-exchange/markets.json, is for a run of main's own: a later push's that "
    "changes them, or a dispatch by hand, as infra/README.md says.\n"
)
# The stand-in writes down what it was asked, and no test finds that it was asked anything.
FAKE_GH = """import json, os, sys
with open(os.environ["FAKE_GH_ASKED"], "a", encoding="utf-8") as asked:
    asked.write(json.dumps(sys.argv[1:]) + "\\n")
"""
MARKETS = "sites/token-exchange/markets.json"
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    # And no file of the developer's that says what git leaves out of an `add`: without a
    # configuration git still reads one below the home folder. Nor one that says how it
    # reads a file in: it reads such a file there as well.
    "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "core.excludesFile", "GIT_CONFIG_VALUE_0": os.devnull,
    "GIT_CONFIG_KEY_1": "core.attributesFile", "GIT_CONFIG_VALUE_1": os.devnull,
    # Nor the attributes that an installation of git has for every repository.
    "GIT_ATTR_NOSYSTEM": "1",
    # And nothing that an installation copies into a new repository, a hook above all: a hook
    # that a commit runs could write anywhere. No folder is one that hooks are run from.
    "GIT_TEMPLATE_DIR": "", "GIT_CONFIG_KEY_2": "core.hooksPath", "GIT_CONFIG_VALUE_2": os.devnull,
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
        # Main began before the first commit that a test has a run of: a checkout of one commit
        # is shallow only where that commit has one before it.
        self.began = self.commit({"README.md": "x\n"}, "where main began")
        self.first = self.commit({
            "infra/nodes.tf": "nodes = [17, 18]\n", "infra/tools/mask.py": "pass\n",
            MARKETS: "[]\n", "src/app.py": "pass\n",
        })

    def commit(self, files: dict[str, str | None], title: str = "a change") -> str:
        """Main moves: the author writes (or, for None, removes) the files and pushes."""
        for name, text in files.items():
            path = self.author / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        _git(self.author, "add", "--all")
        _git(self.author, "commit", "--quiet", "--allow-empty", "-m", title)
        return self.push()

    def push(self) -> str:
        """Main is what the author has."""
        _git(self.author, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        return _git(self.author, "rev-parse", "HEAD")

    def move_back(self, to: str) -> str:
        """Main is moved back to a commit that it had, by force."""
        _git(self.author, "reset", "--quiet", "--hard", to)
        _git(self.author, "push", "--quiet", "--force", "origin", "HEAD:refs/heads/main")
        return to

    def checkout(self, name: str = "work", *, shallow: bool = True) -> Path:
        """The job's: a shallow checkout of main as it is now, at src below a working folder.
        Or, where a test asks for it, one that has all of main."""
        work = self.tmp_path / name
        work.mkdir()
        _git(work, "clone", "--quiet", *(["--depth=1"] if shallow else []), self.origin.as_uri(), "src")
        assert _git(work / "src", "rev-parse", "--is-shallow-repository") == str(shallow).lower()
        return work


def _stand_in(bin_dir: Path, name: str, source: str, python: Path | None = None) -> Path:
    """A command of that name in the folder, which runs the source, with this interpreter or the
    one that the test gives. Its two paths are quoted for the shell that reads the command: a
    folder's name can have anything in it, and a `$` there would be read as a variable's."""
    script = bin_dir / f"fake_{name}.py"
    script.write_text(source, encoding="utf-8")
    command = bin_dir / name
    command.write_text(
        f'#!/bin/sh\nexec {shlex.quote(str(python or sys.executable))} -B {shlex.quote(str(script))} "$@"\n',
        encoding="utf-8")
    command.chmod(0o700)
    return command


def _asked(asked_file: Path) -> list[list[str]]:
    if not asked_file.exists():
        return []
    return [json.loads(line) for line in asked_file.read_text(encoding="utf-8").splitlines()]


class Ran:
    """One run of the script, or of a command that it prints: how it ended, and what it asked gh for."""

    def __init__(self, done: subprocess.CompletedProcess[str], asked: list[list[str]]) -> None:
        self.returncode, self.stdout, self.stderr, self.asked = done.returncode, done.stdout, done.stderr, asked


def _run(
    work: Path, *args: str, git: Path | None = None, env: dict[str, str] | None = None, script: Path = SCRIPT,
) -> Ran:
    """Run the script as the job does, with a stand-in for gh that writes down what it is asked,
    and with the machine's git or the stand-in for it that the test gives. `env` is what a test
    has the environment say besides, which the job's own does not, and `script` a form of the
    script that a test wrote, in place of the repository's."""
    bin_dir = work / f"bin-{len(list(work.iterdir()))}"
    bin_dir.mkdir()
    real = shutil.which("git")
    assert real, "the script asks git"
    (bin_dir / "git").symlink_to(git or real)
    asked_file = bin_dir / "asked.jsonl"
    _stand_in(bin_dir, "gh", FAKE_GH)
    # One folder is the whole path, and it is one: a folder whose name has the separator
    # would be read as two, neither of them this one.
    assert os.pathsep not in str(bin_dir)
    done = subprocess.run(  # noqa: S603 - the repository's script on a temporary repository
        [sys.executable, "-B", str(script), *(args or ("src", REPOSITORY))], cwd=work, capture_output=True, text=True,
        # Nothing of the machine's own path: only this git and this gh. And no repository but one
        # below the working folder: git looks for one in every folder above the one it is asked
        # in, and the folder that a test is given can be inside a checkout of this repository.
        env={**GIT_ENV, "PATH": str(bin_dir), "FAKE_GH_ASKED": str(asked_file),
             "GIT_CEILING_DIRECTORIES": str(work.resolve()), **(env or {})},
    )
    return Ran(done, _asked(asked_file))


def _assert_refused(refused: Ran, ours: str, mains: str, *paths: str, newest: str | None = None) -> None:
    """Refused for a change of those paths, with the words for it, and for nothing else: an error
    of git's, or one of the script's own, would end the run with the same status. The commit
    that it names is main's newest that changed the paths, which is main's commit itself where
    the test names no other."""
    assert refused.returncode == 1 and refused.stdout == "" and refused.asked == []
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {ours}, and main, at {mains}, "
        f"has since changed {', '.join(paths)}.\n" + _what_now(newest or mains)
    )


def _assert_not_mains(refused: Ran, ours: str, mains: str) -> None:
    """Refused as a run of a commit that is none of main's own, with the words for it."""
    assert (refused.returncode, refused.stdout, refused.asked) == (1, "", [])
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {ours}, which is none of main's own commits: "
        f"main, at {mains}, does not have it behind it along first parents.\n" + WHAT_NOT_MAINS
    )


def _passed(ours: str, mains: str) -> str:
    """What a run that is let through prints."""
    return f"No commit of main after this run's, {ours}, has changed infra and {MARKETS}: main is at {mains}.\n"


@pytest.fixture
def repositories(tmp_path: Path) -> Repositories:
    return Repositories(tmp_path)


def test_a_run_of_mains_commit_applies(repositories: Repositories) -> None:
    work = repositories.checkout()
    passed = _run(work)
    assert passed.returncode == 0, passed.stderr
    first = repositories.first
    assert passed.stdout == _passed(first, first)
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
    assert passed.stdout == _passed(repositories.first, later)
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
    names the machine is refused where the removal's change is on main when
    the check asks. (One that comes to main after that, and before the apply,
    is not seen: the check is of one moment, as the workflow's comment says.)
    The refusal starts nothing and calls no API of GitHub's. It says what a person
    does, and no more than that this plan is not applied: the workflow's one
    retry plans again after a first apply that wrote a part, and a refusal of
    that second plan says nothing of what the first apply did."""
    work = repositories.checkout()
    later = repositories.commit(files)
    refused = _run(work)
    _assert_refused(refused, repositories.first, later, path)
    assert refused.stderr.count("This plan is not applied") == 1
    assert "Nothing is applied" not in refused.stderr and "applies nothing" not in refused.stderr
    assert refused.asked == []
    # A run of main's commit, started after it, is not refused.
    after = _run(repositories.checkout("later"))
    assert after.returncode == 0 and after.asked == []


UNLISTED = ("Refusing automated Terraform apply: main could not be compared with this run: "
            "git ls-tree did not answer (CalledProcessError).\n" + WHAT_UNREAD)


@pytest.mark.parametrize(("setting", "answers"), [
    ("GIT_ICASE_PATHSPECS", False), ("GIT_GLOB_PATHSPECS", False),
    ("GIT_LITERAL_PATHSPECS", True), ("GIT_NOGLOB_PATHSPECS", True),
])
def test_a_setting_of_gits_for_reading_a_paths_name_changes_no_answer(
    repositories: Repositories, setting: str, answers: bool,
) -> None:
    """Git has four settings, each a variable of the environment, for how it
    reads the name of a path that a command is given. The job sets none of
    them: the workflow's test holds that. Were one set, the listing that the
    check reads takes a name as it is written and no other way. Under the two
    that make more of a name it fails, and the run is refused as one that
    could not read main, whatever main has changed. Under the two that keep a
    name as it is written it answers as it does without them."""
    assert [name for name in GIT_ENV if "PATHSPEC" in name] == []
    work = repositories.checkout()
    other = repositories.commit({"src/app.py": "print()\n"})
    passed = _run(work, env={setting: "1"})
    if answers:
        assert (passed.returncode, passed.stdout, passed.stderr) == (0, _passed(repositories.first, other), "")
    else:
        assert (passed.returncode, passed.stdout, passed.stderr) == (1, "", UNLISTED)
    assert passed.asked == []
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    refused = _run(work, env={setting: "1"})
    if answers:
        _assert_refused(refused, repositories.first, later, "infra")
    else:
        assert (refused.returncode, refused.stdout, refused.stderr) == (1, "", UNLISTED)
    assert refused.asked == []
    # The control: without the setting the same checkout is refused for the change.
    _assert_refused(_run(work), repositories.first, later, "infra")


def test_both_paths_changed_are_both_named(repositories: Repositories) -> None:
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n", MARKETS: "[1]\n"})
    _assert_refused(_run(work), repositories.first, later, "infra", MARKETS)


@pytest.mark.parametrize("shallow", [True, False], ids=["a-shallow-checkout", "one-that-has-all-of-main"])
def test_the_commit_named_is_mains_newest_change_of_the_paths(repositories: Repositories, shallow: bool) -> None:
    """Of the commits that came to main after the run's, the one that a
    refusal names is the newest that changed a path: not main's newest commit,
    which may have changed none, and not an earlier change of them. Its run is
    the one that applies what main has."""
    work = repositories.checkout(shallow=shallow)
    repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    repositories.commit({"src/app.py": "print()\n"})
    newest = repositories.commit({MARKETS: "[1]\n"})
    _assert_refused(_run(work), repositories.first, newest, "infra", MARKETS)
    of_newest = repositories.checkout("of-newest", shallow=shallow)
    tip = repositories.commit({"src/app.py": "print(1)\n", "infrastructure/other.tf": "x\n"})
    _assert_refused(_run(work), repositories.first, tip, "infra", MARKETS, newest=newest)
    # The run of the commit that is named is the one that is let through, and it is so a second time.
    for _ in range(2):
        passed = _run(of_newest)
        assert (passed.returncode, passed.stdout, passed.stderr, passed.asked) == (0, _passed(newest, tip), "", [])
    # What the refusal prints for a person is what the script's own functions give, with that commit.
    assert check.its_run(REPOSITORY, newest) == (
        f"gh run list --repo github.com/{REPOSITORY} --workflow infra-apply.yml --event push --commit {newest}")
    assert check.again(REPOSITORY) == f"gh run rerun ID --repo github.com/{REPOSITORY}"
    assert check.what_now(REPOSITORY, newest) + "\n" == _what_now(newest) and check.WORKFLOW == WORKFLOW.name
    assert check.what_unread(REPOSITORY) + "\n" == WHAT_UNREAD and check.what_not_mains() + "\n" == WHAT_NOT_MAINS


def test_the_commits_since_are_fetched_into_the_shallow_checkout(repositories: Repositories) -> None:
    """The job's checkout has one commit, and nothing of main after it. The
    check brings what main has since: before it the checkout knows no commit
    but its own, and after it each of main's later ones, and no earlier one."""
    work = repositories.checkout()
    src = work / "src"
    assert _git(src, "rev-list", "--all").split() == [repositories.first]
    one = repositories.commit({"src/app.py": "print()\n"})
    two = repositories.commit({"src/app.py": "print(1)\n"})
    passed = _run(work)
    assert (passed.returncode, passed.stdout, passed.stderr) == (0, _passed(repositories.first, two), "")
    assert _git(src, "rev-list", "FETCH_HEAD").split() == [two, one, repositories.first]
    assert _git(src, "rev-parse", "--is-shallow-repository") == "true"


def test_a_run_of_an_earlier_commit_is_refused_though_main_has_its_files_again(repositories: Repositories) -> None:
    """A change that is taken back leaves main with the paths that an earlier
    run has. That run is refused all the same: the rule is of commits, and
    not of files. The refusal names the commit that put them back, and goes
    on naming it while no later commit changes the paths again."""
    work = repositories.checkout()
    changed = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    _assert_refused(_run(work), repositories.first, changed, "infra")
    of_changed = repositories.checkout("of-changed")
    back = repositories.commit({"infra/nodes.tf": "nodes = [17, 18]\n"})
    of_back = repositories.checkout("of-back")
    assert _git(repositories.author, "rev-parse", f"{back}:infra") == _git(
        repositories.author, "rev-parse", f"{repositories.first}:infra")

    def put_back(mains: str) -> str:
        return (
            f"Refusing automated Terraform apply: this run is of {repositories.first}, and main, at {mains}, "
            "has since changed these paths and put them back as this run has them.\n" + _what_now(back)
        )

    refused = _run(work)
    assert (refused.returncode, refused.stdout, refused.stderr, refused.asked) == (1, "", put_back(back), [])
    # The run of the change that was taken back has other files than main, and is sent to the same commit.
    _assert_refused(_run(of_changed), changed, back, "infra")
    # A later commit that leaves the paths alone changes none of that.
    later = repositories.commit({"src/app.py": "print()\n"})
    refused = _run(work)
    assert (refused.returncode, refused.stdout, refused.stderr, refused.asked) == (1, "", put_back(later), [])
    _assert_refused(_run(of_changed), changed, later, "infra", newest=back)
    # And the run of the commit that put them back is the one that applies them.
    passed = _run(of_back)
    assert (passed.returncode, passed.stdout, passed.stderr, passed.asked) == (0, _passed(back, later), "", [])


@pytest.mark.parametrize("shallow", [True, False], ids=["a-shallow-checkout", "one-that-has-all-of-main"])
def test_a_run_of_a_commit_that_main_does_not_have_is_refused(repositories: Repositories, shallow: bool) -> None:
    """Main can be moved back, and go on from there another way. A run of a
    commit that main had and has no more is of none of main's commits. It is
    refused, also where main has at the paths what the run has, and it names
    no commit: no run of it applies main."""
    ours = repositories.commit({"src/app.py": "print()\n"})
    work = repositories.checkout(shallow=shallow)
    assert _run(work).returncode == 0
    # Main is moved back to the commit before the run's.
    back = repositories.move_back(repositories.first)
    _assert_not_mains(_run(work), ours, back)
    # And goes on from there by a commit that the run's is not behind. The paths are the same in all three.
    other = repositories.commit({"src/app.py": "print(2)\n"})
    _assert_not_mains(_run(work), ours, other)


@pytest.mark.parametrize("shallow", [True, False], ids=["a-shallow-checkout", "one-that-has-all-of-main"])
def test_mains_commits_are_those_along_first_parents(repositories: Repositories, shallow: bool) -> None:
    """A commit that main took in by a merge is behind main, and is none of
    main's own: no push made main that commit while main was as it is. A run
    of it is refused, as one of a commit that main never had, though the merge
    gave main its files. The merge is one of main's own, and where it changed
    a path it is the newest change of it."""
    author = repositories.author
    # A commit changes a path and is main for a while.
    side = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    of_side = repositories.checkout("of-side", shallow=shallow)
    # Main is moved back, goes on another way, and then takes that commit in by a merge.
    repositories.move_back(repositories.first)
    before = repositories.commit({"src/app.py": "print()\n"})
    of_before = repositories.checkout("of-before", shallow=shallow)
    _git(author, "merge", "--quiet", "--no-ff", "-m", "a merge", side)
    merge = repositories.push()
    assert _git(author, "rev-list", "--parents", "-n", "1", merge).split() == [merge, before, side]
    assert _git(author, "rev-parse", f"{merge}:infra") == _git(author, "rev-parse", f"{side}:infra")
    _assert_not_mains(_run(of_side), side, merge)
    _assert_refused(_run(of_before), before, merge, "infra")
    passed = _run(repositories.checkout("of-merge", shallow=shallow))
    assert (passed.returncode, passed.stdout) == (0, _passed(merge, merge))


@pytest.mark.parametrize("shallow", [True, False], ids=["a-shallow-checkout", "one-that-has-all-of-main"])
def test_a_commit_that_a_merge_took_in_is_not_the_commit_before_the_merge(
    repositories: Repositories, shallow: bool,
) -> None:
    """Main's commit before a merge is the merge's first parent. The commit
    that the merge took in is its second, and a run of that one is refused
    though the merge has its very files: the push of the merge started the
    run that applies them."""
    author = repositories.author
    taken = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    of_taken = repositories.checkout("of-taken", shallow=shallow)
    repositories.move_back(repositories.first)
    of_first = repositories.checkout("of-first", shallow=shallow)
    _git(author, "merge", "--quiet", "--no-ff", "-m", "a merge", taken)
    merge = repositories.push()
    assert _git(author, "rev-list", "--parents", "-n", "1", merge).split() == [merge, repositories.first, taken]
    assert _git(author, "rev-parse", f"{merge}^{{tree}}") == _git(author, "rev-parse", f"{taken}^{{tree}}")
    _assert_not_mains(_run(of_taken), taken, merge)
    _assert_refused(_run(of_first), repositories.first, merge, "infra")


def test_main_is_what_the_fetch_brought_and_no_name_that_the_checkout_keeps(repositories: Repositories) -> None:
    """A checkout can keep a name of its own for the origin's main, and a
    fetch need not move it. What is compared is the commit that this fetch
    brought."""
    work = repositories.checkout()
    src = work / "src"
    _git(src, "config", "--unset-all", "remote.origin.fetch")
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    _assert_refused(_run(work), repositories.first, later, "infra")
    assert _git(src, "rev-parse", "refs/remotes/origin/main") == repositories.first
    assert _git(src, "rev-parse", "FETCH_HEAD") == later


def test_a_file_made_executable_is_a_change(repositories: Repositories) -> None:
    """A path is compared as the entry that git's tree has for it. For the
    root that is the id of its tree, which holds the mode of each file below
    it as well as its bytes. For the one file outside the root it is the id of
    its bytes and its own mode. A change of either is in what GitHub compares
    for a push, so its push started a run, and that run is main's own."""
    work = repositories.checkout()
    (repositories.author / "infra" / "tools" / "mask.py").chmod(0o755)
    later = repositories.commit({})
    assert _git(repositories.author, "diff", "--summary", repositories.first, later) == (
        "mode change 100644 => 100755 infra/tools/mask.py"
    )
    _assert_refused(_run(work), repositories.first, later, "infra")
    outside = repositories.checkout("outside")
    (repositories.author / MARKETS).chmod(0o755)
    last = repositories.commit({})
    assert _git(repositories.author, "diff", "--summary", later, last) == f"mode change 100644 => 100755 {MARKETS}"
    _assert_refused(_run(outside), later, last, MARKETS)
    _assert_refused(_run(work), repositories.first, last, "infra", MARKETS)
    passed = _run(repositories.checkout("of-last"))
    assert (passed.returncode, passed.stdout, passed.asked) == (0, _passed(last, last), [])


def test_a_path_that_main_no_longer_has_is_a_change(repositories: Repositories) -> None:
    """A commit that takes a path away has changed it, as one that brings it
    back has. Neither is a main that could not be read: the run of an earlier
    commit is refused for the change, and names the commit that made it."""
    work = repositories.checkout()
    gone = repositories.commit({MARKETS: None})
    _assert_refused(_run(work), repositories.first, gone, MARKETS)
    of_gone = repositories.checkout("of-gone")
    # The run of that commit is of main's newest change. (Its plan would not have been made.)
    assert _run(of_gone).returncode == 0
    back = repositories.commit({MARKETS: "[]\n"})
    assert _git(repositories.author, "rev-parse", f"{back}:{MARKETS}") == _git(
        repositories.author, "rev-parse", f"{repositories.first}:{MARKETS}")
    _assert_refused(_run(of_gone), gone, back, MARKETS)
    refused = _run(work)
    assert (refused.returncode, refused.stdout, refused.asked) == (1, "", [])
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {repositories.first}, and main, at {back}, "
        "has since changed these paths and put them back as this run has them.\n" + _what_now(back)
    )
    # The root gone is the same, and both gone are both named.
    neither = repositories.commit({MARKETS: None, "infra/nodes.tf": None, "infra/tools/mask.py": None})
    assert _git(repositories.author, "ls-tree", neither, "--", "infra", MARKETS) == ""
    _assert_refused(_run(work), repositories.first, neither, "infra", MARKETS)
    assert _run(repositories.checkout("of-neither")).returncode == 0


@pytest.mark.parametrize("answer", [
    "main", "040000 tree " + "1" * 40, "040000 tree " + "1" * 40 + "\tinfrastructure",
    "040000 tree " + "1" * 39 + "\tinfra", "40000 tree " + "1" * 40 + "\tinfra", "040000 tag " + "1" * 40 + "\tinfra",
    "040000 tree " + "1" * 40 + " infra", "040000 tree " + "1" * 40 + "\tinfra\n040000 tree " + "2" * 40 + "\tinfra",
    "040000 tree " + "1" * 40 + "\tinfra\n100644 blob " + "2" * 40 + "\tsrc/app.py",
    "040000 tree " + "A" * 40 + "\tinfra", "040000 tree " + "1" * 40 + "\tinfra\n\n100644 blob " + "2" * 40 + f"\t{MARKETS}",
])
def test_a_listing_that_is_not_of_the_paths_is_not_taken(answer: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """What git lists for a commit is taken only where each line is the entry
    of one of the paths, once. Anything else is a main that was not read."""
    monkeypatch.setattr(check, "git", lambda checkout, *args: answer)
    with pytest.raises(check.Unread, match="is not a list of them"):
        check.at_paths("src", "1" * 40)


def test_a_listing_of_the_paths_is_taken_as_what_the_commit_has(monkeypatch: pytest.MonkeyPatch) -> None:
    root, outside = "040000 tree " + "1" * 40 + "\tinfra", "100755 blob " + "2" * 64 + f"\t{MARKETS}"
    asked: list[tuple[str, ...]] = []

    def git(checkout: str, *args: str) -> str:
        asked.append((checkout, *args))
        return f"{root}\n{outside}"

    monkeypatch.setattr(check, "git", git)
    assert check.at_paths("src", "3" * 40) == {"infra": root, MARKETS: outside}
    assert asked == [("src", "ls-tree", "3" * 40, "--", "infra", MARKETS)]
    monkeypatch.setattr(check, "git", lambda checkout, *args: "")
    assert check.at_paths("src", "3" * 40) == {}


def test_the_commits_are_compared_and_not_the_work_tree(repositories: Repositories) -> None:
    """The job leaves files in its checkout before the check, the saved plan
    among them, and a step could edit one. What is compared is what was
    committed."""
    work = repositories.checkout()
    (work / "src" / "infra" / "nodes.tf").write_text("masked\n", encoding="utf-8")
    (work / "src" / "infra" / "tfplan").write_text("a plan\n", encoding="utf-8")
    assert _run(work).returncode == 0
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    (work / "src" / "infra" / "nodes.tf").write_text("nodes = [18]\n", encoding="utf-8")
    _assert_refused(_run(work), repositories.first, later, "infra")


def test_a_main_that_cannot_be_read_refuses(repositories: Repositories, tmp_path: Path) -> None:
    """Each way that main cannot be read ends the run the same: refused, with
    the words for a person, which name no commit, and with nothing asked of gh."""
    work = repositories.checkout()
    passed = _run(work)
    assert passed.returncode == 0
    unread = (
        "Refusing automated Terraform apply: main could not be compared with this run: "
        "git fetch did not answer (CalledProcessError).\n" + WHAT_UNREAD
    )
    # The repository has no main.
    _git(repositories.origin, "branch", "--quiet", "-m", "main", "trunk")
    gone = _run(work)
    assert (gone.returncode, gone.stdout, gone.stderr, gone.asked) == (1, "", unread, [])
    # It has main again, and the run is let through again: what follows fails for nothing that came before.
    _git(repositories.origin, "branch", "--quiet", "-m", "trunk", "main")
    again = _run(work)
    assert (again.returncode, again.stdout, again.stderr, again.asked) == (0, passed.stdout, "", [])
    # The repository does not answer at all, though it has main.
    repositories.origin.rename(tmp_path / "moved.git")
    unreachable = _run(work)
    assert (unreachable.returncode, unreachable.stdout, unreachable.stderr, unreachable.asked) == (1, "", unread, [])


def test_a_run_asks_for_main_once_whatever_it_finds(repositories: Repositories, tmp_path: Path) -> None:
    """One fetch in a run, counted as git is given it and not as the script's
    text has it: a call that stands once in the text can be made twice. So
    the script runs with a git that writes down each call and then is the
    machine's, where the run is let through, at main's head and behind it,
    where it is refused, where its commit is none of main's, and where main
    cannot be read, each refusal by the words that are its own."""
    real = shutil.which("git")
    assert real, "the script asks git"
    calls = tmp_path / "calls"
    recording = tmp_path / "recording-git"
    recording.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(calls))}\nexec {shlex.quote(real)} \"$@\"\n",
        encoding="utf-8")
    recording.chmod(0o700)
    fetch = "-C src fetch --quiet --no-tags origin refs/heads/main"

    def fetched(work: Path, script: Path = SCRIPT, says: str = "") -> tuple[int, list[str]]:
        """How a run ended, and the fetches among the calls of git that it made. `says` is what the
        run must have said to a person, where it refused."""
        calls.write_text("", encoding="utf-8")
        ran = _run(work, git=recording, script=script)
        made = calls.read_text(encoding="utf-8").splitlines()
        # Every call is the script's own, in the checkout, and the first asks which commit the run is of.
        assert made and all(line.startswith("-C src ") for line in made), made
        assert made[0] == "-C src rev-parse --verify HEAD^{commit}", made
        assert says in ran.stderr and (ran.returncode == 0) == (says == ""), ran.stderr
        return ran.returncode, [line for line in made if line.split()[2] == "fetch"]

    work = repositories.checkout()
    assert fetched(work) == (0, [fetch])
    # The control of the words: a run that was let through is not taken for one that refused.
    with pytest.raises(AssertionError):
        fetched(work, says=WHAT_UNREAD)
    # A run that main has gone on from, by a commit that left the paths alone, is let through too.
    repositories.commit({"src/app.py": "x = 1\n"})
    assert fetched(work) == (0, [fetch])
    newest = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    assert fetched(work, says=_what_now(newest)) == (1, [fetch])
    # Nor is a refusal taken for another's, or for a run that was let through.
    for other in (WHAT_NOT_MAINS, WHAT_UNREAD, ""):
        with pytest.raises(AssertionError):
            fetched(work, says=other)
    repositories.move_back(repositories.began)
    assert fetched(work, says=WHAT_NOT_MAINS) == (1, [fetch])
    # The control: the same call in a loop is one in the script's text, as its reader has it, and two here.
    source = SCRIPT.read_text(encoding="utf-8")
    once = '    git(checkout, "fetch", "--quiet", "--no-tags", "origin", REF)\n'
    assert source.count(once) == 1
    twice = tmp_path / "twice.py"
    twice.write_text(source.replace(once, "    for _ in range(2):\n    " + once), encoding="utf-8")
    assert _asked_of_git(twice.read_text(encoding="utf-8")) == _asked_of_git(source)
    assert fetched(work, twice, says=WHAT_NOT_MAINS) == (1, [fetch, fetch])
    # And a run that cannot read main asked once too.
    repositories.origin.rename(tmp_path / "moved.git")
    assert fetched(work, says=WHAT_UNREAD) == (1, [fetch])


def test_an_answer_of_gits_that_is_no_text_refuses_with_the_same_words(tmp_path: Path) -> None:
    """Whatever git prints is read. Bytes that are no text are no object's id,
    and the run ends as any that could not read main does: refused, with what
    a person does, with no trace of an error of the script's own, and with
    nothing asked of gh."""
    (tmp_path / "src").mkdir()
    fake = tmp_path / "git-that-prints-no-text"
    fake.write_text("#!/bin/sh\nprintf '\\377\\376\\n'\n", encoding="utf-8")
    fake.chmod(0o700)
    done = _run(tmp_path, git=fake)
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr == (
        "Refusing automated Terraform apply: main could not be compared with this run: "
        "HEAD^{commit} is not one object.\n" + WHAT_UNREAD
    )
    assert done.asked == []


def test_no_fixture_takes_anything_from_the_machines_git(tmp_path: Path) -> None:
    """A new repository is given what the installation's template has, hooks
    among it, and a hook that a commit runs can write anywhere. No repository
    of a fixture's is given a template, none runs a hook from any folder, and
    none reads the attributes that an installation has for every repository."""
    repositories = Repositories(tmp_path)
    work = repositories.checkout()
    for made in (repositories.origin, repositories.author / ".git", work / "src" / ".git"):
        assert made.is_dir() and not (made / "hooks").exists() and not (made / "info").exists(), made
    assert _git(repositories.author, "config", "core.hooksPath") == os.devnull
    assert GIT_ENV["GIT_TEMPLATE_DIR"] == "" and GIT_ENV["GIT_ATTR_NOSYSTEM"] == "1"
    # A run of the script is given the same.
    assert _run(work).returncode == 0 and not (work / "src" / ".git" / "hooks").exists()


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
    assert passed.stdout == _passed(later, later)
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
    # Nor the list that says how git reads a file in, which it reads from beside that one: with
    # this line an `add` of the root's file, which is no UTF-16, fails.
    (home / ".config" / "git" / "attributes").write_text("*.tf working-tree-encoding=UTF-16\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    ours = tmp_path / "ours"
    ours.mkdir()
    repositories = Repositories(ours)
    assert "infra/nodes.tf" in _git(repositories.author, "ls-files").splitlines()
    assert _git(repositories.author, "show", "HEAD:infra/nodes.tf") == "nodes = [17, 18]"
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    _assert_refused(_run(work), repositories.first, later, "infra")


def test_a_stand_in_is_itself_in_a_folder_of_any_name(tmp_path: Path) -> None:
    """A stand-in is a command that a shell reads, with two paths in it. In a
    folder whose name has what a shell reads as its own, a variable's sign or
    a quote, it still runs its own source: one that ran nothing would have
    written nothing down, and a test would find that gh was asked nothing."""
    odd = tmp_path / "a $HOME `x` 'q' \"d\" folder"
    odd.mkdir()
    asked_file = odd / "asked.jsonl"
    # Both of its paths are below that folder: its source, and the interpreter that runs it.
    python = odd / "an interpreter"
    python.symlink_to(sys.executable)
    gh = _stand_in(odd, "gh", FAKE_GH, python)
    assert gh.read_text(encoding="utf-8").count(shlex.quote(str(odd))[:-1]) == 2
    done = subprocess.run(  # noqa: S603 - the stand-in itself
        [str(gh), "run", "list"], capture_output=True, text=True, env={"PATH": "", "FAKE_GH_ASKED": str(asked_file)})
    assert done.returncode == 0 and done.stderr == "" and _asked(asked_file) == [["run", "list"]]
    # And a whole run of the script from such a folder is refused for main's change, with nothing asked.
    repositories = Repositories(odd)
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    _assert_refused(_run(work), repositories.first, later, "infra")


@pytest.mark.parametrize("args", [
    ("src",), ("src", REPOSITORY, "more"), ("--help",), ("",),
    # The second is a repository's name and nothing that gh could read as an option or as another host's.
    ("src", ""), ("src", "repository"), ("src", "-R/x"), ("src", "--repo=a/b"), ("src", "a/b/c"), ("src", "a/"),
    ("src", "/b"), ("src", "a b/c"), ("src", "a/b\n"), ("src", "host.example/a/b"), ("src", "a/-b"),
])
def test_it_takes_the_checkout_and_the_repository_and_nothing_else(
    repositories: Repositories, args: tuple[str, ...],
) -> None:
    """Whatever else it is given, it compares nothing: also when main has
    moved, where a run with the right arguments would say what a person does
    in that repository."""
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
    # The patterns as they are written: everything below the root, which `infra` alone would not
    # be (GitHub would read it as one file's name), and the one file.
    assert triggers["push"]["paths"] == ["infra/**", MARKETS]
    started_by = [path.removesuffix("/**") for path in triggers["push"]["paths"]]
    assert tuple(started_by) == check.PATHS
    assert triggers["pull_request"]["paths"] == triggers["push"]["paths"]
    assert triggers["push"]["branches"] == ["main"]
    assert _outside_the_root(ROOT / "infra") == {MARKETS} <= set(check.PATHS)
    # And that file is the repository's own, by no link: Terraform would read where a link points,
    # and a change there alone changes neither path.
    assert _is_by_no_link(ROOT, MARKETS)


# A call of a function of Terraform's that reads a file, however it is spaced and whatever comment
# stands between its name and its parenthesis. Each is found where it begins, so that none is taken
# into another, and a comment ends where its first end is.
A_COMMENT = r"/\*(?:[^*]|\*(?!/))*\*/|#[^\n]*\n|//[^\n]*\n"
A_READ = re.compile(rf"(?=\b(?:file[a-z0-9]*|templatefile)(?:\s|{A_COMMENT})*\()")
# The one form of such a call that is resolved: its path given whole, from the root's own folder,
# with nothing put into it, and nothing after it.
A_WHOLE_READ = re.compile(r'(?=\b(?:file[a-z0-9]*|templatefile)\("\$\{path\.module\}/[\w.-]+(?:/[\w.-]+)*"\s*[,)])')
# A part of a path that goes up a folder, also where it stands against something that is put in.
A_WAY_UP = re.compile(r"(?:^|/|\})\.\.(?:/|$|\$\{)")


def _is_by_no_link(top: Path, name: str) -> bool:
    """Whether a name below a folder is a file there, and neither it nor a folder that it is in,
    below that folder, is a link."""
    at = top
    for part in Path(name).parts:
        at = at / part
        if at.is_symlink():
            return False
    return at.is_file()


def _outside_the_root(root: Path) -> set[str]:
    """The files outside the root that its Terraform reads, as far as this can tell, and it
    refuses what it cannot tell. The root is one module, in one folder, of `.tf` files alone.
    A call of a function of Terraform's that reads a file (`file`, those whose names begin with
    it, and `templatefile`) is found however it is spaced, and whatever comment stands between
    its name and its parenthesis, and each must give its path whole, as `"${path.module}/..."`
    with nothing put into it: any other is refused, and so is `fileset`, whose pattern is a
    path of its own. Besides, every run of characters that has `..` as a part of a path is
    resolved from the root's folder, wherever it stands, and one that has something put into
    it is refused. Refused too are a root that is a link, a module below the root, another
    path of Terraform's own, a function that takes a
    path apart or makes one whole, a file of Terraform's in another form, a link, and a
    template that reads a file: what the root renders is a `.tftpl` file of its own, named
    whole, and none calls a function that reads one. A line that begins as a comment is read
    as any other is: inside a heredoc it is text, and what it interpolates is read by
    Terraform. What a provider or a module reads is beyond this."""
    # The root is a folder of the repository's own, and no link to one elsewhere.
    assert root.is_dir() and not root.is_symlink(), root.name
    assert sorted(source.parent for source in root.rglob("*.tf")) == [root] * len(list(root.glob("*.tf")))
    # Terraform reads these as it reads `.tf`: JSON, values for variables, and overrides.
    for form in ("*.tf.json", "*.tfvars", "*.tfvars.json"):
        assert not list(root.rglob(form)), form
    # A link is in git as where it points, and Terraform reads what is there.
    assert not [entry.name for entry in root.rglob("*") if entry.is_symlink() and ".terraform" not in entry.parts]
    # A template that the root renders reads no file itself.
    for template in sorted(root.rglob("*.tftpl")):
        assert not A_READ.search(template.read_text(encoding="utf-8")), template.name
    read = set()
    for source in sorted(root.glob("*.tf")):
        code = source.read_text(encoding="utf-8")
        for word in ("path.root", "path.cwd"):
            assert word not in code, (source.name, word)
        # A function that takes a path apart or makes one whole, however its call is spaced.
        assert not re.search(r"\b(?:dirname|abspath|pathexpand)\s*\(", code), source.name
        # Every read of a file gives its path whole, from the root's own folder: each is of that form
        # where it begins.
        assert [m.start() for m in A_READ.finditer(code)] == [m.start() for m in A_WHOLE_READ.finditer(code)], source.name
        # A function that lists files takes a pattern beside its path, which can go anywhere: none is used.
        assert not re.search(r"\bfileset\b", code), source.name
        # What the root renders is one of the templates read above: a `.tftpl` file of the root, named whole.
        rendered = re.findall(r'\btemplatefile\("\$\{path\.module\}/[\w.-]+\.tftpl"', code)
        assert len(rendered) == len(re.findall(r"\btemplatefile\b", code)), source.name
        # No quote ends a path here, and no space is in one: a path is what stands between them.
        for found in re.findall(r'[^\s"]+', code):
            if not A_WAY_UP.search(found):
                continue
            relative = found.removeprefix("${path.module}/")
            assert "${" not in relative and "(" not in relative and ")" not in relative, (source.name, found)
            there = os.path.normpath(os.path.join(root.name, relative))
            if not there.startswith(root.name + "/"):
                read.add(there)
    return read


def test_the_inventory_of_files_outside_the_root_refuses_what_it_cannot_read(tmp_path: Path) -> None:
    root = tmp_path / "infra"
    root.mkdir()
    (root / "main.tf").write_text(
        'locals {\n  a = file("${path.module}/../sites/x.json")\n  b = file("${path.module}/inside.json")\n'
        '}\n', encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json"}
    # A line that begins as a comment is read too: in a heredoc it is text that Terraform interpolates.
    (root / "more.tf").write_text(
        'locals {\n  d = <<-EOT\n    # ${file("${path.module}/../README.md")}\n  EOT\n'
        '  // e = file("${path.module}/../commented.json")\n}\n', encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json", "README.md", "commented.json"}
    # A call inside a string that has other text is read as one that stands alone is, and so is each of two.
    (root / "more.tf").write_text(
        'locals {\n  d = "prefix ${file("${path.module}/../docs/a.md")}${filebase64("${path.module}/../b.md")} after"\n}\n',
        encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json", "docs/a.md", "b.md"}
    # A path that is no call's is resolved as well: what a provider is given, or a module.
    (root / "more.tf").write_text('locals {\n  d = "../README.md"\n}\n', encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json", "README.md"}
    # What it cannot read, it refuses. A read whose path is not given whole from the root's folder:
    # a plain path, one that a function puts together, one with a part put into it, one with more
    # in its string, and a call that is spaced or has a comment in it.
    for text in ('d = file("../README.md")', 'd = file(join("/", ["..", "README.md"]))',
                 'd = file("${path.module}/..${local.suffix}")', 'd = file("${path.module}/../sites/x.json backup")',
                 'd = file ("${path.module}/inside.json")', 'd = file /* notes */ ("${path.module}/inside.json")',
                 'd = file\n    ("${path.module}/inside.json")', 'd = file # notes\n    ("${path.module}/inside.json")',
                 'd = file // notes\n    ("${path.module}/inside.json")', 'd = fileset("${path.module}", "../*")',
                 # A list of files by a pattern that goes up, and a read that a comment before it could take in.
                 'd = fileset("${path.module}/.", "..${local.suffix}")', 'd = fileset("${path.module}", "*.json")',
                 'd = fileset("${path.module}/inside", "*.json")',
                 'file /* input */ = file("${path.module}/inside.json")\n  next = file /* repo */ ("${path.module}/..${local.suffix}")',
                 'file /* input */ = file("${path.module}/inside.json")\n  next = file /* repo */ ("${path.module}/inside.json")',
                 'd = "${path.module}/..${local.suffix}"', 'd = "..${local.suffix}"', 'd = "${local.up}../x"',
                 # Each of these by itself, in no call that reads a file: another path of Terraform's own,
                 # and a function that takes a path apart or makes one whole.
                 "d = path.cwd", 'd = "${path.root}/x"', "d = dirname(path.module)", "d = abspath (path.module)",
                 'd = pathexpand("~/x")',
                 # Another path of Terraform's own, a path taken apart, a module below.
                 'd = file("${path.root}/../README.md")', 'd = file("${dirname(path.module)}/README.md")',
                 'd = file("${dirname (abspath (path.module))}/README.md")',
                 'd = file("${path.cwd}/x")', 'd = file("${var.where}/../x")',
                 # What is rendered is a template by its name, given whole where it is rendered.
                 'd = templatefile("${path.module}/startup.sh", {})', "d = templatefile(local.name, {})",
                 'd = templatefile ("${path.module}/startup.sh.tftpl", {})'):
        (root / "more.tf").write_text(f"locals {{\n  {text}\n}}\n", encoding="utf-8")
        with pytest.raises(AssertionError):
            _outside_the_root(root)
    (root / "more.tf").unlink()
    # Terraform's other forms of a file are refused, and so is a link to a file elsewhere.
    for name, text in (("more.tf.json", '{"locals": {"d": "${file(\\"../README.md\\")}"}}'),
                       ("terraform.tfvars", 'where = ".."\n'), ("more.auto.tfvars.json", '{"where": ".."}')):
        (root / name).write_text(text, encoding="utf-8")
        with pytest.raises(AssertionError):
            _outside_the_root(root)
        (root / name).unlink()
    (root / "linked.json").symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(AssertionError):
        _outside_the_root(root)
    (root / "linked.json").unlink()
    assert _outside_the_root(root) == {"sites/x.json"}
    # A root that is itself a link is refused, though what it points at is read as this one is.
    (tmp_path / "linked-root").symlink_to(root, target_is_directory=True)
    with pytest.raises(AssertionError):
        _outside_the_root(tmp_path / "linked-root")
    # An attribute that is named as a function is, with a comment after it, is no read, and the read
    # after it is its own: the comment ends at its first end, and not at the end of a later one
    # that stands before a parenthesis.
    (root / "more.tf").write_text(
        'locals {\n  file /* input */ = file("${path.module}/inside.json")\n  n = /* the size */ (1 + 2)\n}\n',
        encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json"}
    (root / "more.tf").unlink()
    for call in ('${file("../README.md")}', '${file ("../README.md")}', '${templatefile\t("x", {})}',
                 '${filebase64sha256("x")}', '${file /* repo notes */ ("../README.md")}'):
        (root / "startup.sh.tftpl").write_text(f"echo {call}\n", encoding="utf-8")
        with pytest.raises(AssertionError):
            _outside_the_root(root)
    # A template that names a file and reads none is no such thing, also where the root renders it.
    (root / "startup.sh.tftpl").write_text("cat /etc/profile.d/x.sh\n", encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json"}
    (root / "more.tf").write_text(
        'locals {\n  d = templatefile("${path.module}/startup.sh.tftpl", {})\n}\n', encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json"}
    (root / "more.tf").unlink()
    (root / "startup.sh.tftpl").unlink()
    assert _outside_the_root(root) == {"sites/x.json"}
    (root / "child").mkdir()
    (root / "child" / "main.tf").write_text('locals {\n  e = file("${path.root}/../README.md")\n}\n', encoding="utf-8")
    with pytest.raises(AssertionError):
        _outside_the_root(root)
    # The file outside the root is one of its own, by no link, and in no folder that is one.
    (tmp_path / "sites").mkdir()
    (tmp_path / "sites" / "x.json").write_text("[]\n", encoding="utf-8")
    assert _is_by_no_link(tmp_path, "sites/x.json") and not _is_by_no_link(tmp_path, "sites/none.json")
    (tmp_path / "sites" / "y.json").symlink_to(tmp_path / "sites" / "x.json")
    assert not _is_by_no_link(tmp_path, "sites/y.json")
    (tmp_path / "linked").symlink_to(tmp_path / "sites", target_is_directory=True)
    assert (tmp_path / "linked" / "x.json").is_file() and not _is_by_no_link(tmp_path, "linked/x.json")


def test_the_workflow_asks_after_each_plan_and_before_each_apply() -> None:
    """The check is one of the guards that every plan passes: inside
    guard_plan, which runs after a plan is made and right before it is applied,
    for the first apply and for the one retry. It is the first of the guards:
    a plan of what main no longer has can be one that the guard against
    deletions or a restricted release's refuses as well, and a run that one
    of those refused first would end without the words for a person that
    this one has. The autoscaler's stays the last."""
    jobs = _workflow()["jobs"]
    assert isinstance(jobs, dict)
    steps = jobs["apply"]["steps"]
    step = next(s for s in steps if s.get("name") == "Apply reviewed plan")
    assert "if" not in step and "continue-on-error" not in step
    lines = [line.strip() for line in step["run"].splitlines()]
    assert lines.count(CALL) == 1
    guards = lines[lines.index("guard_plan() {") + 1 : lines.index("}")]
    commands = [line for line in guards if line and not line.startswith("#")]
    # What the workflow says of the check, above its call, is the check's own rule.
    said = " ".join(line.lstrip("# ") for line in guards[: guards.index(CALL)])
    assert ("Asked after the plan is made, so a plan is refused whenever a commit of main after the run's own has "
            "by then changed the paths that start this workflow, also where a later commit put them back as the "
            "run has them. A commit that changes none of those paths refuses nothing.") in said
    assert "started a run of its own" not in said
    assert "passed where main has them again" not in said
    # The guards are these lines and no other, in this order: this check first, given the checkout and
    # the repository's name, then one reading of the saved plan for each other check, a restricted
    # release's inside the test of that release's own setting. A check that is added, moved, or put
    # under another release's setting changes this list.
    assert commands == GUARDS
    # A guard that refuses ends the step there: the step's shell stops at the
    # first command that fails, and nothing in the function turns that off
    # or returns.
    assert step["shell"] == "bash" and lines[0] == "set -euo pipefail"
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
    # The job is these steps, in this order, and no other: an action by its name, a command of
    # one line by its text. The plan that the first guards pass is the one that the step before
    # made, and saved where the guards and the apply read it.
    assert [s.get("uses", "").split("@")[0] or s.get("run") if s is not step else s["name"] for s in steps] == [
        "actions/checkout",
        "Lore-Hex/quill-router/.github/actions/aws-credentials",
        "Lore-Hex/quill-router/.github/actions/gcp-auth",
        "Lore-Hex/quill-router/.github/actions/setup-gcloud",
        "Lore-Hex/quill-router/.github/actions/setup-terraform",
        "terraform -chdir=src/infra init",
        "python3 src/infra/tools/mask_quota_contact.py src/infra",
        "terraform -chdir=src/infra plan -out=tfplan",
        'python3 src/infra/tools/release_scope.py >> "$GITHUB_ENV"',
        "Apply reviewed plan",
    ]
    assert not any("if" in s or "continue-on-error" in s or "working-directory" in s for s in steps)
    # Nor does a step, the job or the workflow have a setting other than these: none that a step takes
    # from above it, as a folder to run in or leave to go on after a failure would be.
    assert all(_is_a_plain_step(s) for s in steps if s is not step)
    assert _is_a_plain_step({"name": "x", "uses": "an/action@1", "with": {}}) and _is_a_plain_step({"run": "x", "env": {}})
    for setting in ("if", "working-directory", "continue-on-error", "timeout-minutes", "id", "defaults", "shell"):
        assert not _is_a_plain_step({"name": "x", "run": "y", setting: "z"}), setting
    # The one step that names its shell is the last, and names bash and no more: a step that named
    # another, or bash with a flag, could make no plan, or go on after a refusal.
    assert steps[-1] is step and sorted(step) == ["env", "name", "run", "shell"]
    assert sorted(jobs["apply"]) == ["if", "permissions", "runs-on", "steps"]
    assert sorted(str(key) for key in _workflow()) == ["True", "concurrency", "jobs", "name", "permissions"]
    # The checkout that the script asks is the job's own, of the run's commit, and it keeps the
    # credentials that a fetch needs. No step's own commands name git; what this script asks of
    # git is held by the test of its calls.
    assert steps[0]["with"] == {"path": "src"}
    assert not any(re.search(r"\bgit\b", str(s.get("run", ""))) for s in steps)
    # Every command of Terraform's in the workflow, job by job, with a line that is continued
    # read as one. In the apply job each is one of these, in this order, but for the guards'
    # own readings of the saved plan: nothing else makes, saves or applies a plan.
    reading = READING
    assert [line for line in _terraform(jobs["apply"]) if not line.startswith(reading)] == [
        "terraform -chdir=src/infra init",
        "terraform -chdir=src/infra plan -out=tfplan",
        'terraform -chdir=src/infra apply tfplan 2>&1 | tee "$RUNNER_TEMP/terraform-apply.log" || codes=("${PIPESTATUS[@]}")',
        # The plan whose apply failed, read for what decides the one retry.
        'terraform -chdir=src/infra show -json tfplan > "$RUNNER_TEMP/terraform-applied-plan.json"',
        "terraform -chdir=src/infra plan -out=tfplan",
        "terraform -chdir=src/infra apply tfplan",
    ]
    assert [line for line in _terraform(jobs["apply"]) if line.startswith(reading)] == [
        line for line in GUARDS if "terraform" in line]
    assert sorted(jobs) == ["apply", "release-coordinator", "validate"]
    assert _terraform(jobs["validate"]) == [
        "terraform -chdir=infra fmt -check", "terraform -chdir=infra init -backend=false",
        "terraform -chdir=infra validate",
    ]
    assert _terraform(jobs["release-coordinator"]) == []
    # And nothing in the workflow gives a command of Terraform's an argument from outside its line.
    assert "TF_" not in WORKFLOW.read_text(encoding="utf-8")
    # Nor does it set a variable of git's, which would be the script's git's too: how git reads a
    # path's name, where it looks for a repository, what it takes for its configuration.
    assert not re.search(r"\bGIT_", WORKFLOW.read_text(encoding="utf-8"))


def _is_a_plain_step(step: dict[str, object]) -> bool:
    """Whether a step has nothing but its name, its action or its command, and what those are
    given: no condition, folder, shell, time limit or leave to fail of its own, and nothing else."""
    return set(step) <= {"name", "uses", "with", "env", "run"}


READING = "terraform -chdir=src/infra show -json tfplan | "
# guard_plan, line for line: each check, and the setting that a restricted release's is under.
GUARDS = [
    CALL,
    READING + "python3 src/scripts/deploy/check_terraform_plan.py",
    'if [[ "${STANDBY_WIF_ONLY:-false}" == true ]]; then',
    READING + "python3 src/infra/tools/check_standby_wif_plan.py",
    "fi",
    'if [[ "$WEBFONTS_ONLY" == true ]]; then',
    READING + "python3 src/infra/tools/check_webfont_plan.py",
    "fi",
    'if [[ "$NYTE_404_ONLY" == true ]]; then',
    READING + "python3 src/infra/tools/check_nyte_404_plan.py",
    "fi",
    READING + "(cd src && python3 -m scripts.deploy.check_gateway_autoscaler_plan)",
]


def _terraform(job: dict[str, object]) -> list[str]:
    """The lines of a job's steps that have the word terraform, as a shell reads them: what a
    backslash continues on the next line is joined to it with the next line's own space, and
    each is given with one space between its words. The word is also the end of a path. A
    comment continues nothing, and a line that may have one is taken to, where a `#` begins the
    line or follows a space or a character that ends a command's word: the line after it is
    then read by itself, where a command on it is found."""
    steps = job["steps"]
    assert isinstance(steps, list)
    found = []
    for step in steps:
        whole = ""
        for line in str(step.get("run", "")).splitlines():
            whole += line
            if whole.endswith("\\") and not re.search(r"(?:^|[\s;&|()<>])#", whole):
                whole = whole[:-1]
                continue
            if re.search(r"(?<![\w.-])terraform(?![\w./-])", whole):
                found.append(" ".join(whole.split()))
            whole = ""
        assert not whole, whole
    return found


def test_the_lines_of_terraforms_are_read_as_a_shell_reads_them() -> None:
    job: dict[str, object] = {"steps": [
        {"uses": "an/action@1"},
        {"run": "terraform -chdir=src/infra \\\n  plan \\\n  -out=tfplan\necho terraform-apply.log\n"},
        {"run": "  if true; then terraform apply tfplan; fi\ncat src/terraform/x\n./terraform.sh\n"},
        # A line that is continued keeps the next line's space, and a path can end in the word.
        {"run": "terraform\\\n  -chdir=src/infra plan -out=tfplan\n/usr/bin/terraform apply tfplan\nterra\\\nform init\n"},
        # A comment's backslash continues nothing, alone on its line or after a command: the line
        # after it is a command of its own.
        {"run": "# the old path ends in infra\\\nterraform -chdir=infra \\\n  plan\necho x # a note \\\nterraform validate\n"},
        # And a comment begins after what ends a command as it does after a space.
        {"run": "echo ok;# the old path ends in infra\\\nterraform -chdir=infra init\n(true)# note \\\nterraform fmt\n"},
    ]}
    assert _terraform(job) == [
        "terraform -chdir=src/infra plan -out=tfplan", "if true; then terraform apply tfplan; fi",
        "terraform -chdir=src/infra plan -out=tfplan", "/usr/bin/terraform apply tfplan", "terraform init",
        "terraform -chdir=infra plan", "terraform validate", "terraform -chdir=infra init", "terraform fmt",
    ]


def _commands(workflow: dict[object, object]) -> list[list[str]]:
    """What every step of every job of a workflow runs, with its job and its name, in order."""
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    return [[name, str(step.get("name", "")), str(step.get("run", ""))] for name in sorted(jobs) for step in jobs[name]["steps"]]


def test_the_commands_of_the_workflow_are_the_ones_that_were_read() -> None:
    """The assertions here read the workflow's commands as a shell reads them,
    as far as their readers go, and no reader of a shell's text reads all that
    a shell does. So what every step of every job runs is also held whole, a
    comment in it too: a change of it fails here until it is read against
    these tests and its digest written down. An action's pin is no command,
    and is not held here."""
    workflow = _workflow()
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict) and sorted(jobs) == ["apply", "release-coordinator", "validate"]
    commands = _commands(workflow)
    assert hashlib.sha256(json.dumps(commands).encode("utf-8")).hexdigest() == (
        "34167a7ff90ffdfcca2cf137e98a583737b3282f87bd05d90fc2d832a2278f0e")
    # The control: one more line in a step, a comment too, is another digest.
    more = [[job, name, run + ("# a note\n" if name == "Apply reviewed plan" else "")] for job, name, run in commands]
    assert more != commands and json.dumps(more) != json.dumps(commands)


def _asked_of_git(source: str) -> list[tuple[str, ...]]:
    """What a script's code asks of git, in the order written: the words that each call of git()
    begins with after the checkout, and those that a list which names git itself begins with.
    The code is read as Python reads it, so how a word is quoted or a call is spaced changes
    nothing."""
    asked = []
    nodes = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call | ast.List)]
    for node in sorted(nodes, key=lambda node: (node.lineno, node.col_offset)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "git":
            given = node.args[1:]
        elif isinstance(node, ast.List) and node.elts and isinstance(node.elts[0], ast.Constant) and node.elts[0].value == "git":
            given = node.elts
        else:
            continue
        begins = []
        for word in given:
            if not (isinstance(word, ast.Constant) and isinstance(word.value, str)):
                break
            begins.append(word.value)
        asked.append(tuple(begins))
    return asked


def test_the_check_starts_nothing_and_calls_no_api_of_githubs() -> None:
    """All that the script runs is git, in the checkout that it is given, and
    all that git asks of GitHub is main's commits, by a fetch. The script has
    no word of gh, of a dispatch or of a run started again but in what it
    prints for a person, and the job has no more permission than before the
    check: to read the repository and to get its cloud credentials."""
    source = SCRIPT.read_text(encoding="utf-8")
    code = source[source.index('"""', 3) + 3:]
    assert code.count("subprocess.run(") == 1 and code.count('["git", "-C", checkout, *args]') == 1
    assert sorted(
        node.attr for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "subprocess"
    ) == ["SubprocessError", "run"]
    for word in ('"gh"', "workflow_dispatch", "operation=", "--ref", "import json", "GH_TOKEN", "GITHUB_", "environ"):
        assert word not in code, word
    assert re.findall(r"^(?:import|from) (\S+)", code, re.MULTILINE) == ["__future__", "re", "subprocess", "sys"]
    printed = [line for line in code.splitlines() if re.search(r"\bgh ", line)]
    assert [line.strip().split(" --repo")[0] for line in printed] == ['return f"gh run list', 'return f"gh run rerun ID']
    # What it asks of git: two commits by their names, one fetch, and what main's commits are and have.
    assert _asked_of_git(source) == [
        ("git", "-C"), ("rev-parse", "--verify"), ("ls-tree",), ("rev-list", "--first-parent"),
        ("rev-list", "--parents", "-n", "1"), ("fetch", "--quiet", "--no-tags", "origin"),
    ]
    # However a call is written: one with other quotes, and one that is not made through git().
    more = source + "\n\ndef more(checkout):\n    git (checkout, 'fetch', \"--all\")\n    return ['git', 'fetch']\n"
    assert _asked_of_git(more)[-2:] == [("fetch", "--all"), ("git", "fetch")]
    workflow = _workflow()
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    apply = jobs["apply"]
    assert apply["permissions"] == {"contents": "read", "id-token": "write"}
    assert "permissions" not in workflow or workflow["permissions"] in ({}, {"contents": "read"})
    # What the refusal tells a person to start again is a run that a push to main started, of this
    # workflow, whose apply job runs for a push: the same run again, with the title that it had.
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict) and triggers["push"]["branches"] == ["main"]
    assert apply["if"] == (
        "${{ github.repository == 'Lore-Hex/quill-router' && github.ref == 'refs/heads/main' && "
        "(github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && inputs.operation == 'terraform')) }}"
    )
    scope = next(s for s in apply["steps"] if s.get("name") == "Read the release scope from the commit title")
    assert scope["env"] == {
        "EVENT_NAME": "${{ github.event_name }}",
        "HEAD_COMMIT_MESSAGE": "${{ github.event.head_commit.message }}",
    }


def _hides_nothing(text: str, ends: int) -> bool:
    """Whether a page hides nothing of what it has down to a place: no markup of its own stands
    above that place, and the page has no comment anywhere, opened or closed."""
    return "<" not in text[:ends] and ">" not in text[:ends] and "<!--" not in text and "-->" not in text


def test_the_readme_says_what_a_person_does_after_a_refusal() -> None:
    """The operating instructions say what the check refuses, that it starts
    nothing, which run applies what main has and that the refusal names its
    commit, that a run which is started again is one that a push started, and
    what is as it was before the check."""
    text = (ROOT / "infra" / "README.md").read_text(encoding="utf-8")
    readme = " ".join(text.split())
    for sentence in (
        "A run applies the commit it was started for, so `scripts/deploy/check_apply_is_of_main.py` also refuses, "
        "after each plan is made, a run that is not then of main's newest change of `infra/**` or `markets.json`: "
        "a run of a commit from before that change, one that waited or that somebody started again, does not "
        "apply its plan.",
        "It is refused once a commit of main after its own has changed those paths, and it stays refused where a "
        "later commit puts them back as it has them.",
        "A commit that changes neither path refuses no run, so a run of an earlier commit that only such "
        "commits came after is let through.",
        "It is the first check of a plan, before the one against deletions and those of a restricted release "
        "(`[...-only]` in the title of the pushed commit).",
        "A run that this check refuses starts no other run, and neither does one that could not read main: each "
        "ends as failed, and says what a person does.",
        "What main has at these paths is applied by main's own run, the run of this workflow that the push of "
        "main's newest commit that changed them started.",
        "(A change comes to main as one commit, by one push, whose run is of that commit.)",
        "The run that is refused names that commit, from main's commits as it fetched them: nobody names it from "
        "a clone of their own.",
        "Every command of `gh` here names GitHub's host, so none goes to another that a shell has set; `gh` is "
        "signed in to github.com for them.",
        "A run that ended in success has applied its commit: what main had at these paths when the run that was "
        "refused fetched main, and nothing that was merged after.",
        "A refusal says what was so when its run fetched main, and the newest one is the one to go by.",
        "One that has not ended may still, and may not: a run that waits can lose the one waiting place of the "
        "workflow's concurrency group to a later run, and one that runs can end at a lock.",
        "One that ended otherwise is started again, by its id (`gh run rerun ID --repo github.com/Lore-Hex/quill-router`, or "
        "\"Re-run all jobs\" on its page), where its commit has this check: its "
        "`.github/workflows/infra-apply.yml` runs `scripts/deploy/check_apply_is_of_main.py`.",
        "Started again, it is of the commit that it was of and by the push that it was by, so a restricted "
        "release's own run is restricted again, by its title, however often it is started.",
        "GitHub starts a run again only for some time after it first ran: one that it starts no more is as one "
        "that was never made, below.",
        "A run of a commit that has this check applies no plan that the check has not let through, whichever run "
        "is started again, and the check lets through only a run of main's newest commit that changed these "
        "paths, or of a later commit that left them alone.",
        "The commit that a refusal named can be an earlier one by the time a person reads it: where its run is "
        "started again and comes to the check, it is refused in its turn.",
        "The run of an earlier push is refused also where its files at these paths are the same as main's now.",
        "A run of a commit that does not have this check, one from before it or one of a change that took it "
        "out, applies without it, and none of those is started again from this text.",
        "A run that could not read main names no commit.",
        "It is started again once main can be read, where a push started it and its commit itself changed one of "
        "these paths from the commit before it.",
        "No other run that could not read main is started again from this text: the title that restricts a run of "
        "a commit that left these paths alone is that commit's, and not that of the change that it would apply.",
        "A run of a commit that main does not have behind it along first parents, as after main was moved back, "
        "names none either, and applies nothing while main does not have it: what main has is for a run of "
        "main's own, a later push's that changes these paths or a dispatch by hand, as below.",
        "A list that is empty does not say that the push made no run: GitHub lists a run some time after its "
        "push.",
        "Look again later, and start nothing in its place.",
        "A push makes no run where its commit's message tells GitHub to make none (`[skip ci]`, or another of "
        "the forms that GitHub documents for it), and GitHub can fail to make one.",
        "Where none was made, no run of that commit is there to start again: what main has at these paths is "
        "unapplied until a later run of main applies it, and the run of the next push that changes them is main's "
        "own from then.",
        "A dispatch by hand (`gh workflow run infra-apply.yml --repo github.com/Lore-Hex/quill-router --ref main -f "
        "operation=terraform`) is a run of main's commit as it is when the dispatch is made.",
        "As before this check, the title of no push restricts it: it applies everything that its commit has at "
        "these paths, a restricted release's change among it, with no check of that release's.",
        "So neither an empty list nor a refusal is by itself a reason for one.",
        "Started again, a dispatch is a dispatch again, and no title restricts it then either: nothing here says "
        "to start one again, and whether to is decided as making one is.",
        "A restricted release is merged once what was merged before it at these paths is applied.",
        "While an earlier change is not applied, a run of it that comes to this check after the release is merged "
        "is refused, and that change, unless the release takes it back, can be in the release's plan, where the "
        "release's own check can refuse it: nothing is applied then until a later push that changes these paths, "
        "or a dispatch by hand, applies main, as when a restricted release's check refuses for any other reason.",
        "A run can also end with nothing applied before its plan is made, because another apply holds the state's "
        "lock or a provider fails.",
        "When what stopped it is over, see whether a run of main as it is now has applied or waits.",
        "If none has, the run that ended so is started again where a push started it and its commit itself "
        "changed one of these paths from the commit before it, and where that commit has this check: where it "
        "makes a plan then, the check lets it through or refuses it as above.",
        "No other run that ended so is started again from this text.",
    ):
        assert readme.count(sentence) == 1, sentence
    # Nothing is left of the instructions that earlier forms of the check needed: one started a run,
    # and one had a person name main's commit from a clone of their own.
    for gone in ("reverted on main", "mended there", "is asked for", "starts it again", "looks for",
                 "from the first command", "FETCH_HEAD", "rev-list", "git/ref/heads/main", "gh api", "git fetch",
                 "is not then what main has"):
        assert gone not in readme, gone
    # Nor does the part about this check have a person read anything from a clone of their own, say when a
    # list has been empty for long enough, or say that a success leaves nothing to do: a dispatch follows
    # from neither an empty list nor a refusal.
    # The part about this check is its whole section, from its heading to the next one.
    begins = text.index("## Every apply re-asserts the whole root\n")
    ends = text.index("\n## ", begins + 1)
    assert text[ends:].startswith("\n## Running Terraform\n")
    part = " ".join(text[begins:ends].split())
    for gone in ("git log", "an hour", "has applied what main has", "nothing is left to do", "neither of which",
                 "is applied then as it was before this check", "it is refused, and names the commit whose run is",
                 "started a run of its own", "when the refusal was printed", "does not decide what is applied",
                 "names the newer", "no run of that commit applies main", "start the run that ended so again",
                 "A run that is started again is of the commit", "where a push started it, it is started again",
                 "the run that ended so, where a push started it, is started again", "asks it, whichever",
                 "does not ask it", "and asks then", "it comes to the check then", "comes to this check as any run",
                 "has the check, since", "from before this check applies without it", "started again, is then refused"):
        assert gone not in part, gone
    # And a run is started again only where its commit has the check, which the first place says how to see:
    # said of the run that a refusal names and of one that ended before its plan. A run that could not read
    # main ran the check.
    assert part.count("where its commit has this check: its") == part.count("where that commit has this check") == 1
    assert part.count("has this check") == 3 and part.count("does not have this check") == 1
    # A push's run is started again only where its commit is itself a change of these paths: said of a
    # run that could not read main, and of one that ended before its plan.
    assert part.count("where a push started it and its commit itself changed one of these paths from the commit "
                      "before it") == 2 and part.count("where a push started it") == 2
    # And nothing in the part is hidden from the one who reads the page: neither it nor anything before
    # its end has markup of its own, and the file has no comment that a page does not show.
    assert _hides_nothing(text, ends)
    # The controls, on a page of three parts: markup above the second part's end, in it, and a comment
    # that opens or closes below it.
    page = "# A\n\nabove\n\n## B\n\nthe part\n\n## C\n\nbelow <x>\n"
    assert _hides_nothing(page, page.index("\n## C"))
    for hidden in (page.replace("above", "<!-- above"), page.replace("above", "a > b"),
                   page.replace("the part", "the <i part"), page.replace("below <x>", "below <!-- x"),
                   page.replace("below <x>", "below --> x")):
        assert hidden != page and not _hides_nothing(hidden, hidden.index("\n## C")), hidden
    # The part is held whole, since a sentence that is added says something too: a change of it fails
    # here until it is read against what this test says of it, and its digest written down.
    assert hashlib.sha256(part.encode("utf-8")).hexdigest() == (
        "5123d0897066859ea9330b794933534857e5bb82fbc14279e6a9ca76fbf72ba2")
    script = SCRIPT.read_text(encoding="utf-8")
    assert not re.search(r"`git [^`]*`", part) and "nothing is left to do" not in script
    for gone in ("by the earlier commit's title", "when this run fetched main is applied",
                 "this run, where a push started it, is started again", "is of main's newest change of these paths",
                 "It asks this again then", "A run that is started again asks this again"):
        assert gone not in script, gone
    assert part.count("dispatch by hand") == 3 and part.count("gh workflow run") == 1
    # The command that lists a commit's run is the one that the refusal prints, on a line of its own.
    lines = [line.strip() for line in text.splitlines()]
    assert lines.count(check.its_run("Lore-Hex/quill-router", "COMMIT")) == 1
    assert check.again("Lore-Hex/quill-router") in readme
    # Every command of gh's that it has names the repository with GitHub's host: none is left to
    # what a shell has set.
    commands = re.findall(r"`(gh [^`]+)`", readme) + [line for line in lines if line.startswith("gh ")]
    assert len(commands) == 3 and "$(gh " not in text, commands
    for command in commands:
        assert " --repo github.com/Lore-Hex/quill-router" in command, command
    # The change that adds the check changes the paths, as the README says of it: this file is below the root.
    assert (ROOT / "infra" / "README.md").is_file() and check.PATHS[0] == "infra"
    # The dispatch by hand that the README names is the workflow's own, with its default operation.
    triggers = _workflow().get("on", _workflow().get(True))
    assert isinstance(triggers, dict)
    operation = triggers["workflow_dispatch"]["inputs"]["operation"]
    assert operation["default"] == "terraform" and "terraform" in operation["options"]
