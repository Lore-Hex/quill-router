"""infra-apply.yml applies once more after a new log-based metric's refusal, and on nothing else.

An alert policy over a log-based metric created in the same apply is refused
with a 404 until the metric reaches Cloud Monitoring, up to ten minutes later
(the apply of #3203), and with a 400 where its condition is PromQL (the apply
of #4268). infra/tools/check_metric_propagation_failure.py tells
that failure from every other; the workflow's apply step then waits, plans
again, runs every guard on the new plan and applies once more.

The classifier is run on outputs shaped like Terraform's, with colour and
without, whole and cut short. The apply step is run verbatim, with a fake
terraform, a fake sleep and a fake python3 that records each guard and the
plan that it stands before (the classifier itself runs for real), and once
with a tee that fails partway.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CLASSIFIER = ROOT / "infra" / "tools" / "check_metric_propagation_failure.py"

DELETION_GUARD = "src/scripts/deploy/check_terraform_plan.py"
WEBFONT_GUARD = "src/infra/tools/check_webfont_plan.py"
NYTE_GUARD = "src/infra/tools/check_nyte_404_plan.py"
OF_MAIN_GUARD = "src/scripts/deploy/check_apply_is_of_main.py"
AUTOSCALER_GUARD = "scripts.deploy.check_gateway_autoscaler_plan"

RED_BAR = "\x1b[31m│\x1b[0m "
YELLOW_BAR = "\x1b[33m│\x1b[0m "


def created(metric: str, address: str | None = None) -> str:
    return (
        f"\x1b[0m\x1b[1mgoogle_logging_metric.{address or metric}: Creating...\x1b[0m\x1b[0m\n"
        f"\x1b[0m\x1b[1mgoogle_logging_metric.{address or metric}: Creation complete after 2s [id={metric}]\x1b[0m\n"
    )


def planned(metric: str, value_type: str | None) -> dict[str, object]:
    """A metric in the applied plan. One without a descriptor is a counter."""
    descriptor = [] if value_type is None else [{"metric_kind": "DELTA", "value_type": value_type}]
    return {"type": "google_logging_metric", "change": {
        "actions": ["create"], "after": {"name": metric, "metric_descriptor": descriptor}}}


# What every apply here had planned: metrics of each kind, a resource that is going and one of another type.
DISTRIBUTIONS = ("d", "nginx/latency-5xx", "fastpath_settle_answered", "fastpath_heartbeat_answered")
PLAN: dict[str, object] = {"resource_changes": [
    *(planned(metric, "DISTRIBUTION") for metric in DISTRIBUTIONS), planned("m", "INT64"), planned("n", None),
    {"type": "google_logging_metric", "change": {"actions": ["delete"], "after": None}},
    {"type": "google_monitoring_metric_descriptor", "change": {"actions": ["create"], "after": {
        "name": "n", "metric_descriptor": [{"value_type": "DISTRIBUTION"}]}}},
]}


# The provider's wording (terraform-provider-google 7.46.1): "Error creating
# AlertPolicy: %s", and "Error updating AlertPolicy %q: %s" with the policy's id.
CREATING = "Error creating AlertPolicy"
UPDATING = 'Error updating AlertPolicy "projects/example/alertPolicies/1"'


def not_found(metric: str, operation: str = CREATING, metric_type: str | None = None) -> str:
    return (
        f"{operation}: googleapi: Error 404: Cannot find metric(s) that match type = "
        f'"{metric_type or "logging.googleapis.com/user/" + metric}". If a metric was created recently, it could'
        " take up to 10 minutes to become available. Please try again soon."
    )


def not_in_promql(series: str, operation: str = CREATING) -> str:
    """The refusal of a PromQL condition, with the two spaces that it has."""
    return (f"{operation}: googleapi: Error 400: The following PromQL metric(s) are invalid:  "
            f"logging_googleapis_com:user_{series}")


def diagnostic(summary: str, *, severity: str = "Error", colour: bool = True) -> str:
    """One diagnostic as Terraform prints it, boxed with colour, plain with -no-color."""
    if not colour:
        return f"\n{severity}: {summary}\n\n  with google_monitoring_alert_policy.example,\n  on example.tf line 1:\n\n"
    bar, start, end = (RED_BAR, "\x1b[31m╷", "\x1b[31m╵") if severity == "Error" else (YELLOW_BAR, "\x1b[33m╷", "\x1b[33m╵")
    colour_code = "\x1b[31m" if severity == "Error" else "\x1b[33m"
    return (
        f"{start}\x1b[0m\x1b[0m\n"
        f"{bar}\x1b[0m\x1b[1m{colour_code}{severity}: \x1b[0m\x1b[0m\x1b[1m{summary}\x1b[0m\n"
        f"{bar}\x1b[0m\n"
        f"{bar}\x1b[0m\x1b[0m  with google_monitoring_alert_policy.example,\n"
        f"{bar}\x1b[0m\x1b[0m  on example.tf line 1, in resource \"google_monitoring_alert_policy\" \"example\":\n"
        f"{end}\x1b[0m\x1b[0m\n"
    )


def bare_heading(*, colour: bool = True) -> str:
    """A diagnostic whose heading is "Error:" and nothing more, not even a space."""
    if not colour:
        return "\nError:\n\n"
    return f"\x1b[31m╷\x1b[0m\x1b[0m\n{RED_BAR}\x1b[0m\x1b[1m\x1b[31mError:\x1b[0m\n\x1b[31m╵\x1b[0m\x1b[0m\n"


def without_line(output: str, marker: str) -> str:
    """The output less the one line holding `marker`: a box missing its top or bottom."""
    lines = output.splitlines(keepends=True)
    [index] = [number for number, line in enumerate(lines) if marker in line]
    return "".join(lines[:index] + lines[index + 1 :])


CHECK_WARNING = diagnostic("Check block assertion failed", severity="Warning")
# The apply of #3203: two metrics and the two policies over them, an uptime
# check created beside them, and a check block's warning.
APPLY_3203 = (
    created("dns_reconciler_pass_completed")
    + created("dns_reconciler_fatal")
    + "\x1b[0m\x1b[1mgoogle_monitoring_uptime_check_config.gateway_api[\"uptime\"]: Creation complete after 2s\x1b[0m\n"
    + CHECK_WARNING
    + diagnostic(not_found("dns_reconciler_fatal"))
    + diagnostic(not_found("dns_reconciler_pass_completed"))
)
# The apply of #4268: two distributions, and a policy in PromQL over each one's sum.
APPLY_4268 = (
    created("fastpath_settle_answered", address='fastpath_answered["settle"]')
    + created("fastpath_heartbeat_answered", address='fastpath_answered["heartbeat"]')
    + diagnostic(not_in_promql("fastpath_heartbeat_answered_sum"))
    + diagnostic(not_in_promql("fastpath_settle_answered_sum"))
)
OTHER_ERROR = diagnostic('Error creating Service: googleapi: Error 403: Permission denied on resource "example"')


def classify(output: str, folder: Path) -> subprocess.CompletedProcess[str]:
    plan = folder / "plan.json"
    plan.write_text(json.dumps(PLAN), encoding="utf-8")
    return subprocess.run(  # noqa: S603 -- repository script with fixture input
        [sys.executable, str(CLASSIFIER), str(plan)], input=output, text=True, capture_output=True, encoding="utf-8",
    )


@pytest.mark.parametrize("output", [
    pytest.param(APPLY_3203, id="the-apply-of-3203"),
    pytest.param(created("m") + diagnostic(not_found("m"), colour=False), id="no-color"),
    pytest.param(created("m") + diagnostic(not_found("m", UPDATING)), id="a-policy-updated-onto-a-new-metric"),
    pytest.param(created("m", address='fleet["m"]') + diagnostic(not_found("m")), id="a-metric-of-a-for-each"),
    # A metric name may hold "/"; the 404 names it whole.
    pytest.param(created("nginx/requests", address="nginx_requests") + diagnostic(not_found("nginx/requests")),
                 id="a-metric-whose-name-holds-a-slash"),
    pytest.param(APPLY_4268, id="the-apply-of-4268"),
    pytest.param(APPLY_3203 + APPLY_4268, id="both-refusals-in-one-apply"),
    pytest.param(created("m") + diagnostic(not_in_promql("m", UPDATING), colour=False),
                 id="a-promql-policy-updated-onto-a-new-metric"),
    pytest.param(created("n") + diagnostic(not_in_promql("n")), id="a-counter-without-a-descriptor"),
    pytest.param(created("d") + diagnostic(not_in_promql("d_sum"), colour=False), id="a-distributions-sum"),
    pytest.param(created("d") + diagnostic(not_in_promql("d_count")), id="a-distributions-count"),
    pytest.param(created("d") + diagnostic(not_in_promql("d_bucket")), id="a-distributions-buckets"),
    pytest.param(created("nginx/requests-5xx", address="nginx") + diagnostic(not_in_promql("nginx_requests_5xx")),
                 id="a-name-that-promql-writes-otherwise"),
    pytest.param(created("nginx/latency-5xx", address="nginx") + diagnostic(not_in_promql("nginx_latency_5xx_sum")),
                 id="a-distribution-whose-name-promql-writes-otherwise"),
])
def test_a_new_metrics_refusal_alone_is_retried(output: str, tmp_path: Path) -> None:
    result = classify(output, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "Applying once more" in result.stdout


@pytest.mark.parametrize("output", [
    pytest.param("", id="no-output"),
    pytest.param(created("m") + CHECK_WARNING, id="warnings-and-no-error"),
    pytest.param(created("m") + OTHER_ERROR, id="another-error"),
    pytest.param(APPLY_3203 + OTHER_ERROR, id="the-404-beside-another-error"),
    pytest.param(OTHER_ERROR + APPLY_3203, id="another-error-first"),
    pytest.param(diagnostic(not_found("m")), id="a-metric-this-apply-did-not-create"),
    pytest.param(created("m") + diagnostic(not_found("n")), id="another-metric-than-the-one-created"),
    pytest.param(created("m") + diagnostic(not_found("m", metric_type="compute.googleapis.com/m")),
                 id="not-a-log-based-metric"),
    pytest.param(created("m") + diagnostic(not_found("m").replace("Error 404", "Error 400")), id="not-a-404"),
    pytest.param(created("m") + diagnostic(not_found("m", "Error creating Metric")), id="not-an-alert-policy"),
    pytest.param(created("m") + diagnostic(not_found("m") + " Quota exceeded."), id="the-404-and-more-after-it"),
    pytest.param(APPLY_4268 + OTHER_ERROR, id="the-promql-400-beside-another-error"),
    pytest.param(diagnostic(not_in_promql("d_sum")), id="a-promql-metric-this-apply-did-not-create"),
    pytest.param(created("m") + diagnostic(not_in_promql("d_sum")), id="another-promql-metric-than-the-one-created"),
    # One refusal to wait for does not excuse the one beside it.
    pytest.param(created("m") + diagnostic(not_in_promql("m")) + diagnostic(not_in_promql("n")),
                 id="a-metric-created-and-then-one-not"),
    pytest.param(created("m") + diagnostic(not_in_promql("n")) + diagnostic(not_in_promql("m")),
                 id="a-metric-not-created-and-then-one-that-was"),
    # A policy that names a series its metric never has is refused however long it waits.
    pytest.param(created("d") + diagnostic(not_in_promql("d_mean")), id="a-series-that-no-distribution-has"),
    pytest.param(created("d") + diagnostic(not_in_promql("d")), id="a-distribution-by-its-bare-name"),
    *(pytest.param(created(metric) + diagnostic(not_in_promql(metric + series)), id=f"a-counters-{metric}{series}")
      for metric in ("m", "n") for series in ("_sum", "_count", "_bucket")),
    pytest.param(created("m") + diagnostic(not_in_promql("m").replace(
        "The following PromQL metric(s) are invalid:  ", "The PromQL query is malformed near ")),
        id="a-400-for-the-query-itself"),
    pytest.param(created("requests") + diagnostic(not_in_promql("nginx_requests_sum")),
                 id="a-promql-metric-that-only-ends-like-the-one-created"),
    pytest.param(created("m") + diagnostic(not_in_promql("m").replace("logging_", "compute_")),
                 id="a-promql-metric-that-is-not-log-based"),
    pytest.param(created("m") + diagnostic(not_in_promql("m").replace("Error 400", "Error 403")),
                 id="the-promql-words-with-another-status"),
    pytest.param(created("m") + diagnostic(not_in_promql("m") + ", compute_googleapis_com:n"),
                 id="a-second-promql-metric-beside-the-one-created"),
    pytest.param(created("m") + created("n") + diagnostic(not_in_promql("m") + ", logging_googleapis_com:user_n"),
                 id="two-created-metrics-in-one-refusal"),
    pytest.param(created("m") + diagnostic(not_in_promql("m", "Error creating Metric")),
                 id="a-promql-400-of-no-alert-policy"),
    # Distinct metrics that share a suffix are distinct.
    pytest.param(created("nginx/requests", address="nginx_requests") + diagnostic(not_found("requests")),
                 id="a-404-for-requests-after-creating-nginx-requests"),
    pytest.param(created("requests") + diagnostic(not_found("nginx/requests")),
                 id="a-404-for-nginx-requests-after-creating-requests"),
    # A heading with no summary at all is an error too, boxed or not.
    pytest.param(APPLY_3203 + bare_heading(), id="a-bare-boxed-error-beside-the-404s"),
    pytest.param(created("m") + diagnostic(not_found("m"), colour=False) + bare_heading(colour=False),
                 id="a-bare-error-beside-the-404-without-colour"),
    # Output cut short: what is missing may be the error that rules a retry out.
    pytest.param(APPLY_3203 + f"\x1b[31m╷\x1b[0m\x1b[0m\n{RED_BAR}\x1b[0m\x1b[1m\x1b[31mError:",
                 id="cut-off-in-a-second-error-heading"),
    pytest.param(without_line(created("m") + diagnostic(not_found("m")), "╵"), id="the-404s-box-never-closed"),
    pytest.param(created("m") + "\nError: " + not_found("m")[:-30], id="cut-off-inside-the-404-without-colour"),
    # What is left of user_d_sum_typo names a series that d has.
    pytest.param(created("d") + "\nError: " + not_in_promql("d_sum"), id="cut-off-inside-a-promql-name"),
    pytest.param(without_line(created("m") + diagnostic(not_found("m")), "╷"), id="the-404s-box-never-opened"),
    pytest.param(created("m") + diagnostic(not_found("m")) + "\x1b[31m╵\x1b[0m\x1b[0m\n", id="a-box-closed-twice"),
    pytest.param(created("m") + "\x1b[31m╷\x1b[0m\x1b[0m\n" + diagnostic(not_found("m")), id="a-box-opened-twice"),
    pytest.param(created("m") + diagnostic(not_found("m")) + RED_BAR + "\x1b[0m  on example.tf line 2:\n",
                 id="a-box-side-outside-any-box"),
])
def test_anything_else_is_not_retried(output: str, tmp_path: Path) -> None:
    result = classify(output, tmp_path)
    assert result.returncode == 1
    assert "no retry" in result.stderr


# --- The apply step, run verbatim.

FAKE_TERRAFORM = r"""
import json, os, sys
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
args = sys.argv[1:]

