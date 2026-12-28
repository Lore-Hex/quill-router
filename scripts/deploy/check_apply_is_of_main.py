"""Refuse an automated Terraform apply that is not of main's newest change of its infrastructure.

The apply workflow applies the commit that its run was started for. A run of an
earlier commit, one that waited behind another or one that somebody started
again, has what a later change took out, and its plan would put that back: a
machine that was removed by hand, a group that was taken from a backend. So a
plan is applied only if, when this is asked after the plan is made, no commit
of main after the run's own has changed the files that the plan is made from.

Those files are PATHS, the paths that start the workflow. A commit that
changes none of them moves main without making a run refuse, so a run is not
refused for a change that no apply would follow. A commit changes a path
where the entry of git's tree for it is another: other bytes, another mode of
a file, or a path that is there no more.

A commit that changes them makes every run of an earlier commit refuse, also
where a later commit puts the files back as the earlier run has them: the
rule is of commits, and not of files. So only a run of main's newest change
of PATHS, or of a later commit that left them alone, is let through,
whichever run is started again.

Main's commits are those that it has along first parents, one push after
another. The run's commit is one of them, or the run is refused: a commit
that main took in by a merge, or had before it was moved back, is none.

A run that is refused for this does not apply its plan, and that is all that
this does about it: it starts no run, and asks nothing of GitHub but main's
commits, by a fetch. What main has is applied by the run that the push of
main's newest change of PATHS started, and that run may have ended without
applying it: it may have lost the one waiting place of the workflow's
concurrency group to a run that came after it, or have ended at a lock that
another apply held. The refusal names that commit, from main as this run
fetched it; whether to start its run again is for a person to see (what_now,
and infra/README.md).

The workflow asks this before its other guards, so that a plan of what main
no longer has is refused for that, with what a person does about it, whatever
else it would be refused for. A run that cannot read main ends here the same
way.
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
# One line of `git ls-tree`: the mode and the kind of what a tree has at a path, its object, and the path.
ENTRY = re.compile(r"[0-7]{6} (?:blob|tree|commit) (?:[0-9a-f]{40}|[0-9a-f]{64})\t(.+)")
# The workflow that this script is a guard of.
WORKFLOW = "infra-apply.yml"
REPOSITORY = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*/[A-Za-z0-9_.][A-Za-z0-9_.-]*")


class Unread(Exception):
    """What main has, or what the checkout has, could not be read."""


class NotMains(Exception):
    """The checkout's commit is none of main's own: the two commits are what it is raised with."""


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
    """The id of one commit, by a name that git has for it."""
    found = git(checkout, "rev-parse", "--verify", name)
    if not OBJECT.fullmatch(found):
        raise Unread(f"{name} is not one object")
    return found


def at_paths(checkout: str, commit: str) -> dict[str, str]:
    """What the commit has at each of PATHS: the entry that git's tree has for the path, which is
    the kind, the mode and the object of what is there. For the root that object is a tree, which
    holds every file below it with its mode. A path that the commit lacks has no entry, and that
    is what it has there: a commit that takes a path away has changed it."""
    found: dict[str, str] = {}
    for line in git(checkout, "ls-tree", commit, "--", *PATHS).splitlines():
        entry = ENTRY.fullmatch(line)
        if not entry or entry[1] not in PATHS or entry[1] in found:
            raise Unread(f"what {commit} has at these paths is not a list of them")
        found[entry[1]] = line
    return found


def mains_since(checkout: str, ours: str, mains: str) -> list[str]:
    """Main's commits after the checkout's, the newest first, along first parents. They end at
    the checkout's commit: the first parent of the oldest of them is that commit, or, where
    there is none of them, main is at it. Otherwise that commit is none of main's own."""
    listed = git(checkout, "rev-list", "--first-parent", f"{ours}..{mains}").split()
    if not all(OBJECT.fullmatch(commit) for commit in listed):
        raise Unread("main's commits are not a list of commits")
    before = mains
    if listed:
        # The commit and its parents, on one line. One that has no parent here is where main
        # began, or where what this checkout has of main ends.
        oldest = git(checkout, "rev-list", "--parents", "-n", "1", listed[-1]).split()
        if not oldest or oldest[0] != listed[-1] or not all(OBJECT.fullmatch(commit) for commit in oldest):
            raise Unread(f"the parents of {listed[-1]} are not a list of commits")
        before = oldest[1] if len(oldest) > 1 else ""
    if before != ours:
        raise NotMains(ours, mains)
    return listed


def newest_change(checkout: str, ours: str, since: list[str]) -> str:
    """The newest of main's commits after the checkout's that has at PATHS what the commit before
    it has not, or nothing: then every one of them has there what the checkout's commit has."""
    held: dict[str, dict[str, str]] = {}

    def has(commit: str) -> dict[str, str]:
        if commit not in held:
            held[commit] = at_paths(checkout, commit)
        return held[commit]

    # Each of them with the commit before it: the next in the list, and the checkout's for the oldest.
    for commit, before in zip(since, [*since[1:], ours], strict=False):
        if has(commit) != has(before):
            return commit
    return ""


