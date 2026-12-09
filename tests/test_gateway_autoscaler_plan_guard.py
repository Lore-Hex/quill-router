"""The infra apply refuses an autoscaler change while a GCP gateway rollout runs.

scripts/deploy/check_gateway_autoscaler_plan.py reads the saved plan. When the
plan changes a region autoscaler it reads the deploy journal's gcp gateway
lane and the gateway workflows' unfinished runs, and refuses when either shows
a rollout, or when either cannot be read. A plan that changes no autoscaler
passes and reads nothing. The end-to-end tests run the module as the workflow
does, against a fake gcloud (the journal) and a fake gh (the runs) on PATH, so
the journal is parsed by the coordinator's own code.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.deploy import check_gateway_autoscaler_plan as guard
from scripts.deploy.cloud_rollout import GITHUB_REPOSITORY_IDS, Refused

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "Lore-Hex/quill-cloud-proxy"
AUTOSCALER = 'google_compute_region_autoscaler.gateway["us"]'


def plan(*changes: tuple[str, str, list[str]]) -> dict[str, Any]:
    return {
        "format_version": "1.2",
        "resource_changes": [
            {"address": address, "type": kind, "change": {"actions": actions}} for address, kind, actions in changes
        ],
    }


AUTOSCALER_CREATED = plan((AUTOSCALER, "google_compute_region_autoscaler", ["create"]))
UNRELATED = plan(
    ("google_monitoring_alert_policy.x", "google_monitoring_alert_policy", ["update"]),
    (AUTOSCALER, "google_compute_region_autoscaler", ["no-op"]),
)


def lanes(held: bool, state: str | None = None) -> dict[str, Any]:
    gateway = {"held": held, "state": state, "epoch": 3}
    other = {"held": False, "state": None, "epoch": 0}
    return {"schema_version": 3, "cloud": "gcp", "journal_id": "0" * 32,
            "lanes": {"control-plane": other, "gateway": gateway, "public-surface": other}}


class Runs:
    """A GitHub API with these unfinished runs: {(workflow file, status): count}."""

    def __init__(self, unfinished: dict[tuple[str, str], int] | None = None, repository_id: int | None = None,
                 failing: str | None = None, failures: int | None = None) -> None:
        self.unfinished = unfinished or {}
        self.repository_id = GITHUB_REPOSITORY_IDS[REPOSITORY] if repository_id is None else repository_id
        # Paths containing `failing` fail: always, or only their first `failures` calls.
        self.failing = failing
        self.failures = failures
        self.calls: list[str] = []

    def __call__(self, path: str) -> tuple[int, Any]:
        self.calls.append(path)
        if self.failing and self.failing in path and (self.failures is None or self.failures > 0):
            if self.failures is not None:
                self.failures -= 1
            return 1, {"message": "Server Error", "status": "502"}
        if path == f"repos/{REPOSITORY}":
            return 0, {"id": self.repository_id}
        match = re.fullmatch(rf"repos/{REPOSITORY}/actions/workflows/([^/]+)/runs\?status=([a-z_]+)&per_page=5", path)
        assert match is not None, path
        count = self.unfinished.get((match[1], match[2]), 0)
        runs = [{"html_url": f"https://github.com/{REPOSITORY}/actions/runs/{n}"} for n in range(count)]
        return 0, {"total_count": count, "workflow_runs": runs}


def run_guard(payload: Any, read_lanes: Any, api: Any, sleeps: list[float] | None = None) -> tuple[int, str]:
    """The guard's exit code and output. Its waits are recorded in `sleeps`, not slept."""
    stdin = io.StringIO(payload if isinstance(payload, str) else json.dumps(payload))
    out = io.StringIO()
    waits = sleeps if sleeps is not None else []
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = guard.main(stdin=stdin, read_lanes=read_lanes, api=api, sleep=waits.append)
    return code, out.getvalue()