def count(name, bump=False):
    path = state / name
    value = int(path.read_text()) if path.exists() else 0
    if bump:
        path.write_text(str(value + 1))
    return value

def log(*entry):
    with (state / "calls.jsonl").open("a") as calls:
        calls.write(json.dumps(list(entry)) + "\n")

if args == ["-chdir=src/infra", "show", "-json", "tfplan"]:
    print(json.dumps({"plan": count("plans"), **json.loads(os.environ["FAKE_PLAN"])}))
elif args == ["-chdir=src/infra", "plan", "-out=tfplan"]:
    log("plan", count("plans", bump=True) + 1)
elif args == ["-chdir=src/infra", "apply", "tfplan"]:
    log("apply", count("plans"))
    outcome = json.loads(os.environ["FAKE_APPLIES"])[count("applies", bump=True)]
    # Terraform writes progress to stdout and diagnostics to stderr.
    sys.stdout.write(outcome["stdout"])
    sys.stdout.flush()
    sys.stderr.write(outcome["stderr"])
    sys.exit(outcome["code"])
else:
    sys.stderr.write("unexpected terraform call: %r\n" % args)
    sys.exit(2)
"""

FAKE_PYTHON = r"""
import json, os, sys
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
args = sys.argv[1:]

def log(*entry):
    with (state / "calls.jsonl").open("a") as calls:
        calls.write(json.dumps(list(entry)) + "\n")

