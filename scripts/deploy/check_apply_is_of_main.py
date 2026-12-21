"""Refuse an automated Terraform apply of infrastructure that main no longer has.

The apply workflow applies the commit that its run was started for. A run of an
earlier commit, one that waited behind another or one that somebody started
again, has what a later change took out, and its plan would put that back: a
machine that was removed by hand, a group that was taken from a backend. So a
plan is applied only if, when this is asked after the plan is made, the files
that the plan is made from are on main as they are in the run's checkout.

Those files are PATHS, the paths that start the workflow. A commit that
changes none of them moves main without making a run refuse, so a run is not
refused for a change that no apply would follow. Two commits whose PATHS are
the same objects are planned from the same files: a run of either plans what
main has.

A run that is refused for this does not apply its plan, and that is all that
this does about it: it starts no run, and asks nothing of GitHub but main's
commit. What main has is applied by the run that the push of main's newest
change of PATHS started, and that run may have ended without applying it: it
may have lost the one waiting place of the workflow's concurrency group to a
run that came after it, or have ended at a lock that another apply held.
Which run that is, and whether to start it again, is for a person to see, and
the refusal says how (what_now, and infra/README.md): a run that is started
again is of the commit that it was of, by the push that it was by, and so
restricted as that commit's title restricts it (infra/tools/release_scope.py),
which no run that this could start by itself would be for certain.

The workflow asks this before its other guards, so that a plan of what main
no longer has is refused for that, with what a person does about it, whatever
else it would be refused for. A run that cannot read main ends here the same
way, with the same words.
"""

from __future__ import annotations

import re
import subprocess
import sys

# The paths of `on.push.paths` in .github/workflows/infra-apply.yml: the root
# that Terraform plans, and the one file outside it that the root reads.
PATHS = ("infra", "sites/token-exchange/markets.json")
REF = "refs/heads/main"
# GitHub's own host. What a person is told to ask of GitHub names it: a shell can have another set.
HOST = "github.com"
OBJECT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The workflow that this script is a guard of.
WORKFLOW = "infra-apply.yml"
REPOSITORY = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*/[A-Za-z0-9_.][A-Za-z0-9_.-]*")


class Unread(Exception):
    """What main has, or what the checkout has, could not be read."""


def git(checkout: str, *args: str) -> str:
    try:
        done = subprocess.run(  # noqa: S603 - fixed arguments, in the workflow's own checkout
            ["git", "-C", checkout, *args],  # noqa: S607
            # Whatever bytes git prints are read: one that is no text is no object's id.
            check=True, capture_output=True, encoding="utf-8", errors="replace", timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unread(f"git {args[0]} did not answer ({type(exc).__name__})") from exc
    return done.stdout.strip()


def object_of(checkout: str, name: str) -> str:
    """The id of one object, as git names it: a commit, or a path of a commit."""
    found = git(checkout, "rev-parse", "--verify", name)
    if not OBJECT.fullmatch(found):
        raise Unread(f"{name} is not one object")
    return found


def compare(checkout: str) -> tuple[str, str, list[str]]:
    """The checkout's commit, main's commit now, and the PATHS that differ between them."""
    ours = object_of(checkout, "HEAD^{commit}")
    # Main as the repository has it now, asked of the repository that the
    # checkout was made from. Only the one commit: the checkout is shallow.
    git(checkout, "fetch", "--quiet", "--no-tags", "--depth=1", "origin", REF)
    mains = object_of(checkout, "FETCH_HEAD^{commit}")
    changed = [
        path for path in PATHS
        if object_of(checkout, f"{ours}:{path}") != object_of(checkout, f"{mains}:{path}")
    ]
    return ours, mains, changed


def source(repository: str) -> str:
    """Where GitHub has the repository, for a fetch: by its address, and by no remote of a clone's."""
    return f"https://{HOST}/{repository}.git"


def mains_commit(repository: str) -> str:
    """The command that prints the commit that GitHub has main at: asked of GitHub itself, by its
    host's name, and of no clone."""
    return f"gh api --hostname {HOST} repos/{repository}/git/ref/heads/main --jq .object.sha"


def newest_change(of: str, mains: str) -> str:
    """The command that names main's newest commit that changed PATHS. Main's commit is what
    `mains` prints, GitHub's own answer, and its history is read by that commit's id: no branch
    of the clone is asked, which a fetch need not move, and nothing that a fetch leaves behind,
    which another fetch can replace. A fetch that git sends to another repository than `of`
    brings that same commit, finds it in the clone already, or fails. Where GitHub cannot be
    asked, no commit is named. The paths are named from the clone's top, wherever in the clone
    the command is run; and in a clone that lacks a part of the history, where another commit
    would look the newest, it prints nothing."""
    paths = " ".join(f":/{path}" for path in PATHS)
    return (
        'test "$(git rev-parse --is-shallow-repository)" = false && '
        f'main=$({mains}) && git fetch --no-tags {of} "$main" && git log -1 --format=%H "$main" -- {paths}'
    )


def its_run(repository: str) -> str:
    """The command that lists the run that the push of that commit started, and how it ended."""
    return f"gh run list --repo {HOST}/{repository} --workflow {WORKFLOW} --event push --commit COMMIT"


def again(repository: str) -> str:
    """The command that starts that run again: the same run, of the same commit, by the same push."""
    return f"gh run rerun ID --repo {HOST}/{repository}"


def what_now(repository: str) -> str:
    """What a person does after a refusal. Nothing is done here: no run is looked for or started."""
    return (
        "This plan is not applied, and this run starts no other.\n"
        "What main has at these paths is applied by main's own run: the run of this workflow that the push of "
        "main's newest commit that changed them started. That commit, by a command that prints nothing in a "
        "clone that lacks a part of main's history:\n"
        f"  {newest_change(source(repository), mains_commit(repository))}\n"
        "Its run, and how it ended:\n"
        f"  {its_run(repository)}\n"
        "If that run ended in success, nothing is left to do. If it has not ended, or none is listed, look "
        "again later, from the first command on. If it ended otherwise, name the commit once more, by the first "
        "command, and only if it is the same commit still, start that run again, which restricts it as that "
        "commit's title did:\n"
        f"  {again(repository)}\n"
        "Start no other run again for this, and none in the place of a run that is not listed: infra/README.md "
        "says when a push made no run, and what applies main then."
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or not REPOSITORY.fullmatch(args[1]):
        print("usage: check_apply_is_of_main.py CHECKOUT OWNER/REPOSITORY", file=sys.stderr)
        return 1
    checkout, repository = args
    try:
        ours, mains, changed = compare(checkout)
    except Unread as exc:
        print(f"Refusing automated Terraform apply: main could not be compared with this run: {exc}.", file=sys.stderr)
        print(what_now(repository), file=sys.stderr)
        return 1
    if changed:
        print(
            f"Refusing automated Terraform apply: this run is of {ours}, and main, at {mains}, "
            f"has since changed {', '.join(changed)}.",
            file=sys.stderr,
        )
        print(what_now(repository), file=sys.stderr)
        return 1
    print(f"This run, of {ours}, has at these paths what main has at {mains}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
