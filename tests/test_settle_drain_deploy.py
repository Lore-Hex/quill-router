"""Execute the worker release step with the existing CLI harness."""
from __future__ import annotations

import copy
import io
import itertools
import json
import os
import runpy
import shutil
from pathlib import Path

import pytest

from tests.deploy_script_harness import (
    SCRIPT_FIXTURES,
    DeployScriptHarness,
    ScriptFixture,
    summarise,
)
from tests.test_superseded_deploy import _finalize_outcome, _needs
from trusted_router.config import Settings

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = "scripts/deploy/settle_drain_worker.sh"
CONFIG = runpy.run_path(str(ROOT / "scripts/deploy/settle_drain_config.py"))
worker_plan = CONFIG["worker_plan"]


def router_revision():
    env = dict(TR_GCP_PROJECT_ID="quill-cloud-proxy", TR_SPANNER_INSTANCE_ID="test-instance",
               TR_SPANNER_DATABASE_ID="test-database", TR_RELEASE="a" * 7,
               TR_SOURCE_REVISION="a" * 40, TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED="false",
               TR_ASYNC_SETTLE_HANDOFF_MODE="memory",
               TR_STRIPE_SECRET_KEY="must-not-copy", TR_INTERNAL_GATEWAY_TOKEN="must-not-copy")  # noqa: S106
    return {"spec": {"serviceAccountName": "router@quill-cloud-proxy.iam.gserviceaccount.com",
                     "containers": [{"image": "us-central1-docker.pkg.dev/test/router@sha256:" + "b" * 64,
                                     "env": [{"name": k, "value": v} for k, v in env.items()] +
                                     [{"name": "TR_SENTRY_DSN", "valueFrom": {"secretKeyRef": {"name": "trustedrouter-sentry-dsn", "key": "latest"}}}]}]}}


def test_worker_plan_validates_with_only_sentry_and_does_not_mutate_router():
    original = router_revision()
    before = copy.deepcopy(original)
    plan = worker_plan(original)
    cfg = Settings(_env_file=None, sentry_dsn="https://public@example.com/1", **{name.removeprefix("TR_").lower(): value for name, value in plan["env"].items()})
    assert cfg.service_surface == "settle-drain" and cfg.settle_outbox_fast_drain_enabled
    assert cfg.async_settle_handoff_mode == "outbox"
    assert "TR_ASYNC_SETTLE_HANDOFF_MODE" not in plan["env"]
    assert cfg.settle_outbox_stall_seconds == 26
    assert plan["env"]["TR_LOOP_STALL_EXIT_SECONDS"] == "30"
    assert plan["secrets"] == {"TR_SENTRY_DSN": {"name": "trustedrouter-sentry-dsn", "key": "latest"}}
    assert cfg.settle_outbox_lease_seconds == 30
    assert cfg.settle_outbox_pass_budget_seconds == 2
    assert cfg.settle_outbox_poll_interval_seconds == cfg.settle_outbox_health_publish_interval_seconds == 1
    assert cfg.settle_outbox_workspace_slots == 2
    assert cfg.settle_outbox_claim_batch == cfg.settle_outbox_worker_concurrency == 4
    assert original == before
    assert not any("SECRET" in k or "TOKEN" in k or "PASSWORD" in k or "PRIVATE_KEY" in k for k in plan["env"])


@pytest.mark.parametrize("mutation", ["image", "fast", "revision", "missing", "duplicate"])
def test_worker_plan_rejects_ambiguous_or_unreleased_router(mutation):
    revision = router_revision()
    container = revision["spec"]["containers"][0]
    if mutation == "image":
        container["image"] = "router:latest"
    elif mutation == "missing":
        container["env"] = []
    elif mutation == "duplicate":
        container["env"].append(container["env"][0])
    else:
        name = "TR_SOURCE_REVISION" if mutation == "revision" else "TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED"
        next(e for e in container["env"] if e["name"] == name)["value"] = "true"
    with pytest.raises(ValueError):
        worker_plan(revision)