if args[:1] == ["src/infra/tools/check_metric_propagation_failure.py"]:
    # Which plan it is given: the one that the failed apply applied.
    log("classify", *(json.loads(Path(path).read_text())["plan"] for path in args[1:]))
    os.execv(sys.executable, [sys.executable, "-B", *args])
if args == ["src/scripts/deploy/check_apply_is_of_main.py", "src", "example-owner/example-repository"]:
    # The one guard that reads no plan: it asks the checkout. The plan it
    # stands before is the last that was made.
    guard = args[0]
    plans = state / "plans"
    plan = int(plans.read_text()) if plans.exists() else 0
else:
    guard = args[1] if args[0] == "-m" else args[0]
    plan = json.loads(sys.stdin.read())["plan"]
log("guard", guard, plan)
if os.environ.get("FAKE_REFUSE") == "%s@%d" % (guard, plan):
    sys.stderr.write("refused\n")
    sys.exit(1)
"""

# Passes everything on, as tee does, but keeps only the first FAKE_TEE_KEEPS
# bytes in the file and then fails, as on a full disk.
FAKE_TEE = r"""
import os, sys

data = sys.stdin.buffer.read()
sys.stdout.buffer.write(data)
with open(sys.argv[1], "wb") as log:
    log.write(data[: int(os.environ["FAKE_TEE_KEEPS"])])
