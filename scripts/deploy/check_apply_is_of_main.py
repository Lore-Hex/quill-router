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

A run that is refused for this does not apply its plan. The change of main
that it was refused for started a run of its own, and that run may never apply
what main has: it may have lost the one waiting place of the workflow's
concurrency group to a run that came after it, or have ended at a lock that
another apply held. So before it ends the refused run looks for main's own
run, which is the newest run of the workflow that a push to main started,
where that run's commit has at PATHS what main has, and starts it again if it
has ended otherwise than in success (after_refusal).

It starts no run of another kind. The run that it starts again is that push's
own: of the same commit, by the same event, and so restricted as that commit's
title restricts it (infra/tools/release_scope.py). Where main's own run has not
ended, or has ended in success, nothing is started: it comes to this check
itself, or has applied what main has. Where the newest such run is not of what
main has, or none is listed, nothing is started either, and the message says
so: GitHub lists a run some time after the push, and a push can make none.

The workflow asks this before its other guards. A plan of what main no longer
has can be one that they refuse as well, a deletion or more than a restricted
release's own change, and none of them looks for main's own run. A run that
ends before its plan is made never comes to this check, and one that cannot
read main ends at it: neither starts anything (infra/README.md).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import NamedTuple

# The paths of `on.push.paths` in .github/workflows/infra-apply.yml: the root
# that Terraform plans, and the one file outside it that the root reads.
PATHS = ("infra", "sites/token-exchange/markets.json")
REF = "refs/heads/main"
OBJECT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The workflow that this script is a guard of.
WORKFLOW = "infra-apply.yml"
REPOSITORY = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*/[A-Za-z0-9_.][A-Za-z0-9_.-]*")
# What is read of a run: its id, its commit, and how far it has come.
FIELDS = "databaseId,headSha,status,conclusion"


class Unread(Exception):
    """What main has, or what the checkout has, could not be read."""


class Run(NamedTuple):
    """A run of the workflow, as GitHub lists it."""

    id: int
    sha: str
    status: str
    conclusion: str