# Each switch that the worker takes from the router's revision.
COPIED_SWITCHES = ("TR_FASTPATH_FULL_RECORD", "TR_FASTPATH_MARKED_SETTLES", "TR_FASTPATH_SETTLE_FOLLOWUPS")


def test_the_worker_copies_these_switches_alone():
    assert CONFIG["OPTIONAL_COPIED_BOOLS"] == COPIED_SWITCHES


@pytest.mark.parametrize("name", COPIED_SWITCHES)
@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [(None, "false"), ("", "false"), ("false", "false"), ("true", "true")],
)
def test_worker_plan_copies_each_optional_switch(name, raw_value, expected):
    revision = router_revision()
    env_list = revision["spec"]["containers"][0]["env"]
    # A marked settle needs the full record, in the worker as in the router.
    others = {"TR_FASTPATH_FULL_RECORD": "true"} if name == "TR_FASTPATH_MARKED_SETTLES" else {}
    env_list += [{"name": other, "value": value} for other, value in others.items()]
    if raw_value is not None:
        env_list.append({"name": name, "value": raw_value})
    plan = worker_plan(revision)
    assert {switch: plan["env"][switch] for switch in COPIED_SWITCHES} == {
        **dict.fromkeys(COPIED_SWITCHES, "false"), **others, name: expected}
    cfg = Settings(
        _env_file=None,
        sentry_dsn="https://public@example.com/1",
        **{env.removeprefix("TR_").lower(): value for env, value in plan["env"].items()},
    )
    assert getattr(cfg, name.removeprefix("TR_").lower()) is (expected == "true")


def test_the_worker_has_all_three_on_as_the_routers_have_them_for_a_mark():
    """What the routers of every region are given before the first mark
    (scripts/deploy/rollout.sh): the worker's settings start with the three too."""
    revision = router_revision()
    revision["spec"]["containers"][0]["env"] += [{"name": name, "value": "true"} for name in COPIED_SWITCHES]
    plan = worker_plan(revision)
    assert {switch: plan["env"][switch] for switch in COPIED_SWITCHES} == dict.fromkeys(COPIED_SWITCHES, "true")
    cfg = Settings(
        _env_file=None,
        sentry_dsn="https://public@example.com/1",
        **{env.removeprefix("TR_").lower(): value for env, value in plan["env"].items()},
    )
    assert cfg.fastpath_full_record and cfg.fastpath_marked_settles and cfg.fastpath_settle_followups
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text()
    for name in COPIED_SWITCHES:
        assert f'  "{name}=true"\n' in rollout, name


# Whose settles the routers mark, which the worker has to count the hundredth by.
MARK_LIST, MARK_PERCENT = "TR_FASTPATH_SETTLE_MARK_WORKSPACES", "TR_FASTPATH_SETTLE_MARK_PERCENT"
NOT_STREAMING_PERCENT = "TR_FASTPATH_NOT_STREAMING_PERCENT"
MESSAGES_PERCENT = "TR_FASTPATH_MESSAGES_PERCENT"
ALL_ON = [{"name": name, "value": "true"} for name in COPIED_SWITCHES]


def test_the_worker_copies_these_marks_alone():
    assert tuple(CONFIG["OPTIONAL_COPIED_MARKS"]) == (
        MARK_LIST, MARK_PERCENT, NOT_STREAMING_PERCENT, MESSAGES_PERCENT,
    )


CELLS = "TR_FASTPATH_CELLS"
TWO_CELLS = "us-east4=10.150.0.0/20,us-central1=10.128.0.0/20"