sys.stderr.write("tee: write error: No space left on device\n")
sys.exit(1)
"""

FAKE_SLEEP = r"""
import json, os, sys
from pathlib import Path

with (Path(os.environ["FAKE_STATE"]) / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps(["sleep", *sys.argv[1:]]) + "\n")
"""


def apply_step() -> dict[str, object]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/infra-apply.yml").read_text(encoding="utf-8"))
    step: dict[str, object] = next(
        s for s in workflow["jobs"]["apply"]["steps"] if s.get("name") == "Apply reviewed plan"
    )
    return step


def run_apply_step(
    tmp_path: Path, applies: list[tuple[str, str, int]], *, refuse: str = "", only_flags: bool = False,
    tee_keeps: int | None = None, python: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[list[object]]]:
    bash = shutil.which("bash")
    assert bash, "the apply step runs in bash"
    step = apply_step()
    assert step["shell"] == "bash"
    bin_dir, state, runner_temp = tmp_path / "bin", tmp_path / "state", tmp_path / "runner-temp"
    for directory in (bin_dir, state, runner_temp):
        directory.mkdir()
    # The job checks the repository out at src/; the classifier runs from it. What is at src/
    # here is the two folders that the step names and no checkout: nothing that asked git there
    # would be asking this repository.
    (tmp_path / "src").mkdir()
    for folder in ("infra", "scripts"):
        (tmp_path / "src" / folder).symlink_to(ROOT / folder, target_is_directory=True)
    assert sorted(entry.name for entry in (tmp_path / "src").iterdir()) == ["infra", "scripts"]
    assert not (tmp_path / "src" / ".git").exists(), "what the step has at src/ is a checkout"
    fakes = [("terraform", FAKE_TERRAFORM), ("python3", FAKE_PYTHON), ("sleep", FAKE_SLEEP)]
    if tee_keeps is not None:
        fakes.append(("tee", FAKE_TEE))
    for name, source in fakes:
        (tmp_path / f"fake_{name}.py").write_text(source, encoding="utf-8")
        wrapper = bin_dir / name
        # No bytecode beside an interpreter's own files, from a stand-in or from what it starts.
        # The two paths are quoted for the shell that reads the stand-in: a folder's name can have
        # anything in it, and a `$` there would be read as a variable's.
        wrapper.write_text(
            f'#!/bin/sh\nexec {shlex.quote(str(python or sys.executable))} -B '
            f'{shlex.quote(str(tmp_path / f"fake_{name}.py"))} "$@"\n')
        wrapper.chmod(0o700)
    script = tmp_path / "apply.sh"
    script.write_text(str(step["run"]), encoding="utf-8")
    flag = "true" if only_flags else "false"
    # Each stand-in is what the step's shell finds by its name, before the step runs: a folder
    # whose name has the path's separator would be read as two, and the machine's own python3
    # would run the guards themselves.
    path = f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin"
    found = subprocess.run(  # noqa: S603 -- the shell's own lookup, of names fixed here
        [bash, "--noprofile", "--norc", "-c", 'command -v "$@"', "bash", *(name for name, _ in fakes)],
        capture_output=True, text=True, encoding="utf-8", timeout=120, env={"PATH": path},
    )
    assert found.stdout.splitlines() == [str(bin_dir / name) for name, _ in fakes], found.stdout
    result = subprocess.run(  # noqa: S603 -- the workflow step against fake tools
        # GitHub's own invocation of `shell: bash`.
        [bash, "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=120,
        env={
            "PATH": path,
            # No repository above the working folder is one that git finds from it.
            "GIT_CEILING_DIRECTORIES": str(tmp_path.resolve()),
            "RUNNER_TEMP": str(runner_temp),
            "FAKE_STATE": str(state),
            "FAKE_APPLIES": json.dumps([{"stdout": out, "stderr": err, "code": code} for out, err, code in applies]),
            "FAKE_PLAN": json.dumps(PLAN),
            "FAKE_REFUSE": refuse,
            "FAKE_TEE_KEEPS": str(tee_keeps),
            "WEBFONTS_ONLY": flag,
            "NYTE_404_ONLY": flag,
            "GH_TOKEN": "unused",
            # GitHub sets it for every step; the guard of main is given it.
            "GITHUB_REPOSITORY": "example-owner/example-repository",
        },
    )
    calls_file = state / "calls.jsonl"
    calls = [json.loads(line) for line in calls_file.read_text().splitlines()] if calls_file.exists() else []
    return result, calls


def guards(plan: int, *, only_flags: bool = False) -> list[list[object]]:
    names = [DELETION_GUARD, WEBFONT_GUARD, NYTE_GUARD] if only_flags else [DELETION_GUARD]
    return [["guard", name, plan] for name in [OF_MAIN_GUARD, *names, AUTOSCALER_GUARD]]


# The progress lines go to stdout and the diagnostics to stderr, as Terraform
# writes them: the step must read both.
METRIC_404 = (created("dns_reconciler_pass_completed") + created("dns_reconciler_fatal"),
              CHECK_WARNING + diagnostic(not_found("dns_reconciler_fatal"))
              + diagnostic(not_found("dns_reconciler_pass_completed")), 1)
# The same of two distributions read in PromQL, which the plan alone says they are.
METRIC_400 = (created("fastpath_settle_answered") + created("fastpath_heartbeat_answered"),
              diagnostic(not_in_promql("fastpath_heartbeat_answered_sum"))
              + diagnostic(not_in_promql("fastpath_settle_answered_sum")), 1)
APPLIED = ("\x1b[0m\x1b[1mApply complete! Resources: 2 added, 0 changed, 0 destroyed.\x1b[0m\n", "", 0)
FAILED_OTHERWISE = (created("m"), OTHER_ERROR, 1)


def test_an_apply_that_succeeds_is_not_repeated(tmp_path: Path) -> None:
    result, calls = run_apply_step(tmp_path, [APPLIED])
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == [*guards(0), ["apply", 0]]
    assert "Apply complete!" in result.stdout


def test_the_stand_ins_run_in_a_folder_of_any_name(tmp_path: Path) -> None:
    """A stand-in is a command that a shell reads, with two paths in it: its
    source, and the interpreter that runs it. With both in a folder whose name
    has what a shell reads as its own, each still runs its own source, and
    the step's calls are written down as in any other folder."""
    odd = tmp_path / "a $HOME `x` 'q' \"d\" folder"
    odd.mkdir()
    python = odd / "an interpreter"
    python.symlink_to(sys.executable)
    result, calls = run_apply_step(odd, [METRIC_404, APPLIED], python=python)
    for name in ("terraform", "python3", "sleep"):
        assert (odd / "bin" / name).read_text(encoding="utf-8").count(shlex.quote(str(odd))[:-1]) == 2, name
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == [*guards(0), ["apply", 0], ["classify", 0], ["sleep", "600"], ["plan", 1], *guards(1), ["apply", 1]]