def compare(checkout: str) -> tuple[str, str, list[str], str]:
    """The checkout's commit, main's commit now, the PATHS that differ between them, and main's
    newest commit after the checkout's that changed PATHS (nothing, if none did)."""
    ours = object_of(checkout, "HEAD^{commit}")
    # Main as the repository has it now, asked of the repository that the checkout was made
    # from, with the commits that lead to it from the checkout's: the checkout is shallow, and
    # a fetch into it brings what main has after its commit.
    git(checkout, "fetch", "--quiet", "--no-tags", "origin", REF)
    mains = object_of(checkout, "FETCH_HEAD^{commit}")
    newest = newest_change(checkout, ours, mains_since(checkout, ours, mains))
    here, there = at_paths(checkout, ours), at_paths(checkout, mains)
    changed = [path for path in PATHS if here.get(path) != there.get(path)]
    return ours, mains, changed, newest


def its_run(repository: str, commit: str) -> str:
    """The command that lists the run that the push of that commit started, and how it ended."""
    return f"gh run list --repo {HOST}/{repository} --workflow {WORKFLOW} --event push --commit {commit}"


def again(repository: str) -> str:
    """The command that starts a run again: the same run, of the same commit, by what started it."""
    return f"gh run rerun ID --repo {HOST}/{repository}"


# The paths by their names, for a message that a person reads with no other beside it.
NAMED = f"{PATHS[0]} and {PATHS[1]}"
OWN_RUN = (
    f"What main has at these paths, {NAMED}, is applied by main's own run: the run of this workflow that the "
    "push of main's newest commit that changed them started."
)
# What it is for a commit to have this check, as a person sees it of a commit.
CHECKED = "its .github/workflows/infra-apply.yml runs scripts/deploy/check_apply_is_of_main.py"


def what_now(repository: str, commit: str) -> str:
    """What a person does after a refusal that named main's newest change of PATHS. Nothing is
    done here: no run is looked for or started."""
    return (
        "This plan is not applied, and this run starts no other.\n"
        f"{OWN_RUN} That commit is {commit}, by main as this run fetched it. Its run, and how it ended:\n"
        f"  {its_run(repository, commit)}\n"
        "If that run ended in success, it has applied that commit, which has at these paths what main had when "
        "this run fetched main. If it has not ended, or none is listed, look again later. If it ended otherwise, "
        f"and that commit has this check ({CHECKED}), start it again, which restricts it as that commit's title "
        "did:\n"
        f"  {again(repository)}\n"
        "Where a run that is started again makes a plan, it asks this again, and can be refused in its turn: the "
        "newest refusal is the one to go by. A run of a commit that does not have this check applies without "
        "it, and is not started again from this text. Where no run is listed for that commit, start none in its "
        "place: infra/README.md says when a push made no run, and what applies main then."
    )


def what_unread(repository: str) -> str:
    """What a person does after a run that could not read main, which names no commit."""
    return (
        "This plan is not applied, and this run starts no other.\n"
        f"{OWN_RUN} Which commit that is was not read here. Once main can be read, this run is started again, by "
        'its id or by "Re-run all jobs" on its page, where a push started it and its commit itself changed one of '
        "these paths:\n"
        f"  {again(repository)}\n"
        "Where it makes a plan then, it asks this again. No other run that could not read main is started again "
        "from this text: no title "
        "restricts a dispatch by hand, the first time or again, and the title that restricts a run of a commit that "
        "left these paths alone is that commit's, and not that of the change that it would apply "
        "(infra/README.md). Start no other run again for this."
    )


def what_not_mains() -> str:
    """What a person does after a run of a commit that main does not have."""
    return (
        "This plan is not applied, and this run starts no other.\n"
        "While main does not have this run's commit, no run of it applies anything. What main has at these "
        f"paths, {NAMED}, is for a run of main's own: a later push's that changes them, or a dispatch by hand, "
        "as infra/README.md says."
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or not REPOSITORY.fullmatch(args[1]):
        print("usage: check_apply_is_of_main.py CHECKOUT OWNER/REPOSITORY", file=sys.stderr)
        return 1
    checkout, repository = args
    try:
        ours, mains, changed, newest = compare(checkout)
    except Unread as exc:
        print(f"Refusing automated Terraform apply: main could not be compared with this run: {exc}.", file=sys.stderr)
        print(what_unread(repository), file=sys.stderr)
        return 1
    except NotMains as exc:
        ours, mains = exc.args
        print(
            f"Refusing automated Terraform apply: this run is of {ours}, which is none of main's own commits: "
            f"main, at {mains}, does not have it behind it along first parents.",
            file=sys.stderr,
        )
        print(what_not_mains(), file=sys.stderr)
        return 1
    if newest:
        since = f"has since changed {', '.join(changed)}" if changed else (
            "has since changed these paths and put them back as this run has them")
        print(f"Refusing automated Terraform apply: this run is of {ours}, and main, at {mains}, {since}.", file=sys.stderr)
        print(what_now(repository, newest), file=sys.stderr)
        return 1
    print(f"No commit of main after this run's, {ours}, has changed {NAMED}: main is at {mains}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