def test_the_worker_asks_the_cells_that_the_routers_ask(monkeypatch):
    """Its own region's first, whichever way the router's own go. No setting of
    the plan names that region: the worker runs where routers are first made.
    It reads them as it does there, from its environment."""
    assert tuple(CONFIG["OPTIONAL_COPIED_CELLS"]) == (CELLS,)
    both = ["10.128.0.0/20", "10.150.0.0/20"]
    many = [f"region-{i}=10.{i}.0.0/20" for i in range(1, 12)]
    for listed, asked in ((None, []), ("", []), (" , ", []), (TWO_CELLS, both), (TWO_CELLS.replace(",", " , ") + ",", both),
                          (",".join(many), [cell.partition("=")[2] for cell in many])):
        revision = router_revision()
        if listed is not None:
            revision["spec"]["containers"][0]["env"].append({"name": CELLS, "value": listed})
        plan = worker_plan(revision)
        assert plan["env"][CELLS] == (listed or "")
        assert "TR_SERVING_REGION" not in plan["env"]
        with monkeypatch.context() as patch:
            for name in [name for name in os.environ if name.upper().startswith("TR_")]:
                patch.delenv(name)
            for name, value in {**plan["env"], "TR_SENTRY_DSN": "https://public@example.com/1"}.items():
                patch.setenv(name, value)
            assert [str(cell) for cell in Settings(_env_file=None).fastpath_cells_to_ask] == asked


@pytest.mark.parametrize("entries", [
    [{"name": CELLS, "value": TWO_CELLS + "|TR_ENVIRONMENT=test"}],
    [{"name": CELLS, "value": TWO_CELLS + "\n"}],
    [{"name": CELLS, "valueFrom": {"secretKeyRef": {"name": "cells", "key": "1"}}}],
    [{"name": CELLS, "value": TWO_CELLS}, {"name": CELLS.lower(), "value": ""}],
], ids=["separator", "line", "secret", "twice"])
def test_the_worker_refuses_a_list_of_cells_that_it_cannot_copy(entries):
    revision = router_revision()
    revision["spec"]["containers"][0]["env"] += entries
    with pytest.raises(ValueError, match=CELLS):
        worker_plan(revision)


def test_the_worker_does_not_copy_step_12_heartbeat_mark_settings():
    """The settle drain worker serves no heartbeats and admits nothing, so it
    must ignore step 12's heartbeat mark settings on the serving router."""
    revision = router_revision()
    revision["spec"]["containers"][0]["env"] += [
        *ALL_ON,
        {"name": "TR_FASTPATH_HEARTBEAT_RULES", "value": "true"},
        {"name": "TR_FASTPATH_MARKED_HEARTBEATS", "value": "true"},
        {"name": "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES", "value": "ws-one"},
        {"name": "TR_FASTPATH_HEARTBEAT_MARK_PERCENT", "value": "10"},
        {"name": "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING", "value": "true"},
        {"name": "TR_FASTPATH_EDGE_SETTLE_MESSAGES", "value": "true"},
    ]
    plan = worker_plan(revision)
    for name in (
        "TR_FASTPATH_HEARTBEAT_RULES",
        "TR_FASTPATH_MARKED_HEARTBEATS",
        "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES",
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT",
        "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING",
        "TR_FASTPATH_EDGE_SETTLE_MESSAGES",
    ):
        assert name not in plan["env"], name
    cfg = Settings(
        _env_file=None,
        sentry_dsn="https://public@example.com/1",
        **{env.removeprefix("TR_").lower(): value for env, value in plan["env"].items()},
    )
    assert not cfg.fastpath_marked_heartbeats and cfg.fastpath_heartbeat_mark_percent == 0


