"""Refuse an autoscaler change while a GCP gateway rollout runs.

Reads `terraform show -json` of the saved plan on stdin, like
check_terraform_plan.py, and runs from the repository root:

    terraform show -json tfplan | python3 -m scripts.deploy.check_gateway_autoscaler_plan

A plan that creates, updates or deletes no google_compute_region_autoscaler
passes at once, and nothing else is read. A plan that does passes only if, at
this moment:

  * the deploy journal's gcp gateway lane holds no lease, active or blocked.
    This is the read a gateway gate makes (cloud_rollout.py `lanes`). A lease
    that names no component counts as held;
  * no run of the gateway workflows that change the gateway groups is
    unfinished in Lore-Hex/quill-cloud-proxy. The rollout holds its lease
    only from its admission onward, after its build, and the stockout
    workflow holds none.

Each read of the journal and of the runs is tried three times, with a short
wait between, so one transient error does not refuse the apply. Anything it
still cannot read refuses: the plan, the journal, the repository, a
workflow's runs. The whole apply waits then, not only the autoscaler.

Why (docs/design/gateway-load-balancer.md, step 5): the gateway tooling owns
an autoscaler's mode. A rollout reads whether a group is autoscaled when it
starts, and suspends the autoscaler before it drains a region. An autoscaler
created after that is never suspended for that roll, and it can add a VM the
region's gates never see. And Terraform's update of an autoscaler sends the
mode it last read, so an update during a roll can put back a mode the tooling
changed.

It is a timing margin, not a lock. Nothing stops a rollout that starts after
the runs are listed. A re-run of a deploy (`gh run rerun --failed`, the way
most deploy attempts run) skips the build: it takes the lease about 30 s
after it starts, and its first suspend comes about 140 s after it starts.
The journal is read last, so such a rollout either holds the lease by then,
which refuses, or started less than about 30 s before the read. The
autoscalers depend on no other resource, so the apply that follows this
check changes them in its first batch, about 10 to 30 s in (Terraform walks
ten resources at a time, so a plan with many other independent changes can
delay them). That is at most about a minute after such a rollout started,
against about 140 s before its first suspend, which then holds them as it
would anyway. A stockout run that starts after the listing holds no lease;
its tool checks for an autoscaler before it resizes or deletes, so one
created after the workflow's detach step makes it refuse at its next check.
The robust option is for infra-apply to hold the gcp gateway lease itself
around an apply that changes an autoscaler; this guard does not.

What it cannot see at all: a region recovered or rolled by hand from an
operator's machine, and an apply run outside CI.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any, TextIO, TypeVar

from scripts.deploy.cloud_rollout import GITHUB_REPOSITORY_IDS, URI, Coordinator, GCSStore

AUTOSCALER = "google_compute_region_autoscaler"
GATEWAY_REPOSITORY = "Lore-Hex/quill-cloud-proxy"
# The workflows there that change the gateway groups. Both run in that
# repository's deploy-enclave-gcp concurrency group. A renamed workflow reads
# as a 404 here, which refuses until this list follows it.
GATEWAY_WORKFLOWS = ("deploy-enclave-gcp.yml", "relieve-mig-stockout.yml")
# Every status GitHub gives a run that has not completed.
UNFINISHED = ("queued", "in_progress", "waiting", "requested", "pending")
UNCHANGED = frozenset({"no-op", "read"})
# Each read is tried this many times, with these waits between the tries.
ATTEMPTS = 3
BACKOFF_SECONDS = (1, 3)

Sleep = Callable[[float], None]
T = TypeVar("T")


class Unreadable(Exception):
    """Something the decision needs could not be read. Refuse."""


def retried(read: Callable[[], T], sleep: Sleep) -> T:
    """read(), tried ATTEMPTS times; the last failure is raised."""
    for attempt in range(ATTEMPTS):
        try:
            return read()
        except Exception:  # any failure to read may be transient; the last one is raised
            if attempt == ATTEMPTS - 1:
                raise
            sleep(BACKOFF_SECONDS[attempt])
    raise AssertionError("unreachable")


def autoscaler_changes(plan: Any) -> list[str]:
    """The addresses of the region autoscalers the plan would change."""
    if not isinstance(plan, dict) or not str(plan.get("format_version", "")).startswith("1."):
        raise Unreadable("unsupported or missing Terraform plan format")
    if plan.get("errored"):
        raise Unreadable("the plan contains errors")
    changes = plan.get("resource_changes", [])
    if not isinstance(changes, list):
        raise Unreadable("invalid resource_changes")
    found = []
    for change in changes:
        kind = change.get("type") if isinstance(change, dict) else None
        address = change.get("address") if isinstance(change, dict) else None
        body = change.get("change") if isinstance(change, dict) else None
        actions = body.get("actions") if isinstance(body, dict) else None
        if not isinstance(kind, str) or not isinstance(address, str) or not isinstance(actions, list) or not actions:
            raise Unreadable("a resource change without a type, an address or actions")
        if kind == AUTOSCALER and not set(actions) <= UNCHANGED:
            found.append(address)
    return found


def read_gcp_lanes() -> Any:
    return Coordinator(GCSStore()).lanes("gcp")


def gateway_lease(read_lanes: Callable[[], Any], sleep: Sleep) -> str | None:
    """Why the deploy journal shows a gcp gateway rollout, or None."""

    def once() -> dict[str, Any]:
        try:
            lanes = read_lanes()
        except Exception as exc:  # every failure to read is a refusal, whatever raised it
            raise Unreadable(f"the deploy journal {URI} is unreadable ({type(exc).__name__}: {exc})") from exc
        lane = lanes.get("lanes") if isinstance(lanes, dict) else None
        gateway = lane.get("gateway") if isinstance(lane, dict) else None
        if not isinstance(gateway, dict) or type(gateway.get("held")) is not bool:
            raise Unreadable(f"the deploy journal {URI} has no readable gcp gateway lane")
        return gateway

    gateway = retried(once, sleep)
    if gateway["held"]:
        return f"the gcp gateway lease is held (state {gateway.get('state')!r}) in {URI}"
    return None


def gh_api(path: str) -> tuple[int, Any]:
    """One read of the GitHub API through gh: (exit code, decoded body)."""
    gh = shutil.which("gh")
    if not gh:
        raise Unreadable("gh is not installed")
    try:
        result = subprocess.run(  # noqa: S603 - fixed CLI, read-only path built from constants
            [gh, "api", "--hostname", "github.com", path],
            capture_output=True, text=True, timeout=30, check=False,
        )
        return result.returncode, json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise Unreadable(f"{path}: {type(exc).__name__}: {exc}") from exc


def read_json(api: Callable[[str], tuple[int, Any]], path: str, valid: Callable[[dict[str, Any]], bool],
              sleep: Sleep) -> dict[str, Any]:
    """One GitHub API answer that passes `valid`, tried ATTEMPTS times."""

    def once() -> dict[str, Any]:
        code, body = api(path)
        if code != 0 or not isinstance(body, dict) or not valid(body):
            raise Unreadable(f"{path}: unreadable (exit {code})")
        return body

    return retried(once, sleep)


def gateway_runs(api: Callable[[str], tuple[int, Any]], sleep: Sleep) -> list[str]:
    """The unfinished runs of the gateway workflows, one line each."""
    path = f"repos/{GATEWAY_REPOSITORY}"
    repository_id = read_json(api, path, lambda answer: type(answer.get("id")) is int, sleep)["id"]
    # A definite answer, not a failed read: no retry.
    if repository_id != GITHUB_REPOSITORY_IDS[GATEWAY_REPOSITORY]:
        raise Unreadable(f"{path} resolves to another repository (id {repository_id})")
    running = []
    for workflow in GATEWAY_WORKFLOWS:
        for status in UNFINISHED:
            path = f"repos/{GATEWAY_REPOSITORY}/actions/workflows/{workflow}/runs?status={status}&per_page=5"
            body = read_json(
                api, path,
                lambda answer: type(answer.get("total_count")) is int and isinstance(answer.get("workflow_runs"), list),
                sleep,
            )
            total, runs = body["total_count"], body["workflow_runs"]
            if total:
                urls = [run.get("html_url") for run in runs if isinstance(run, dict)]
                shown = ", ".join(url for url in urls if isinstance(url, str)) or "no URL listed"
                running.append(f"{workflow}: {total} run(s) {status} ({shown})")
    return running


def main(
    stdin: TextIO = sys.stdin,
    read_lanes: Callable[[], Any] = read_gcp_lanes,
    api: Callable[[str], tuple[int, Any]] = gh_api,
    sleep: Sleep = time.sleep,
) -> int:
    try:
        changed = autoscaler_changes(json.load(stdin))
        if not changed:
            print("Terraform plan changes no region autoscaler; no rollout check needed.")
            return 0
        reasons = gateway_runs(api, sleep)
        # The journal last, nearest the apply (see the timing note above).
        lease = gateway_lease(read_lanes, sleep)
        if lease:
            reasons.append(lease)
    except Exception as exc:  # fail closed: an error is never a pass
        print(
            "Refusing automated Terraform apply: it changes an autoscaler, and whether a GCP gateway "
            f"rollout is running cannot be read: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    if reasons:
        print("Refusing automated Terraform apply: it changes these autoscalers:", file=sys.stderr)
        for address in changed:
            print(f"  {address}", file=sys.stderr)
        print("while a GCP gateway rollout is running:", file=sys.stderr)
        for reason in reasons:
            print(f"  {reason}", file=sys.stderr)
        print(
            "Run the apply again (workflow_dispatch, operation terraform) once it has finished.",
            file=sys.stderr,
        )
        return 1
    print(f"Terraform plan changes {len(changed)} autoscaler(s); no GCP gateway rollout is running.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