class Flaky:
    """A journal read that fails its first `failures` times, then returns `answer`."""

    def __init__(self, failures: int, answer: dict[str, Any]) -> None:
        self.failures, self.answer, self.reads = failures, answer, 0

    def __call__(self) -> dict[str, Any]:
        self.reads += 1
        if self.reads <= self.failures:
            raise Refused("release journal unreadable; not treated as unlocked")
        return self.answer


def unread() -> Any:
    raise AssertionError("the journal was read for a plan that changes no autoscaler")


def test_an_autoscaler_change_with_the_gateway_lease_held_is_refused() -> None:
    for state in ("active", "blocked"):
        code, output = run_guard(AUTOSCALER_CREATED, lambda state=state: lanes(True, state), Runs())
        assert code == 1
        assert AUTOSCALER in output and "gcp gateway lease is held" in output and repr(state) in output


def test_an_autoscaler_change_with_no_lease_and_no_run_passes() -> None:
    api = Runs()
    code, output = run_guard(AUTOSCALER_CREATED, lambda: lanes(False), api)
    assert code == 0, output
    # Every gateway workflow, every unfinished status, after the repository.
    assert api.calls[0] == f"repos/{REPOSITORY}"
    assert len(api.calls) == 1 + len(guard.GATEWAY_WORKFLOWS) * len(guard.UNFINISHED)


def test_an_unreadable_lease_refuses() -> None:
    def refused() -> Any:
        raise Refused("release journal unreadable; not treated as unlocked")

    def broken() -> Any:
        raise OSError("connection reset")

    for read_lanes in (refused, broken, lambda: None, lambda: {"lanes": {}},
                       lambda: {"lanes": {"gateway": {"held": "no"}}}):
        code, output = run_guard(AUTOSCALER_CREATED, read_lanes, Runs())
        assert code == 1
        assert "cannot be read" in output


def test_two_transient_journal_failures_then_a_read_pass() -> None:
    journal, sleeps = Flaky(2, lanes(False)), []
    code, output = run_guard(AUTOSCALER_CREATED, journal, Runs(), sleeps)
    assert code == 0, output
    assert journal.reads == 3 and sleeps == list(guard.BACKOFF_SECONDS)
    # And the read that finally answers still refuses when the lease is held.
    assert run_guard(AUTOSCALER_CREATED, Flaky(2, lanes(True, "active")), Runs())[0] == 1


def test_three_journal_failures_refuse() -> None:
    journal, sleeps = Flaky(3, lanes(False)), []
    code, output = run_guard(AUTOSCALER_CREATED, journal, Runs(), sleeps)
    assert code == 1 and "cannot be read" in output
    assert journal.reads == guard.ATTEMPTS == 3 and sleeps == list(guard.BACKOFF_SECONDS)


def test_a_held_lease_is_an_answer_not_retried() -> None:
    journal, sleeps = Flaky(0, lanes(True, "active")), []
    assert run_guard(AUTOSCALER_CREATED, journal, Runs(), sleeps)[0] == 1
    assert journal.reads == 1 and sleeps == []


def test_two_transient_github_failures_then_a_read_pass() -> None:
    for failing in (f"repos/{REPOSITORY}",
                    f"repos/{REPOSITORY}/actions/workflows/relieve-mig-stockout.yml/runs?status=pending&per_page=5"):
        api, sleeps = Runs(failing=failing, failures=2), []
        code, output = run_guard(AUTOSCALER_CREATED, lambda: lanes(False), api, sleeps)
        assert code == 0, output
        assert api.calls.count(failing) == 3 and sleeps == list(guard.BACKOFF_SECONDS)


def test_three_github_failures_refuse() -> None:
    api, sleeps = Runs(failing="deploy-enclave-gcp.yml/runs?status=queued", failures=3), []
    code, output = run_guard(AUTOSCALER_CREATED, lambda: lanes(False), api, sleeps)
    assert code == 1 and "cannot be read" in output
    assert sum("deploy-enclave-gcp.yml/runs?status=queued" in call for call in api.calls) == 3
    assert sleeps == list(guard.BACKOFF_SECONDS)
    # Another repository behind the name is an answer: refused at once, not retried.
    api, sleeps = Runs(repository_id=1), []
    assert run_guard(AUTOSCALER_CREATED, lambda: lanes(False), api, sleeps)[0] == 1
    assert api.calls == [f"repos/{REPOSITORY}"] and sleeps == []


