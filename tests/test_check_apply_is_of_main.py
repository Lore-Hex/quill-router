"""The apply workflow applies a plan only of infrastructure that main still has.

A run applies the commit that it was started for. One of an earlier commit,
that waited behind another or was started again, has what a later change took
out, and its plan would put that back. scripts/deploy/check_apply_is_of_main.py
refuses it, after each plan is made and before that plan is applied, by the
files that the plan is made from: a later commit that changes none of them
refuses nothing. A run that it refuses starts no other run and asks GitHub
nothing: it says what a person does.

The repositories here are real ones, in a temporary folder: an origin, an
author who pushes main to it, and a shallow checkout below a working folder,
as the job has it. `gh` is never GitHub's here: every run of the script finds
first a stand-in that writes down what it was asked, and no test finds that
it was asked anything."""

from __future__ import annotations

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
# What the naming command asks of GitHub: the commit that main is at, of GitHub's own host by name.
QUESTION = ["api", "--hostname", "github.com", f"repos/{REPOSITORY}/git/ref/heads/main", "--jq", ".object.sha"]
MAINS = "gh " + " ".join(QUESTION)
NEWEST = (
    'test "$(git rev-parse --is-shallow-repository)" = false && '
    'main=$({mains}) && git fetch --no-tags {of} "$main" && '
    'git log -1 --format=%H "$main" -- :/infra :/sites/token-exchange/markets.json'
)
WHAT_NOW = (
    "This plan is not applied, and this run starts no other.\n"
    "What main has at these paths is applied by main's own run: the run of this workflow that the push of "
    "main's newest commit that changed them started. That commit, by a command that prints nothing in a "
    "clone that lacks a part of main's history:\n"
    f"  {NEWEST.format(mains=MAINS, of=f'https://github.com/{REPOSITORY}.git')}\n"
    "Its run, and how it ended:\n"
    f"  gh run list --repo github.com/{REPOSITORY} --workflow infra-apply.yml --event push --commit COMMIT\n"
    "If that run ended in success, nothing is left to do. If it has not ended, or none is listed, look "
    "again later, from the first command on. If it ended otherwise, name the commit once more, by the first "
    "command, and only if it is the same commit still, start that run again, which restricts it as that "
    "commit's title did:\n"
    f"  gh run rerun ID --repo github.com/{REPOSITORY}\n"
    "Start no other run again for this, and none in the place of a run that is not listed: infra/README.md "
    "says when a push made no run, and what applies main then.\n"
)
# The stand-in writes down what it was asked, and no test finds that it was asked anything.
FAKE_GH = """import json, os, sys
with open(os.environ["FAKE_GH_ASKED"], "a", encoding="utf-8") as asked:
    asked.write(json.dumps(sys.argv[1:]) + "\\n")
"""
# The stand-in for the one question that the naming command asks of GitHub. It writes down what
# it was asked, and answers that question alone, with the commit that the test has main at.
FAKE_GH_MAIN = """import json, os, sys
with open(os.environ["FAKE_GH_ASKED"], "a", encoding="utf-8") as asked:
    asked.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:] != json.loads(os.environ["FAKE_GH_QUESTION"]):
    sys.exit(1)
print(os.environ["FAKE_GH_MAIN"])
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
        _git(self.author, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        return _git(self.author, "rev-parse", "HEAD")

    def checkout(self, name: str = "work") -> Path:
        """The job's: a shallow checkout of main as it is now, at src below a working folder."""
        work = self.tmp_path / name
        work.mkdir()
        _git(work, "clone", "--quiet", "--depth=1", self.origin.as_uri(), "src")
        return work


def _stand_in(bin_dir: Path, name: str, source: str) -> Path:
    """A command of that name in the folder, which runs the source. Its two paths are quoted for
    the shell that reads the command: a folder's name can have anything in it, and a `$` there
    would be read as a variable's."""
    script = bin_dir / f"fake_{name}.py"
    script.write_text(source, encoding="utf-8")
    command = bin_dir / name
    command.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B {shlex.quote(str(script))} "$@"\n', encoding="utf-8")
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