@pytest.mark.parametrize("only_flags", [False, True])
def test_a_new_metrics_404_waits_plans_guards_and_applies_once_more(tmp_path: Path, only_flags: bool) -> None:
    result, calls = run_apply_step(tmp_path, [METRIC_404, APPLIED], only_flags=only_flags)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == [
        *guards(0, only_flags=only_flags), ["apply", 0],
        ["classify", 0], ["sleep", "600"], ["plan", 1],
        *guards(1, only_flags=only_flags), ["apply", 1],
    ]
    # The failed apply's output still reaches the job's log.
    assert "Error 404: Cannot find metric(s)" in result.stdout


def test_a_new_distributions_400_is_told_from_the_applied_plan(tmp_path: Path) -> None:
    result, calls = run_apply_step(tmp_path, [METRIC_400, APPLIED])
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == [*guards(0), ["apply", 0], ["classify", 0], ["sleep", "600"], ["plan", 1], *guards(1), ["apply", 1]]


def test_the_retry_happens_once(tmp_path: Path) -> None:
    result, calls = run_apply_step(tmp_path, [METRIC_404, METRIC_404, APPLIED])
    assert result.returncode != 0
    assert calls == [*guards(0), ["apply", 0], ["classify", 0], ["sleep", "600"], ["plan", 1], *guards(1), ["apply", 1]]