def test_the_journal_is_read_after_the_runs() -> None:
    # Nearest the apply: the timing margin in the guard's docstring rests on it.
    order: list[str] = []

    def api(path: str) -> tuple[int, Any]:
        order.append("github")
        return Runs()(path)

    def journal() -> dict[str, Any]:
        order.append("journal")
        return lanes(False)

    assert run_guard(AUTOSCALER_CREATED, journal, api)[0] == 0
    assert order[-1] == "journal" and order.count("journal") == 1


def test_a_plan_that_changes_no_autoscaler_reads_nothing() -> None:
    api = Runs(failing="repos/")
    for payload in (UNRELATED, plan(), {"format_version": "1.2"}):
        code, output = run_guard(payload, unread, api)
        assert code == 0, output
    assert api.calls == []


@pytest.mark.parametrize("actions", [["create"], ["update"], ["delete"], ["delete", "create"], ["create", "delete"],
                                     ["unknown"]])
def test_every_change_to_an_autoscaler_counts(actions: list[str]) -> None:
    changed = plan((AUTOSCALER, "google_compute_region_autoscaler", actions))
    assert guard.autoscaler_changes(changed) == [AUTOSCALER]
    assert run_guard(changed, lambda: lanes(True, "active"), Runs())[0] == 1


def test_an_unfinished_gateway_run_refuses_without_a_lease() -> None:
    # A rollout takes its lease only after its build; the stockout workflow
    # takes none. Either one unfinished is a refusal.
    for workflow in guard.GATEWAY_WORKFLOWS:
        for status in guard.UNFINISHED:
            code, output = run_guard(AUTOSCALER_CREATED, lambda: lanes(False), Runs({(workflow, status): 1}))
            assert code == 1
            assert f"{workflow}: 1 run(s) {status}" in output


def test_an_unreadable_github_refuses() -> None:
    for api in (
        Runs(failing="deploy-enclave-gcp.yml/runs?status=waiting"),
        Runs(failing=f"repos/{REPOSITORY}"),
        Runs(repository_id=1),
        lambda path: (0, {"workflow_runs": []}),
        lambda path: (0, None),
    ):
        code, output = run_guard(AUTOSCALER_CREATED, lambda: lanes(False), api)
        assert code == 1
        assert "cannot be read" in output


@pytest.mark.parametrize("payload", ["", "null", "{}", '{"format_version": "1.2", "errored": true}',
                                     '{"format_version": "1.2", "resource_changes": {}}',
                                     '{"format_version": "1.2", "resource_changes": [{"address": "x"}]}'])
def test_an_unreadable_plan_refuses(payload: str) -> None:
    code, output = run_guard(payload, unread, Runs(failing="repos/"))
    assert code == 1
    assert "cannot be read" in output


def test_the_guard_watches_the_resource_the_autoscalers_are() -> None:
    terraform = (ROOT / "infra" / "gateway_autoscalers.tf").read_text(encoding="utf-8")
    assert re.findall(r'^resource "([^"]+)" "[^"]+" \{', terraform, re.MULTILINE) == [guard.AUTOSCALER]


def test_the_workflow_runs_the_guard_on_the_saved_plan_before_apply() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/infra-apply.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["apply"]["steps"] if s.get("name") == "Apply reviewed plan")
    assert "if" not in step and "continue-on-error" not in step
    command = step["run"]
    assert "set -euo pipefail" in command
    check = "terraform -chdir=src/infra show -json tfplan | (cd src && python3 -m scripts.deploy.check_gateway_autoscaler_plan)"
    assert command.count(check) == 1
    lines = [line.strip() for line in command.splitlines()]
    # Unconditional, after the deletion guard, and the last thing before every
    # apply: the last line of the guards' function, which runs right before
    # each apply (the first, and the one retry after a new metric's 404; run
    # as tests/test_infra_apply_metric_retry.py does).
    guards = lines[lines.index("guard_plan() {") + 1 : lines.index("}")]
    assert guards[-1] == check
    assert guards.index(check) > guards.index(
        "terraform -chdir=src/infra show -json tfplan | python3 src/scripts/deploy/check_terraform_plan.py"
    )
    applies = [number for number, line in enumerate(lines) if "src/infra apply tfplan" in line]
    assert len(applies) == 2
    assert all(lines[number - 1] == "guard_plan" for number in applies)
    before = lines[: lines.index(check)]
    assert sum(line.startswith("if ") for line in before) == before.count("fi")
    # The job's own token, read only; not a secret written into the workflow.
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"  # noqa: S105