@pytest.mark.parametrize(("given", "expected"), [
    ({}, ("", "0", "0", "0")),
    ({MARK_LIST: "", MARK_PERCENT: "", NOT_STREAMING_PERCENT: "", MESSAGES_PERCENT: ""}, ("", "0", "0", "0")),
    ({MARK_LIST: "ws-one", MARK_PERCENT: "0"}, ("ws-one", "0", "0", "0")),
    ({MARK_LIST: "ws-one,ws.two:3", MARK_PERCENT: "10"}, ("ws-one,ws.two:3", "10", "0", "0")),
    ({MARK_PERCENT: "100"}, ("", "100", "0", "0")),
    ({MARK_PERCENT: "100", NOT_STREAMING_PERCENT: "10"}, ("", "100", "10", "0")),
    ({MARK_PERCENT: "100", NOT_STREAMING_PERCENT.lower(): "100"}, ("", "100", "100", "0")),
    ({MARK_PERCENT: "100", MESSAGES_PERCENT: "10"}, ("", "100", "0", "10")),
    ({MARK_PERCENT: "100", MESSAGES_PERCENT.lower(): "100"}, ("", "100", "0", "100")),
    ({MARK_LIST.lower(): "ws-one"}, ("ws-one", "0", "0", "0")),
])
def test_worker_plan_copies_whose_settles_are_marked(given, expected):
    """And the worker starts with them, with no list of the pilot's: it counts by
    them whose settle was left with Python, and marks nothing."""
    revision = router_revision()
    revision["spec"]["containers"][0]["env"] += [*ALL_ON, *({"name": n, "value": v} for n, v in given.items())]
    plan = worker_plan(revision)
    assert (
        plan["env"][MARK_LIST],
        plan["env"][MARK_PERCENT],
        plan["env"][NOT_STREAMING_PERCENT],
        plan["env"][MESSAGES_PERCENT],
    ) == expected
    cfg = Settings(
        _env_file=None,
        sentry_dsn="https://public@example.com/1",
        **{env.removeprefix("TR_").lower(): value for env, value in plan["env"].items()},
    )
    assert cfg.service_surface == "settle-drain"
    assert cfg.fastpath_settle_mark_workspace_ids == frozenset(filter(None, expected[0].split(",")))
    assert str(cfg.fastpath_settle_mark_percent) == expected[1]
    assert str(cfg.fastpath_not_streaming_percent) == expected[2]
    assert str(cfg.fastpath_messages_percent) == expected[3]
    assert cfg.fastpath_marks_settles_of("ws-one") is ((expected[0], expected[1]) != ("", "0"))


@pytest.mark.parametrize("entries", [
    [{"name": MARK_LIST, "value": "ws-one, ws-two"}],
    [{"name": MARK_LIST, "value": "ws-one|TR_ENVIRONMENT=dev"}],
    [{"name": MARK_LIST, "value": "ws-one,"}],
    [{"name": MARK_LIST, "value": ",".join(f"ws-{n}" for n in range(33))}],
    [{"name": MARK_LIST, "valueFrom": {"secretKeyRef": {"name": "s", "key": "1"}}}],
    [{"name": MARK_LIST, "value": "ws-one"}, {"name": MARK_LIST.lower(), "value": "ws-two"}],
    [{"name": MARK_PERCENT, "value": "101"}],
    [{"name": MARK_PERCENT, "value": "010"}],
    [{"name": MARK_PERCENT, "value": "10%"}],
    [{"name": MARK_PERCENT, "value": "-1"}],
    [{"name": MARK_PERCENT, "value": 10}],
    [{"name": MARK_PERCENT, "valueFrom": {"secretKeyRef": {"name": "s", "key": "1"}}}],
    [{"name": NOT_STREAMING_PERCENT, "value": "101"}],
    [{"name": NOT_STREAMING_PERCENT, "value": "010"}],
    [{"name": NOT_STREAMING_PERCENT, "value": "10"}, {"name": NOT_STREAMING_PERCENT.lower(), "value": "20"}],
    [{"name": NOT_STREAMING_PERCENT, "valueFrom": {"secretKeyRef": {"name": "s", "key": "1"}}}],
    [{"name": MESSAGES_PERCENT, "value": "101"}],
    [{"name": MESSAGES_PERCENT, "value": "010"}],
    [{"name": MESSAGES_PERCENT, "value": "10"}, {"name": MESSAGES_PERCENT.lower(), "value": "20"}],
    [{"name": MESSAGES_PERCENT, "valueFrom": {"secretKeyRef": {"name": "s", "key": "1"}}}],
])
def test_worker_plan_rejects_marks_it_cannot_read(entries):
    revision = router_revision()
    revision["spec"]["containers"][0]["env"] += [*ALL_ON, *entries]
    with pytest.raises(ValueError, match="TR_FASTPATH_(?:SETTLE_MARK|NOT_STREAMING|MESSAGES)"):
        worker_plan(revision)