def git(checkout: str, *args: str) -> str:
    try:
        done = subprocess.run(  # noqa: S603 - fixed arguments, in the workflow's own checkout
            ["git", "-C", checkout, *args],  # noqa: S607
            check=True, capture_output=True, text=True, timeout=300,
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


def differing(checkout: str, one: str, other: str) -> list[str]:
    """The PATHS that are not the same objects in the two commits."""
    return [
        path for path in PATHS
        if object_of(checkout, f"{one}:{path}") != object_of(checkout, f"{other}:{path}")
    ]


def compare(checkout: str) -> tuple[str, str, list[str]]:
    """The checkout's commit, main's commit now, and the PATHS that differ between them."""
    ours = object_of(checkout, "HEAD^{commit}")
    # Main as the repository has it now, asked of the repository that the
    # checkout was made from. Only the one commit: the checkout is shallow.
    git(checkout, "fetch", "--quiet", "--no-tags", "--depth=1", "origin", REF)
    mains = object_of(checkout, "FETCH_HEAD^{commit}")
    return ours, mains, differing(checkout, ours, mains)


def gh(command: list[str]) -> tuple[str, str]:
    """What gh printed, and why it could not be asked ("" where it could)."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed arguments, a repository name of a checked form, a run's number
            command,  # noqa: S607
            check=True, capture_output=True, text=True, timeout=120,
        )
    except subprocess.CalledProcessError as exc:
        return "", f"gh exited {exc.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return "", f"gh did not answer ({type(exc).__name__})"
    return done.stdout, ""


def listing(repository: str) -> list[str]:
    """The command that lists the newest run of the workflow that a push to main started."""
    return [
        "gh", "run", "list", "--repo", repository, "--workflow", WORKFLOW, "--branch", "main",
        "--event", "push", "--limit", "1", "--json", FIELDS,
    ]


def starting(repository: str, run: int) -> list[str]:
    """The command that starts a run again: the same run, of the same commit, by the same event."""
    return ["gh", "run", "rerun", str(run), "--repo", repository]


def newest_push_run(repository: str) -> tuple[Run | None, str]:
    """The newest run that a push to main started, or None where none is listed, and why it could not be read."""
    printed, why = gh(listing(repository))
    if why:
        return None, why
    try:
        rows = json.loads(printed)
    except ValueError:
        return None, "gh's list of runs is not JSON"
    if rows == []:
        return None, ""
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None, "gh's list of runs is not one run"
    row = rows[0]
    run, sha, status, conclusion = (row.get(name) for name in FIELDS.split(","))
    # A run that has not ended has no conclusion: gh prints an empty one.
    conclusion = "" if conclusion is None else conclusion
    if (
        type(run) is not int or run <= 0
        or not isinstance(sha, str) or not OBJECT.fullmatch(sha)
        or not isinstance(status, str) or not status
        or not isinstance(conclusion, str)
    ):
        return None, "gh's list of runs is not one run"
    return Run(run, sha, status, conclusion), ""


def see(repository: str) -> str:
    """What a person does where this check could not tell that main's own run applies what main has."""
    return (
        "See whether a run of this workflow that a push to main started is of what main has at these paths, "
        "and has applied it or has not ended. If one is and has ended without applying it, start that run "
        f"again: gh run rerun ID --repo {repository}\n"
        "A run that is started again is of the commit that it was of, restricted as that commit's title "
        "restricts it. If no push made a run of what main has, infra/README.md says what applies it."
    )


def after_refusal(checkout: str, repository: str, mains: str) -> str:
    """Look for main's own run, start it again if it ended otherwise than in success, and say what was done."""
    run, why = newest_push_run(repository)
    if why:
        return f"This plan is not applied, and main's own run could not be looked for: {why}.\n{see(repository)}"
    if run is None:
        return (
            "This plan is not applied. No run of this workflow that a push to main started is listed, "
            f"so nothing was started.\n{see(repository)}"
        )
    try:
        if run.sha != mains:
            # Its commit alone, as main's was fetched: the checkout is shallow.
            git(checkout, "fetch", "--quiet", "--no-tags", "--depth=1", "origin", run.sha)
        of_main = not differing(checkout, run.sha, mains)
    except Unread as exc:
        return (
            f"This plan is not applied, and run {run.id}, the newest that a push to main started, could not be "
            f"compared with main: {exc}. Nothing was started.\n{see(repository)}"
        )
    if not of_main:
        return (
            f"This plan is not applied. Run {run.id}, the newest that a push to main started, is of {run.sha}, "
            f"which has not at these paths what main has, so nothing was started.\n{see(repository)}"
        )
    again = " ".join(starting(repository, run.id))
    if run.status != "completed":
        return (
            f"This plan is not applied. Main's own run, {run.id} of {run.sha}, has not ended ({run.status}): "
            "nothing was started.\n"
            f"If that run is cancelled before it starts, start it again: {again}"
        )
    if run.conclusion == "success":
        return (
            f"This plan is not applied. Main's own run, {run.id} of {run.sha}, ended in success: "
            "nothing was started."
        )
    _, why = gh(starting(repository, run.id))
    if why:
        # Nothing more is known than that: gh may have failed after the run
        # was started again, and somebody else may have started it.
        return (
            f"This plan is not applied, and it is not known that main's own run, {run.id} of {run.sha}, "
            f"was started again: {why}.\n"
            f"See whether that run has applied what main has or has not ended. If neither, start it again: {again}"
        )
    return (
        f"This plan is not applied. Main's own run, {run.id} of {run.sha}, had ended ({run.conclusion or 'no conclusion'}) "
        "and was started again, to apply what main has.\n"
        f"If that run is cancelled before it starts, start it again: {again}"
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
        print(
            f"Refusing automated Terraform apply: main could not be compared with this run: {exc}.\n"
            "This plan is not applied, and no run was looked for or started.",
            file=sys.stderr,
        )
        return 1
    if changed:
        print(
            f"Refusing automated Terraform apply: this run is of {ours}, and main, at {mains}, "
            f"has since changed {', '.join(changed)}.",
            file=sys.stderr,
        )
        print(after_refusal(checkout, repository, mains), file=sys.stderr)
        return 1
    print(f"This run, of {ours}, has at these paths what main has at {mains}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