# --- End to end: the module as the workflow runs it, fake gcloud and gh on PATH.

FAKE_GCLOUD = r"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["FAKE_CALLS"], "a") as log:
    log.write(json.dumps(["gcloud", *args]) + "\n")
uri = "gs://tr-deploy-mutex-quill-cloud-proxy/locks/trusted-router-production.json"
journal = os.environ.get("FAKE_JOURNAL", "")
failed = Path(os.environ["FAKE_CALLS"] + ".failed")
fail_first = int(os.environ.get("FAKE_GCLOUD_FAIL_FIRST", "0"))
if fail_first and (int(failed.read_text()) if failed.exists() else 0) < fail_first:
    failed.write_text(str((int(failed.read_text()) if failed.exists() else 0) + 1))
    sys.stderr.write("ERROR: 503 backend unavailable"); sys.exit(1)
if os.environ.get("FAKE_GCLOUD_DENIED"):
    sys.stderr.write("ERROR: 403 caller does not have storage.objects.get access"); sys.exit(1)
if args[:3] == ["storage", "objects", "describe"] and args[3] == uri:
    if not journal:
        sys.stderr.write("ERROR: 404 No URLs matched"); sys.exit(1)
    print(7); sys.exit(0)
if args[:2] == ["storage", "cp"] and args[2] == uri + "#7" and journal:
    Path(args[3]).write_text(journal); sys.exit(0)
sys.stderr.write("unexpected gcloud call: " + repr(args)); sys.exit(2)
"""

FAKE_GH = r"""
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ["FAKE_CALLS"], "a") as log:
    log.write(json.dumps(["gh", *args]) + "\n")
repo = "Lore-Hex/quill-cloud-proxy"
if args[:3] != ["api", "--hostname", "github.com"] or len(args) != 4:
    sys.exit(2)
path = args[3]
if path == "repos/" + repo:
    print(json.dumps({"id": int(os.environ["FAKE_REPOSITORY_ID"])})); sys.exit(0)
match = re.fullmatch("repos/" + repo + r"/actions/workflows/([^/]+)/runs\?status=([a-z_]+)&per_page=5", path)
if not match:
    print(json.dumps({"message": "Not Found", "status": "404"})); sys.exit(1)