@pytest.mark.parametrize("name", COPIED_SWITCHES)
def test_worker_plan_copies_the_setting_named_in_any_case(name):
    revision = router_revision()
    revision["spec"]["containers"][0]["env"].append({"name": name.lower(), "value": "true"})
    assert worker_plan(revision)["env"][name] == "true"
    revision["spec"]["containers"][0]["env"].append({"name": name, "value": "false"})
    with pytest.raises(ValueError, match=f"ambiguous plain setting: {name}"):
        worker_plan(revision)


@pytest.mark.parametrize("name", COPIED_SWITCHES)
@pytest.mark.parametrize(
    "entry",
    [
        {"value": "1"},
        {"value": "true|TR_ENVIRONMENT=dev"},
        {"valueFrom": {"secretKeyRef": {"name": "s", "key": "1"}}},
    ],
)
def test_worker_plan_rejects_a_switch_it_cannot_read(name, entry):
    revision = router_revision()
    revision["spec"]["containers"][0]["env"].append({"name": name, **entry})
    with pytest.raises(ValueError, match=name):
        worker_plan(revision)


_RUNNING = {"headSha": "a" * 40, "status": "in_progress", "conclusion": None, "event": "workflow_dispatch", "attempt": 1}
_DONE = {**_RUNNING, "status": "completed", "conclusion": "success"}
_PUSH = {"headSha": "a" * 40, "status": "completed", "conclusion": "success", "event": "push", "attempt": 1}
# The commit's push run, listed last.
PUSH_RUN = {
    "ci": {"conclusion": "failure"},
    "ci_pending": {"status": "in_progress", "conclusion": None},
    "ci_pull_request": {"conclusion": "failure"},
    "ci_rerun_failed": {"conclusion": "failure"},
    "ci_redispatched_green": {"conclusion": "cancelled"},
}
# Runs listed above the push run, newest first. ci_rerun and
# ci_redispatched_green deploy: newest first attempts still running have no
# result yet, and the newest run below them decides.
CI_RERUNS = {
    "ci_rerun": [_RUNNING, _RUNNING],
    "ci_redispatched_green": [_RUNNING, _DONE],
    "ci_rerun_failed": [_RUNNING],
    "ci_rerun_after_failure": [_RUNNING, {**_DONE, "conclusion": "failure"}],
    "ci_retry": [{**_RUNNING, "attempt": 2}],  # hides the result of its first attempt
    "ci_retry_below": [_RUNNING, {**_RUNNING, "attempt": 2}],
    "ci_no_attempt": [{k: v for k, v in _RUNNING.items() if k != "attempt"}],
    "ci_attempt_true": [{**_RUNNING, "attempt": True}],
    "ci_no_status": [{k: v for k, v in _RUNNING.items() if k != "status"}],
    "ci_running_with_conclusion": [{**_RUNNING, "conclusion": "failure"}],
    "ci_running_conclusion_false": [{**_RUNNING, "conclusion": False}],
    "ci_running_no_conclusion": [{k: v for k, v in _RUNNING.items() if k != "conclusion"}],
    "ci_running_other_commit": [{**_RUNNING, "headSha": "b" * 40}],
}
CI_DEPLOYS = {"ci_rerun", "ci_redispatched_green"}