def _run(work: Path, *args: str, git: Path | None = None) -> Ran:
    """Run the script as the job does, with a stand-in for gh that writes down what it is asked,
    and with the machine's git or the stand-in for it that the test gives."""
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
        [sys.executable, "-B", str(SCRIPT), *(args or ("src", REPOSITORY))], cwd=work, capture_output=True, text=True,
        # Nothing of the machine's own path: only this git and this gh. And no repository but one
        # below the working folder: git looks for one in every folder above the one it is asked
        # in, and the folder that a test is given can be inside a checkout of this repository.
        env={**GIT_ENV, "PATH": str(bin_dir), "FAKE_GH_ASKED": str(asked_file),
             "GIT_CEILING_DIRECTORIES": str(work.resolve())},
    )
    return Ran(done, _asked(asked_file))


def _assert_refused(refused: Ran, ours: str, mains: str, *paths: str) -> None:
    """Refused for a change of those paths, with the words for it, and for nothing else: an error
    of git's, or one of the script's own, would end the run with the same status."""
    assert refused.returncode == 1 and refused.stdout == "" and refused.asked == []
    assert refused.stderr == (
        f"Refusing automated Terraform apply: this run is of {ours}, and main, at {mains}, "
        f"has since changed {', '.join(paths)}.\n" + WHAT_NOW
    )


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
    names the machine is refused where the removal's change is on main when
    the check asks. (One that comes to main after that, and before the apply,
    is not seen: the check is of one moment, as the workflow's comment says.)
    The refusal starts nothing and asks GitHub nothing. It says what a person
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


def test_both_paths_changed_are_both_named(repositories: Repositories) -> None:
    work = repositories.checkout()
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n", MARKETS: "[1]\n"})
    _assert_refused(_run(work), repositories.first, later, "infra", MARKETS)


def _named(
    clone: Path, origin: Path, *, fetched_from: Path | None = None, github_says: str | None = None,
    question: list[str] | None = None,
) -> Ran:
    """The printed command, run in a clone as a person's shell runs it. The fixture's origin is
    GitHub: the stand-in gh answers with the commit that the origin has main at, or with what
    the test says GitHub answers, and the fetch is from the origin, or from the repository that
    the test says git reads GitHub's address as."""
    of = (fetched_from or origin).as_uri()
    command = check.newest_change(of, check.mains_commit(REPOSITORY))
    assert command == NEWEST.format(mains=MAINS, of=of)
    # What a fetch leaves behind is not read, and the one commit is read twice by its id.
    assert "FETCH_HEAD" not in command and command.count('"$main"') == 2 and command.count(MAINS) == 1
    bin_dir = origin.parent / f"named-{len(list(origin.parent.iterdir()))}"
    bin_dir.mkdir()
    real = shutil.which("git")
    assert real and os.pathsep not in str(bin_dir)
    (bin_dir / "git").symlink_to(real)
    _stand_in(bin_dir, "gh", FAKE_GH_MAIN)
    asked_file = bin_dir / "asked.jsonl"
    done = subprocess.run(  # noqa: S603 - the script's own printed command in a temporary repository
        ["/bin/sh", "-c", command], cwd=clone, capture_output=True, text=True,
        env={**GIT_ENV, "PATH": str(bin_dir), "FAKE_GH_ASKED": str(asked_file),
             "FAKE_GH_QUESTION": json.dumps(QUESTION if question is None else question),
             "FAKE_GH_MAIN": _git(origin, "rev-parse", "refs/heads/main") if github_says is None else github_says},
    )
    return Ran(done, _asked(asked_file))


def _names(clone: Path, origin: Path, *, fetched_from: Path | None = None) -> str:
    """The commit that the printed command names, having asked GitHub its one question."""
    named = _named(clone, origin, fetched_from=fetched_from)
    assert named.returncode == 0 and named.asked == [QUESTION], named.stderr
    return named.stdout.strip()


def test_the_commit_that_a_person_is_sent_to_is_mains_newest_change_of_the_paths(repositories: Repositories) -> None:
    """The refusal sends a person to the run of one commit: main's newest that
    changed the paths, by a command that it prints. Main moves every hour by
    commits that change none of them, so that is seldom main's newest commit.
    And it is not any commit whose files are the same as main's: a change
    that was taken back and then made again, by a restricted release, leaves
    an earlier commit with the same files, whose run is restricted by another
    title or by none. The command names the release's commit then, and at
    each moment before the one that was the newest change then: a person who
    names it anew before a run is started again is not left with an old one."""
    author, origin = repositories.author, repositories.origin
    first = repositories.commit({"infra/nodes.tf": "nodes = [17, 18, 19]\n"}, "a change that no title restricts")
    assert _names(author, origin) == first
    back = repositories.commit({"infra/nodes.tf": "nodes = [17, 18]\n"}, "take it back [skip ci]")
    assert _names(author, origin) == back
    release = repositories.commit({"infra/nodes.tf": "nodes = [17, 18, 19]\n"}, "[nyte-404-only] the same again")
    assert _names(author, origin) == release
    newest = repositories.commit({"src/app.py": "print()\n"}, "a commit that changes none of the paths")
    assert len({first, back, release, newest}) == 4
    for path in check.PATHS:
        assert _git(author, "rev-parse", f"{first}:{path}") == _git(author, "rev-parse", f"{release}:{path}")
    assert _names(author, origin) == release
    # A change of the one file outside the root is such a change as well.
    markets = repositories.commit({MARKETS: "[1]\n"})
    repositories.commit({"src/app.py": "pass\n"})
    assert _names(author, origin) == markets
    # From any folder of the clone: the paths are named from its top.
    assert _names(author / "infra" / "tools", origin) == markets
    # In a clone whose own name for main a fetch does not move, and that is behind: what is asked
    # is the commit that GitHub named. Such a clone's `origin/main` still names the first of these commits.
    behind = repositories.tmp_path / "behind"
    _git(repositories.tmp_path, "clone", "--quiet", origin.as_uri(), "behind")
    _git(behind, "config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")
    _git(behind, "update-ref", "refs/remotes/origin/main", first)
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    assert _names(behind, origin) == later
    assert _git(behind, "rev-parse", "refs/remotes/origin/main") == first
    # And in a clone that lacks a part of the history, where the oldest commit that it has would
    # look like one that changed everything, the command names nothing.
    work = repositories.checkout("shallow")
    repositories.commit({"src/app.py": "print(1)\n"})
    assert _git(work / "src", "rev-parse", "--is-shallow-repository") == "true"
    # It ends at its first test, which git answered: nothing was asked of GitHub, nothing was
    # fetched, and nothing was said, an error of git's own either.
    shallow = _named(work / "src", origin)
    assert (shallow.returncode, shallow.stdout, shallow.stderr, shallow.asked) == (1, "", "", [])
    assert not (work / "src" / ".git" / "FETCH_HEAD").exists()
    # Where git reads GitHub's address as another repository's, a mirror that a rule of the
    # person's sends it to, and that one is behind: GitHub's own answer is of a commit that the
    # mirror has not, the fetch fails, and no commit is named. An older one is not named.
    person = repositories.tmp_path / "person"
    _git(repositories.tmp_path, "clone", "--quiet", origin.as_uri(), "person")
    mirror = repositories.tmp_path / "mirror.git"
    _git(repositories.tmp_path, "clone", "--quiet", "--mirror", origin.as_uri(), "mirror.git")
    ahead = repositories.commit({"infra/nodes.tf": "nodes = [19]\n"})
    stale = _named(person, origin, fetched_from=mirror)
    assert stale.returncode != 0 and stale.stdout == "" and stale.asked == [QUESTION]
    assert _git(mirror, "rev-parse", "refs/heads/main") != ahead
    # A mirror that has the commit gives what GitHub's address would: a commit's id is of its history too.
    _git(mirror, "fetch", "--quiet", "origin")
    assert _git(mirror, "rev-parse", "refs/heads/main") == ahead
    assert _names(person, origin, fetched_from=mirror) == ahead
    # A clone that has GitHub's commit already, with a mirror that has it not: git may find the
    # commit in the clone and ask the mirror nothing, or ask and fail. Either way the commit
    # named is GitHub's or none, and never the older one that the mirror has main at.
    further = repositories.commit({MARKETS: "[2]\n"})
    _git(person, "fetch", "--quiet", "origin")
    assert _git(mirror, "rev-parse", "refs/heads/main") == ahead != further
    has = _named(person, origin, fetched_from=mirror)
    assert has.asked == [QUESTION] and has.stdout.strip() in (further, "")
    assert (has.returncode == 0) == (has.stdout.strip() == further)
    # An answer that names no commit, or no answer, names nothing.
    for answer in ("", "null"):
        none = _named(person, origin, github_says=answer)
        assert none.returncode != 0 and none.stdout == "" and none.asked == [QUESTION], answer
    unasked = _named(person, origin, question=["another", "question"])
    assert unasked.returncode != 0 and unasked.stdout == "" and unasked.asked == [QUESTION]
    # The commands as the refusal prints them, for GitHub's address of the repository and by its host's name.
    assert check.HOST == "github.com" and check.source(REPOSITORY) == f"https://github.com/{REPOSITORY}.git"
    assert check.mains_commit(REPOSITORY) == MAINS
    assert check.its_run(REPOSITORY) == (
        f"gh run list --repo github.com/{REPOSITORY} --workflow infra-apply.yml --event push --commit COMMIT")
    assert check.again(REPOSITORY) == f"gh run rerun ID --repo github.com/{REPOSITORY}"
    assert check.what_now(REPOSITORY) + "\n" == WHAT_NOW and check.WORKFLOW == WORKFLOW.name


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
    _assert_refused(_run(work), repositories.first, later, "infra")
    outside = repositories.checkout("outside")
    (repositories.author / MARKETS).chmod(0o755)
    last = repositories.commit({})
    assert _git(repositories.author, "diff", "--summary", later, last) == f"mode change 100644 => 100755 {MARKETS}"
    passed = _run(outside)
    assert passed.returncode == 0 and passed.asked == []


def test_main_put_back_as_the_run_has_it_is_what_the_run_applies(repositories: Repositories) -> None:
    """A change that is reverted leaves main with the paths that an earlier run
    has: that run's plan is the plan of main's commit, and this check lets it
    through. Whether it is applied is then the other guards' to say."""
    work = repositories.checkout()
    changed = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    _assert_refused(_run(work), repositories.first, changed, "infra")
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
    later = repositories.commit({"infra/nodes.tf": "nodes = [18]\n"})
    (work / "src" / "infra" / "nodes.tf").write_text("nodes = [18]\n", encoding="utf-8")
    _assert_refused(_run(work), repositories.first, later, "infra")


def test_a_main_that_cannot_be_read_refuses(repositories: Repositories, tmp_path: Path) -> None:
    work = repositories.checkout()
    assert _run(work).returncode == 0
    # Main lacks one of the paths: there is nothing to compare it with.
    repositories.commit({MARKETS: None})
    lacking = _run(work)
    assert lacking.returncode == 1 and lacking.stdout == ""
    assert "main could not be compared with this run: git rev-parse did not answer" in lacking.stderr
    # What main has is not known. The run ends the same way, with the same words for a person.
    assert lacking.stderr.startswith("Refusing automated Terraform apply: main could not be compared with this run: ")
    assert lacking.stderr.endswith(".\n" + WHAT_NOW) and lacking.stderr.count("\n") == WHAT_NOW.count("\n") + 1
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
        "HEAD^{commit} is not one object.\n" + WHAT_NOW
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
    gh = _stand_in(odd, "gh", FAKE_GH)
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


def _outside_the_root(root: Path) -> set[str]:
    """The files outside the root that its Terraform reads, as far as this can tell, and it
    refuses what it cannot tell. The root is one module, in one folder, and names a file by
    `path.module` or by nothing, so each string that has `..` as a part of a path is resolved
    from that folder: one that is no whole path (a part that a function puts together) resolves
    to a folder outside the root, which is no file that the workflow's paths name. A module
    below the root, another path of Terraform's own, or a path taken apart by a function is
    not read here, nor is a template that reads a file: there is none, and one that is added
    fails this until it is read too."""
    assert sorted(source.parent for source in root.rglob("*.tf")) == [root] * len(list(root.glob("*.tf")))
    # A template that the root renders reads no file itself.
    for template in sorted(root.rglob("*.tftpl")):
        assert not re.search(r"\bfile[a-z0-9]*\(|\btemplatefile\(", template.read_text(encoding="utf-8")), template.name
    read = set()
    for source in sorted(root.glob("*.tf")):
        code = "\n".join(line for line in source.read_text(encoding="utf-8").splitlines()
                         if not line.lstrip().startswith(("#", "//")))
        for word in ("path.root", "path.cwd", "dirname(", "abspath(", "pathexpand("):
            assert word not in code, (source.name, word)
        for found in re.findall(r'"([^"\n]*)"', code):
            if not re.search(r"(?:^|/)\.\.(?:/|$)", found):
                continue
            relative = found.removeprefix("${path.module}/")
            assert "${" not in relative, (source.name, found)
            there = os.path.normpath(os.path.join(root.name, relative))
            if not there.startswith(root.name + "/"):
                read.add(there)
    return read


def test_the_inventory_of_files_outside_the_root_refuses_what_it_cannot_read(tmp_path: Path) -> None:
    root = tmp_path / "infra"
    root.mkdir()
    (root / "main.tf").write_text(
        'locals {\n  a = file("${path.module}/../sites/x.json")\n  b = file("${path.module}/inside.json")\n'
        '  # c = file("../commented.json")\n}\n', encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json"}
    # A plain path, and one that a function puts together from its parts.
    (root / "more.tf").write_text('locals {\n  d = file("../README.md")\n}\n', encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json", "README.md"}
    (root / "more.tf").write_text('locals {\n  d = file(join("/", ["..", "README.md"]))\n}\n', encoding="utf-8")
    assert _outside_the_root(root) == {"sites/x.json", "."}
    # What it cannot read, it refuses: another path of Terraform's own, a path taken apart, a module below.
    for text in ('d = file("${path.root}/../README.md")', 'd = file("${dirname(path.module)}/README.md")',
                 'd = file("${path.cwd}/x")', 'd = file("${var.where}/../x")'):
        (root / "more.tf").write_text(f"locals {{\n  {text}\n}}\n", encoding="utf-8")
        with pytest.raises(AssertionError):
            _outside_the_root(root)
    (root / "more.tf").unlink()
    (root / "startup.sh.tftpl").write_text("echo ${file(\"../README.md\")}\n", encoding="utf-8")
    with pytest.raises(AssertionError):
        _outside_the_root(root)
    (root / "startup.sh.tftpl").unlink()
    assert _outside_the_root(root) == {"sites/x.json"}
    (root / "child").mkdir()
    (root / "child" / "main.tf").write_text('locals {\n  e = file("${path.root}/../README.md")\n}\n', encoding="utf-8")
    with pytest.raises(AssertionError):
        _outside_the_root(root)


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
    deletions = "terraform -chdir=src/infra show -json tfplan | python3 src/scripts/deploy/check_terraform_plan.py"
    autoscaler = (
        "terraform -chdir=src/infra show -json tfplan | (cd src && python3 -m scripts.deploy.check_gateway_autoscaler_plan)"
    )
    assert commands.index(CALL) == 0 and commands[1] == deletions and commands[-1] == autoscaler
    # Every other guard is given the plan. This one is given the checkout and the repository's name.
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
    # The plan that the first guards pass is the one that an earlier step made, and saved where
    # the guards and the apply read it. No other step makes or saves a plan.
    names = [s.get("name") for s in steps]
    assert names.index("Plan static infrastructure") < names.index("Apply reviewed plan")
    first = steps[names.index("Plan static infrastructure")]
    assert first["run"] == "terraform -chdir=src/infra plan -out=tfplan" and "if" not in first
    planning = [s.get("name") for s in steps if re.search(r"\bplan\b.*-out|-out\b.*\bplan\b", str(s.get("run", "")))]
    assert planning == ["Plan static infrastructure", "Apply reviewed plan"]
    assert str(step["run"]).count("-out=") == 1
    # The checkout that the script asks is the job's own, of the run's commit:
    # no step names another, and it keeps the credentials that a fetch needs.
    checkout = steps[0]
    assert checkout["uses"].startswith("actions/checkout@") and checkout["with"] == {"path": "src"}


def test_the_check_starts_nothing_and_asks_github_nothing() -> None:
    """All that the script runs is git, in the checkout that it is given. It
    has no word of gh, of a dispatch or of a run started again but in what it
    prints for a person, and the job has no more permission than before the
    check: to read the repository and to get its cloud credentials."""
    source = SCRIPT.read_text(encoding="utf-8")
    code = source[source.index('"""', 3) + 3:]
    assert code.count("subprocess.run(") == 1 and code.count('["git", "-C", checkout, *args]') == 1
    for word in ('"gh"', "workflow_dispatch", "operation=", "--ref", "import json", "GH_TOKEN", "GITHUB_", "environ"):
        assert word not in code, word
    assert re.findall(r"^(?:import|from) (\S+)", code, re.MULTILINE) == ["__future__", "re", "subprocess", "sys"]
    printed = [line for line in code.splitlines() if "gh " in line]
    assert [line.strip().split(" --repo")[0] for line in printed] == [
        'return f"gh api --hostname {HOST} repos/{repository}/git/ref/heads/main --jq .object.sha"',
        'return f"gh run list', 'return f"gh run rerun ID',
    ]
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


def test_the_readme_says_what_a_person_does_after_a_refusal() -> None:
    """The operating instructions say that the check starts nothing, which
    run applies what main has and how a person finds it, by the commands that
    the refusal prints, and what is as it was before the check."""
    text = (ROOT / "infra" / "README.md").read_text(encoding="utf-8")
    readme = " ".join(text.split())
    for sentence in (
        "A run applies the commit it was started for, so `scripts/deploy/check_apply_is_of_main.py` also refuses, "
        "after each plan is made, a run whose `infra/**` or `markets.json` is not then what main has: a run of an "
        "earlier commit that waited, or that somebody started again, does not apply its plan.",
        "It is the first check of a plan, before the one against deletions and those of a restricted release "
        "(`[...-only]` in the title of the pushed commit).",
        "A run that this check refuses starts no other run, and neither does one that could not read main: each "
        "ends as failed, and says what a person does.",
        "What main has at these paths is applied by main's own run, the run of this workflow that the push of "
        "main's newest commit that changed them started.",
        "(A change comes to main as one commit, by one push, whose run is of that commit.)",
        "That commit is named from the commit that GitHub itself says main is at, and from that commit's own "
        "history, fetched by its id: from no branch of a clone, which a fetch need not move, and from nothing "
        "that a fetch leaves behind, which another fetch can replace.",
        "Where git reads GitHub's address as another repository's, that commit is still the one read: the fetch "
        "brings it, finds it in the clone already, or fails.",
        "Every command of `gh` here names GitHub's host, so none goes to another that a shell has set; `gh` is "
        "signed in to github.com for them, and where it cannot ask GitHub, the command names no commit.",
        "The command is for a shell such as `sh`, `bash` or `zsh`, anywhere in a clone that has all of main's "
        "history; in a shallow one, where another commit would look the newest, it prints nothing:",
        "A run that ended in success has applied what main has.",
        "One that has not ended may still, and may not: a run that waits can lose the one waiting place of the "
        "workflow's concurrency group to a later run, and one that runs can end at a lock.",
        "Look again later, and begin then with the first command: a push since may have changed these paths, and "
        "main's own run is then that push's.",
        "One that ended otherwise is started again, by its id (`gh run rerun ID --repo github.com/Lore-Hex/quill-router`, or "
        "\"Re-run all jobs\" on its page), and only right after the first command has named its commit once more.",
        "Where that names another commit, the other's run is main's own, and this one is left as it ended.",
        "A run that is started again is of the commit that it was of and by the push that it was by, so a "
        "restricted release's own run is restricted again, by its title, however often it is started.",
        "No other run is started again for this.",
        "The run of an earlier push is of an earlier commit, whose title restricts other changes or none, also "
        "where its files at these paths are the same as main's now: main can come back to what an earlier commit "
        "had.",
        "And a run of a commit from before this check does not ask it.",
        "Main's newest commit that changed these paths has the check, since the change that added the check "
        "changed them.",
        "A list that is empty does not say that the push made no run: GitHub lists a run some time after its "
        "push.",
        "Look again later, from the first command on, and start nothing in its place meanwhile.",
        "A push made no run where its commit's message tells GitHub to make none (`[skip ci]`, or another of the "
        "forms that GitHub documents for it; `git log -1 --format=%B COMMIT` prints the message), or where the "
        "list is still empty an hour after the push.",
        "What main has is applied then as it was before this check: by the next push that changes these paths, "
        "or by a dispatch by hand (`gh workflow run infra-apply.yml --repo github.com/Lore-Hex/quill-router --ref main -f "
        "operation=terraform`), neither of which the title of an earlier push restricts.",
        "A restricted release is merged once what was merged before it at these paths is applied.",
        "While an earlier change is not applied, a run of it that comes to this check after the release is merged "
        "is refused, and that change, unless the release takes it back, can be in the release's plan, where the "
        "release's own check can refuse it: nothing is applied then until a later push that changes these paths, "
        "or a dispatch by hand, applies main, as when a restricted release's check refuses for any other reason.",
        "A run can also end with nothing applied before its plan is made, because another apply holds the state's "
        "lock or a provider fails.",
        "When what stopped it is over, see whether a run of main as it is now has applied or waits. If none has, "
        "start main's own run again, as above.",
    ):
        assert readme.count(sentence) == 1, sentence
    # Nothing of the instructions that an earlier follow-up needed is left: it started a run.
    for gone in ("reverted on main", "mended there", "is asked for", "starts it again", "looks for"):
        assert gone not in readme, gone
    # The two commands are the ones that the refusal prints, each on a line of its own.
    lines = [line.strip() for line in text.splitlines()]
    assert lines.count(check.newest_change(
        check.source("Lore-Hex/quill-router"), check.mains_commit("Lore-Hex/quill-router"))) == 1
    # Every command of gh's that it has names the repository with GitHub's host: neither is left to
    # what a shell has set.
    commands = re.findall(r"`(gh [^`]+)`", readme) + [line for line in lines if line.startswith("gh ")]
    commands += re.findall(r"\$\((gh [^)]+)\)", text)
    assert len(commands) == 4, commands
    for command in commands:
        assert (" --repo github.com/Lore-Hex/quill-router" in command
                or command == check.mains_commit("Lore-Hex/quill-router")), command
    assert lines.count(check.its_run("Lore-Hex/quill-router")) == 1
    assert check.again("Lore-Hex/quill-router") in readme
    # The change that adds the check changes the paths, as the README says of it: this file is below the root.
    assert (ROOT / "infra" / "README.md").is_file() and check.PATHS[0] == "infra"
    # The dispatch by hand that the README names is the workflow's own, with its default operation.
    triggers = _workflow().get("on", _workflow().get(True))
    assert isinstance(triggers, dict)
    operation = triggers["workflow_dispatch"]["inputs"]["operation"]
    assert operation["default"] == "terraform" and "terraform" in operation["options"]