count = 1 if os.environ.get("FAKE_RUNNING") == match[1] + ":" + match[2] else 0
print(json.dumps({"total_count": count, "workflow_runs": [{"html_url": "https://github.com/x/actions/runs/1"}] * count}))
"""


def lease(component: str | None) -> dict[str, Any]:
    granted = {"cloud": "gcp", "owner": f"https://github.com/{REPOSITORY}/actions/runs/123",
               "operation_id": "a" * 32, "state": "active", "created_at": 1_000, "expires_at": 2_000,
               "host": "runner", "pid": 0}
    if component:
        granted["component"] = component
    return granted


def journal_v3(*components: str) -> str:
    leases = {f"gcp/{component}": dict(lease(component), operation_id=f"{n:032x}")
              for n, component in enumerate(components, start=1)}
    return json.dumps({"schema_version": 3, "journal_id": "b" * 32, "leases": leases,
                       "epochs": {key: 1 for key in leases},
                       "holdback": {"cloud": "aws", "release": "abcdef1"} if leases else None})


def journal_v2(component: str | None) -> str:
    return json.dumps({"schema_version": 2, "leases": {"gcp": lease(component)},
                       "holdback": {"cloud": "aws", "release": "abcdef1"}})


@pytest.fixture
def run_module(tmp_path: Path) -> Any:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("gcloud", FAKE_GCLOUD), ("gh", FAKE_GH)):
        fake = bin_dir / name
        fake.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        fake.chmod(0o755)
    calls = tmp_path / "calls.jsonl"

    def run(payload: dict[str, Any], **fake: str) -> tuple[int, str, list[list[str]]]:
        calls.write_text("", encoding="utf-8")
        calls.with_name(calls.name + ".failed").unlink(missing_ok=True)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_CALLS": str(calls),
            "FAKE_REPOSITORY_ID": str(GITHUB_REPOSITORY_IDS[REPOSITORY]),
            **fake,
        }
        result = subprocess.run(  # noqa: S603 - the repository's own module, fake CLIs on PATH
            [sys.executable, "-m", "scripts.deploy.check_gateway_autoscaler_plan"],
            input=json.dumps(payload), text=True, capture_output=True, cwd=ROOT, env=env, timeout=60, check=False,
        )
        logged = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        return result.returncode, result.stdout + result.stderr, logged

    return run


def test_end_to_end_the_held_gateway_lease_refuses(run_module: Any) -> None:
    for journal in (journal_v3("gateway"), journal_v3("control-plane", "gateway"), journal_v2(None),
                    journal_v2("gateway")):
        code, output, _ = run_module(AUTOSCALER_CREATED, FAKE_JOURNAL=journal)
        assert code == 1, output
        assert "gcp gateway lease is held" in output


def test_end_to_end_no_gateway_lease_passes(run_module: Any) -> None:
    # No journal at all, an empty one, and a control plane deploy (which may
    # run beside a gateway rollout, and touches no gateway group).
    for journal in ("", journal_v3(), journal_v3("control-plane"), journal_v2("control-plane")):
        code, output, calls = run_module(AUTOSCALER_CREATED, FAKE_JOURNAL=journal)
        assert code == 0, output
        assert [call[0] for call in calls].count("gh") == 1 + len(guard.GATEWAY_WORKFLOWS) * len(guard.UNFINISHED)


def test_end_to_end_an_unreadable_lease_refuses(run_module: Any) -> None:
    # Each case is read three times, with the real waits between (4 s).
    for fake in ({"FAKE_GCLOUD_DENIED": "1", "FAKE_JOURNAL": journal_v3()},
                 {"FAKE_JOURNAL": journal_v3("gateway").replace('"epochs": {"gcp/gateway": 1}', '"epochs": {}')}):
        code, output, calls = run_module(AUTOSCALER_CREATED, **fake)
        assert code == 1, output
        assert "cannot be read" in output
        assert sum(call[:3] == ["gcloud", "storage", "objects"] for call in calls) == 3


def test_end_to_end_a_transient_journal_error_is_retried(run_module: Any) -> None:
    code, output, calls = run_module(AUTOSCALER_CREATED, FAKE_JOURNAL=journal_v3(), FAKE_GCLOUD_FAIL_FIRST="2")
    assert code == 0, output
    assert sum(call[:3] == ["gcloud", "storage", "objects"] for call in calls) == 3


def test_end_to_end_an_unfinished_rollout_run_refuses(run_module: Any) -> None:
    code, output, _ = run_module(AUTOSCALER_CREATED, FAKE_JOURNAL=journal_v3(),
                                 FAKE_RUNNING="deploy-enclave-gcp.yml:in_progress")
    assert code == 1, output
    assert "deploy-enclave-gcp.yml: 1 run(s) in_progress" in output
    code, output, _ = run_module(AUTOSCALER_CREATED, FAKE_JOURNAL=journal_v3(), FAKE_REPOSITORY_ID="1")
    assert code == 1, output


def test_end_to_end_a_plan_without_autoscaler_changes_reads_nothing(run_module: Any) -> None:
    code, output, calls = run_module(UNRELATED, FAKE_GCLOUD_DENIED="1", FAKE_JOURNAL=journal_v3("gateway"))
    assert code == 0, output
    assert calls == []