def _ci_gate_passes(listing: list[dict], sha: str = "a" * 40) -> bool:
    """Runs the worker step's own CI check on a listing."""
    script = (ROOT / SCRIPT).read_text()
    code = script[script.index("python3 -c '\nimport json,sys") + len("python3 -c '"):]
    code = code[:code.index("' \"$SOURCE_REVISION\"")]
    stdin, argv = io.StringIO(json.dumps(listing)), ["-c", sha]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("sys.stdin", stdin)
        patch.setattr("sys.argv", argv)
        try:
            exec(compile(code, SCRIPT, "exec"), {})  # noqa: S102 - the repository's own script
        except (AssertionError, KeyError, TypeError, IndexError):
            return False
    return True


def _newest_run_is_green(listing: list[dict], sha: str = "a" * 40) -> bool:
    """The rule before runs still running were passed over: the newest push or
    dispatch run must be this commit's, finished and green."""
    runs = [run for run in listing if run.get("event") in ("push", "workflow_dispatch")]
    return bool(runs) and runs[0].get("headSha") == sha and runs[0].get("status") == "completed" \
        and runs[0].get("conclusion") == "success"


def test_the_ci_check_differs_only_by_passing_over_first_attempts_still_running():
    running = {"headSha": "a" * 40, "status": "in_progress", "conclusion": None, "event": "workflow_dispatch", "attempt": 1}
    set_aside = [
        running, {**running, "event": "push"}, {**running, "conclusion": ""},
        *({**running, "status": status} for status in ("requested", "queued", "pending", "waiting")),
    ]
    rows = [
        *set_aside,
        {**running, "attempt": 2}, {**running, "attempt": True}, {**running, "conclusion": "failure"},
        {**running, "conclusion": False}, {k: v for k, v in running.items() if k != "conclusion"},
        {**running, "headSha": "b" * 40}, {k: v for k, v in running.items() if k != "status"},
        {**running, "status": "completed", "conclusion": "success"},
        {**running, "status": "completed", "conclusion": "failure", "event": "push"},
        {**running, "status": "completed", "conclusion": "cancelled"},
        {**running, "status": "completed", "conclusion": "success", "headSha": "b" * 40},
        {**running, "status": "completed", "conclusion": "success", "event": "pull_request"},
    ]
    def first_attempt_running(run: dict) -> bool:
        # By identity: attempt True equals 1, and False equals 0, in Python.
        return any(run is row for row in set_aside)
    for size in range(4):
        for listing in itertools.product(rows, repeat=size):
            runs = [run for run in listing if run.get("event") in ("push", "workflow_dispatch")]
            rest = list(itertools.dropwhile(first_attempt_running, runs))
            # Exactly the old rule, applied once the newest first attempts
            # still running are set aside; with none, exactly the old rule.
            assert _ci_gate_passes(list(listing)) == _newest_run_is_green(rest), listing
            if not runs or not first_attempt_running(runs[0]):
                assert _ci_gate_passes(list(listing)) == _newest_run_is_green(list(listing)), listing


