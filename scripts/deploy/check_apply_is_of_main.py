"""Refuse an automated Terraform apply of infrastructure that main no longer has.

The apply workflow applies the commit that its run was started for. A run of an
earlier commit, one that waited behind another or one that somebody started
again, has what a later change took out, and its plan would put that back: a
machine that was removed by hand, a group that was taken from a backend. So a
plan is applied only if, after it is made, the files that the plan is made
from are on main as they are in the run's checkout.

Those files are PATHS, the paths that start the workflow. A commit that
changes none of them moves main without making a run refuse, so a run is not
refused for a change that no apply would follow. Two commits whose PATHS are
the same objects are planned from the same files: a run of either plans what
main has.

A run that is refused for this does not apply its plan, and before it ends it
asks for a run of the workflow on main (ask_for_main). The change of main that
it was refused for started a run of its own, but that run may never apply what
main has: it may be a restricted release, whose own check can refuse a plan
with the earlier change in it, or it may have lost the one waiting place of the
workflow's concurrency group to a run that came after it. The run that is
asked for is of main as it is then, and is restricted by no title: a dispatch
never is (infra/tools/release_scope.py).

The check does not know why a run is of an earlier commit, and asks the same
of one that somebody started again long after its own change was applied. The
run that is asked for plans whatever main has then, with nothing to restrict
it: a restricted release that its own check refused and that was left on main
is in its plan as well (infra/README.md says what is done with such a release
first). So does a run that a person
starts because a message of this check says to, and main may have changed
since the message was written: both messages say what is done first (FIRST).

The workflow asks this before its other guards. A plan of what main no longer
has can be one that they refuse as well, a deletion or more than a restricted
release's own change, and none of them asks for a run of main. A run that
ends before its plan is made never comes to this check, and one that cannot
read main ends at it: neither asks for anything. If such a run was a
restricted release's own, that release's check was never made, and
infra/README.md says what is done with the release before anything applies
it.
"""

from __future__ import annotations

import re
import subprocess
import sys

# The paths of `on.push.paths` in .github/workflows/infra-apply.yml: the root
# that Terraform plans, and the one file outside it that the root reads.
PATHS = ("infra", "sites/token-exchange/markets.json")
REF = "refs/heads/main"
OBJECT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The workflow that this script is a guard of, and its operation that plans
# and applies.
WORKFLOW = "infra-apply.yml"
OPERATION = "operation=terraform"
REPOSITORY = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*/[A-Za-z0-9_.][A-Za-z0-9_.-]*")
# What both messages that say to start a run say after it. The message is
# read later than it is written, and main may have a release then that it had
# not.
FIRST = (
    "A run that is started so is restricted by no title: its plan is of everything that main has when it "
    "starts. If main has a restricted release that no run has applied, start none. While that release's own "
    "run has not ended, wait for it, and merge no change of these paths. Once it has ended and did not apply "
    "the release, for whatever reason, revert on main every such release, in one change, or mend it there, "
    "before starting a run, and do not start such a release's own run again (infra/README.md)."
)


class Unread(Exception):
    """What main has, or what the checkout has, could not be read."""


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


def compare(checkout: str) -> tuple[str, str, list[str]]:
    """The checkout's commit, main's commit now, and the PATHS that differ between them."""
    ours = object_of(checkout, "HEAD^{commit}")
    # Main as the repository has it now, asked of the repository that the
    # checkout was made from. Only the one commit: the checkout is shallow.
    git(checkout, "fetch", "--quiet", "--no-tags", "--depth=1", "origin", REF)
    mains = object_of(checkout, "FETCH_HEAD^{commit}")
    differing = [
        path for path in PATHS
        if object_of(checkout, f"{ours}:{path}") != object_of(checkout, f"{mains}:{path}")
    ]
    return ours, mains, differing


def dispatch(repository: str) -> list[str]:
    """The command that asks for a run of the workflow on main."""
    return ["gh", "workflow", "run", WORKFLOW, "--repo", repository, "--ref", "main", "-f", OPERATION]


def ask_for_main(repository: str) -> str:
    """Ask for a run of the workflow on main. Returns why it could not be asked for, or ""."""
    try:
        subprocess.run(  # noqa: S603 - fixed arguments, and a repository name of a checked form
            dispatch(repository),  # noqa: S607
            check=True, capture_output=True, text=True, timeout=120,
        )
    except subprocess.CalledProcessError as exc:
        return f"gh exited {exc.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"gh did not answer ({type(exc).__name__})"
    return ""


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or not REPOSITORY.fullmatch(args[1]):
        print("usage: check_apply_is_of_main.py CHECKOUT OWNER/REPOSITORY", file=sys.stderr)
        return 1
    checkout, repository = args
    try:
        ours, mains, differing = compare(checkout)
    except Unread as exc:
        print(
            f"Refusing automated Terraform apply: main could not be compared with this run: {exc}.\n"
            "This plan is not applied, and no other run was asked for.",
            file=sys.stderr,
        )
        return 1
    if differing:
        print(
            f"Refusing automated Terraform apply: this run is of {ours}, and main, at {mains}, "
            f"has since changed {', '.join(differing)}.",
            file=sys.stderr,
        )
        why = ask_for_main(repository)
        again = " ".join(dispatch(repository))
        if why:
            # Nothing more is known than that: gh may have failed after the
            # run was taken, and main may be applied already by another run.
            print(
                f"This plan is not applied, and it is not known that a run of this workflow on main was asked for: {why}.\n"
                f"See whether a run of main as it is now has applied or waits. If none has, start one: {again}\n"
                f"{FIRST}",
                file=sys.stderr,
            )
        else:
            print(
                "This plan is not applied. A run of this workflow on main was asked for, to apply what main has.\n"
                f"If that run is cancelled before it starts, start another: {again}\n"
                f"{FIRST}",
                file=sys.stderr,
            )
        return 1
    print(f"This run, of {ours}, has at these paths what main has at {mains}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