@pytest.mark.parametrize("apply", [
    pytest.param(FAILED_OTHERWISE, id="another-error"),
    pytest.param((METRIC_404[0], METRIC_404[1] + OTHER_ERROR, 1), id="the-404-beside-another-error"),
    pytest.param(("", "", 1), id="no-diagnostic"),
])
def test_any_other_failure_fails_at_once(tmp_path: Path, apply: tuple[str, str, int]) -> None:
    result, calls = run_apply_step(tmp_path, [apply, APPLIED])
    assert result.returncode != 0
    assert calls == [*guards(0), ["apply", 0], ["classify", 0]]
    assert "no retry" in result.stderr


@pytest.mark.parametrize("apply", [
    # The 404s reach the file and the error after them does not: classified,
    # the short log would pass.
    pytest.param((METRIC_404[0], METRIC_404[1] + OTHER_ERROR, 1), id="a-mixed-failure-kept-only-up-to-its-404s"),
    pytest.param(APPLIED, id="an-apply-that-succeeded"),
])
def test_a_failed_tee_fails_the_step_without_a_retry(tmp_path: Path, apply: tuple[str, str, int]) -> None:
    keeps = len((METRIC_404[0] + METRIC_404[1]).encode())
    result, calls = run_apply_step(tmp_path, [apply, APPLIED], tee_keeps=keeps)
    assert result.returncode != 0
    assert calls == [*guards(0), ["apply", 0]]
    assert "not kept whole" in result.stderr and "no retry" in result.stderr
    # The whole output still reaches the job's log.
    assert apply[0] + apply[1] in result.stdout


@pytest.mark.parametrize("guard", [DELETION_GUARD, OF_MAIN_GUARD, AUTOSCALER_GUARD])
def test_a_guard_refusing_the_new_plan_stops_the_retry(tmp_path: Path, guard: str) -> None:
    # The guards are a function; a refusal inside it must still stop the step.
    result, calls = run_apply_step(tmp_path, [METRIC_404, APPLIED], refuse=f"{guard}@1")
    assert result.returncode != 0
    assert ["apply", 1] not in calls
    assert calls[-1] == ["guard", guard, 1]


@pytest.mark.parametrize("guard", [DELETION_GUARD, OF_MAIN_GUARD, AUTOSCALER_GUARD])
def test_a_guard_refusing_the_first_plan_stops_before_any_apply(tmp_path: Path, guard: str) -> None:
    result, calls = run_apply_step(tmp_path, [APPLIED], refuse=f"{guard}@0")
    assert result.returncode != 0
    assert not any(call[0] == "apply" for call in calls)
    assert calls[-1] == ["guard", guard, 0]