@pytest.mark.parametrize("hotfix", [None, "false", "true"])
@pytest.mark.parametrize("failure,network,subnet", [
    ("", None, None), ("", "worker-network", "worker-subnet"), ("", "", ""),
    *((failure, None, None) for failure in ("ci", "ci_pending", "ci_pull_request", *CI_RERUNS, "bake", "mutex", "held", "public", "enabled_worker", "idle", "missing_mutex", "wrong_cloud", "held_region", "other_region", "lost_value", "lost_bool")),
])
def test_deploy_executes_gates_and_worker_only_commands(tmp_path, monkeypatch, failure, network, subnet, hotfix):
    harness = DeployScriptHarness(tmp_path)
    for relative in [SCRIPT, "scripts/deploy/settle_drain_config.py"]:
        harness.write_script(relative, (ROOT / relative).read_text())
    # Existing coordinator/gate internals have their own execution tests. Here
    # test that this new caller invokes them and propagates refusal.
    harness.write_script("scripts/deploy/deploy_mutex.sh",
                         'deploy_mutex_assert() { gcloud worker-test-mutex; }\n')
    harness.write_script("scripts/deploy/cloud_bake_gate.sh",
                         'cloud_bake_gate() { gcloud worker-test-bake "$1"; }\n')
    router = router_revision()
    plan_config = (ROOT / "scripts/deploy/settle_drain_config.py").read_text()
    if failure == "idle":
        enabled = '"TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED": "true"'
        assert plan_config.count(enabled) == 1
        plan_config = plan_config.replace(enabled, '"TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED": "false"')
        harness.write_script("scripts/deploy/settle_drain_config.py", plan_config)
    namespace = {}
    exec(compile(plan_config, "settle_drain_config.py", "exec"), namespace)  # noqa: S102 - repository config
    plan = namespace["worker_plan"](router)
    # As Cloud Run describes the revision: a plain entry that is empty has no
    # "value" member (the marks' workspaces, while nobody is marked).
    assert plan["env"]["TR_FASTPATH_SETTLE_MARK_WORKSPACES"] == ""
    lost = {"lost_value": "TR_RELEASE", "lost_bool": "TR_FASTPATH_MARKED_SETTLES"}.get(failure)
    actual = {"spec": {"serviceAccountName": plan["service_account"], "containers": [
        {"image": plan["image"], "env": [{"name": k, **({"value": v} if v and k != lost else {})}
                                         for k, v in plan["env"].items()] +
         [{"name": k, "valueFrom": {"secretKeyRef": v}} for k, v in plan["secrets"].items()]}]}}
    assert {"name": "TR_FASTPATH_SETTLE_MARK_WORKSPACES"} in actual["spec"]["containers"][0]["env"]
    def service(name):
        return json.dumps({"status": {"traffic": [{"percent": 100, "revisionName": name}]}})
    responses = (
        (r"run services describe trusted-router .*--format=json", service("trusted-router-active")),
        (r"run revisions describe trusted-router-active ", json.dumps(router)),
        (r"run services describe trusted-router-settle-drain ", service("drain-active")),
        (r"run revisions describe drain-active ", json.dumps(actual)),
        (r"run services list ", json.dumps([{"metadata": {"name": "trusted-router-settle-drain"}}]) if failure == "enabled_worker" else "[]"),
        # ci_pull_request: the newest run for the commit is a green pull_request
        # run, and the push run below it failed; only the push run counts.
        (r"gh run list ", json.dumps(
            ([{"headSha": "a" * 40, "status": "completed", "conclusion": "success", "event": "pull_request"}]
             if failure == "ci_pull_request" else [])
            + CI_RERUNS.get(failure, [])
            + [{**_PUSH, **PUSH_RUN.get(failure, {})}])),
        (r"run services get-iam-policy ", json.dumps({"bindings": [{"members": ["allUsers"]}]}) if failure == "public" else "{}"),
    )
    failures = (f"worker-test-{failure}",) if failure in {"bake", "mutex"} else ()
    monkeypatch.setitem(SCRIPT_FIXTURES, SCRIPT, ScriptFixture(responses=responses, failures=failures))
    network_env = {} if network is None else {
        "TR_CLOUD_RUN_NETWORK": network, "TR_CLOUD_RUN_SUBNET": subnet,
    }
    run = harness.run(SCRIPT, extra_env={**network_env,
        **({"TR_SETTLE_DRAIN_HOTFIX": hotfix} if hotfix is not None else {}),
        "TR_DEPLOY_MUTEX_OPERATION": "" if failure == "missing_mutex" else "a" * 32,
        "TR_DEPLOY_MUTEX_CLOUD": "aws" if failure == "wrong_cloud" else "gcp",
        "TR_DEPLOY_HOLD_REGIONS": {"held": "all", "held_region": " us-east4, us-central1 ",
                                 "other_region": "us-east4"}.get(failure, "")})
    deploys = [c for c in run.calls if c[3:5] == ["run", "deploy"]]
    if failure in {"held", "held_region"}:
        assert run.returncode == 0, summarise(run)
        assert "held: settle-drain worker not deployed" in run.stdout
        assert not run.calls, summarise(run)
        return
    if failure in {"bake", "mutex", "public", "missing_mutex", "wrong_cloud", "lost_value", "lost_bool"} or (
        failure in {"ci", "ci_pending", "ci_pull_request", *CI_RERUNS} - CI_DEPLOYS and hotfix != "true"
    ):
        assert run.returncode != 0, summarise(run)
        # What is checked of the worker after it is deployed fails the deploy:
        # a setting that came back empty where the plan has a value, too.
        assert len(deploys) == (1 if failure in {"public", "lost_value", "lost_bool"} else 0)
        if failure in {"missing_mutex", "wrong_cloud"}:
            assert not run.calls, summarise(run)
        return
    assert run.returncode == 0, summarise(run)
    ci_calls = [c for c in run.calls if c[:3] == ["gh", "run", "list"]]
    warning = "::warning::HOTFIX MODE — skipping the CI-green gate."
    if hotfix == "true":
        assert not ci_calls
        assert warning in run.stdout
    else:
        assert len(ci_calls) == 1
        assert ci_calls[0][ci_calls[0].index("--commit") + 1] == "a" * 40
        assert ci_calls[0][ci_calls[0].index("--limit") + 1] == "50"
        assert set(ci_calls[0][ci_calls[0].index("--json") + 1].split(",")) == {
            "headSha", "status", "conclusion", "event", "attempt"}
        assert warning not in run.stdout
    [call] = deploys
    assert call[5] == "trusted-router-settle-drain"
    assert plan["env"]["TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED"] == ("false" if failure == "idle" else "true")
    assert router == router_revision()
    assert "--no-traffic" not in call
    for flag, value in [("--region", "us-central1"), ("--min", "1"), ("--max", "1"),
        ("--min-instances", "1"), ("--max-instances", "1"), ("--ingress", "internal"),
        ("--image", plan["image"]), ("--service-account", plan["service_account"]),
        ("--network", network or "default"), ("--subnet", subnet or "default"),
        ("--network-tags", "tr-fastpath-client"), ("--vpc-egress", "private-ranges-only")]:
        assert call[call.index(flag) + 1] == value
    assert {"--no-cpu-throttling", "--no-allow-unauthenticated", "--set-secrets"} <= set(call)
    assert "--allow-unauthenticated" not in call and "--clear-secrets" not in call
    assert call[call.index("--set-secrets") + 1] == "TR_SENTRY_DSN=trustedrouter-sentry-dsn:latest"
    assert json.loads(json.dumps(plan["env"])) == dict(
        item.split("=", 1) for item in call[call.index("--set-env-vars") + 1].removeprefix("^|^").split("|"))
    assert any("worker-test-bake" in c for c in run.calls[:run.calls.index(call)])
    assert sum("worker-test-mutex" in c for c in run.calls[:run.calls.index(call)]) == 2
    assert not any("scheduler" in c or "update-traffic" in c for c in run.calls)


@pytest.mark.skipif(shutil.which("jq") is None or shutil.which("bash") is None, reason="the step needs bash and jq")
@pytest.mark.parametrize("hold", ["all", "us-central1"])
def test_held_worker_and_healthy_parent_release_reservation(tmp_path, hold):
    harness = DeployScriptHarness(tmp_path)
    harness.write_script(SCRIPT, (ROOT / SCRIPT).read_text())
    run = harness.run(SCRIPT, extra_env={"TR_DEPLOY_HOLD_REGIONS": hold})
    assert run.returncode == 0, summarise(run)
    assert not run.calls, summarise(run)
    assert "held: settle-drain worker not deployed" in run.stdout
    worker_result = "success" if run.returncode == 0 else "failure"
    assert _finalize_outcome(_needs(**{
        "settle-drain-worker": {"result": worker_result, "outputs": {}},
    })) == ("success", 0)
