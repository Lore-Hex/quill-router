"""Proof by EXECUTION that a bring-up script runs the completeness gate.

This file replaces a regex. The regex asked whether the string
``verify_cloud_complete.sh <cloud>`` appeared in a script's last N lines, and
three independent reviews killed it for the same reason: a heredoc body, a
printed instruction and a commented-out line all satisfy it. That is verbatim
the bug the whole change exists to prevent — printing the step counted as doing
the step — reproduced inside the check written to end it.

So every bound script is RUN, in ``tests/deploy_script_harness.py``'s stub-PATH
harness — isolation by NAME rather than a sandbox, which that module's own
header spells out — and two things are asserted about what it did:

  1. it CALLED the gate, for its own cloud;
  2. when the gate FAILS, it exits non-zero.

Both are properties of the process, not of the text. A printed instruction
fails (1). A call whose status is swallowed — ``verify ... || true``, a call
inside ``if`` with an empty else, a call followed by ``exit 0`` — fails (2).

A third assertion covers what "must be in the last N lines" was really reaching
for: no cloud CLI runs AFTER the gate answered, except cleanup a fixture names.
A gate that passes and is then followed by more provisioning checked a cloud
that did not exist yet.

WHAT IS NOT PROVEN HERE, SAID PLAINLY
-------------------------------------
``scripts/deploy/aws_eu_clickhouse_drain_install.sh`` is recorded as
``NOT_PROVEN`` and this file does not run it. Its reason lives next to it in
``ROLLOUT_REGISTRY``; the short version is that its middle ships a payload over
SSM and reads the drain's own journal back, so a stub that answers
``Status=Success`` to everything would be the harness asserting its own answer.
:func:`test_unproven_scripts_are_declared_and_not_silently_skipped` fails if
that list ever grows without a reason, or if the docs stop saying so.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

import trusted_router.cloud_rollout_completeness as crc
from tests.patience import HANG
from trusted_router.config import Settings

from .deploy_script_harness import (
    _SYNTHETIC_COMBINED_JOB_JSON,
    DEPLOY_ADDRESS_SECRETS,
    SCRIPT_FIXTURES,
    SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON,
    DeployScriptHarness,
    HarnessRun,
    ScriptFixture,
    live_schedule_targets,
    summarise,
)

ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which("git") or "/usr/bin/git"

PROVEN = crc.scripts_proven_by_execution()
UNPROVEN = crc.scripts_not_proven()
ROUTER_REGIONS = ("europe-west4", "us-central1", "us-east4", "southamerica-east1")


def _without_router_execution_environment(call: list[str]) -> list[str]:
    flags = [arg for arg in call if arg.startswith("--execution-environment")]
    assert flags == ["--execution-environment"], call
    assert call[-2:] == ["--execution-environment", "gen2"], call
    return call[:-2]


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> DeployScriptHarness:
    """One mirrored checkout and one stub PATH for the whole module."""
    return DeployScriptHarness(tmp_path_factory.mktemp("deploy-harness"))


@pytest.mark.parametrize(
    ("script", "args", "extra_env", "service"),
    [
        ("rollout.sh", (), {"TR_DEPLOY_NO_TRAFFIC": staged}, "trusted-router")
        for staged in ("0", "1")
    ] + [
        ("public_surface.sh", ("routed",), {}, "trusted-router-public")
    ] + [
        ("internal_surface.sh", (stage,), {}, "trusted-router-internal")
        for stage in ("companion", "routed")
    ],
)
def test_every_router_deploy_sets_http_liveness_and_gen2(
    harness: DeployScriptHarness,
    script: str,
    args: tuple[str, ...],
    extra_env: dict[str, str],
    service: str,
) -> None:
    regions = set(ROUTER_REGIONS)
    env = {
        **extra_env,
        "TR_DEPLOY_TARGET_REGIONS": ",".join(sorted(regions)),
        "TR_PUBLIC_REGIONS": ",".join(sorted(regions)),
        "TR_INTERNAL_REGIONS": ",".join(sorted(regions)),
    }
    run = harness.run(f"scripts/deploy/{script}", args=args, extra_env=env)
    assert run.returncode == 0, summarise(run)
    deploys = _gcloud_calls(run, "run", "deploy")
    assert len(deploys) == len(regions)
    assert {call[call.index("--region") + 1] for call in deploys} == regions
    for deploy in deploys:
        assert deploy[deploy.index("deploy") + 1] == service
        assert deploy.count("--liveness-probe") == 1
        assert deploy[deploy.index("--liveness-probe") + 1] == (
            "httpGet.path=/health,httpGet.port=8080,initialDelaySeconds=0,"
            "periodSeconds=10,timeoutSeconds=9,failureThreshold=6"
        )
        # The fast path nodes' internal port is for the tagged services, the public
        # one not among them (infra/fastpath_door_firewall.tf).
        tags = [deploy[i + 1] for i, arg in enumerate(deploy) if arg.startswith("--network-tags")]
        assert tags == ([] if script == "public_surface.sh" else ["tr-fastpath-client"])
        # Preserve Cloud Run's existing TCP startup probe and cold-start budget.
        assert not any(arg.startswith("--startup-probe") for arg in deploy)

    # With the execution-environment policy disabled, every other argument must be
    # identical, including CPU, memory, VPC, probes, env, secrets and traffic.
    lib = harness.mirror / "scripts/deploy/_lib.sh"
    original = lib.read_text()
    try:
        lib.write_text(original + '\ngc_router_revision() { gc "$@"; }\n')
        baseline = harness.run(f"scripts/deploy/{script}", args=args, extra_env=env)
    finally:
        lib.write_text(original)
    assert baseline.returncode == 0, summarise(baseline)
    assert sorted(
        _without_router_execution_environment(call)
        for call in deploys
    ) == sorted(_gcloud_calls(baseline, "run", "deploy"))


@pytest.mark.parametrize("inherited_probe", [None, {
    "httpGet": {"path": "/ready", "port": 8080},
    "periodSeconds": 10, "timeoutSeconds": 2, "failureThreshold": 4,
}], ids=["absent", "different"])
@pytest.mark.parametrize("action", ["enable", "disable"])
def test_signup_redeploy_replaces_absent_or_different_liveness(
    tmp_path: Path, inherited_probe: dict[str, object] | None, action: str,
) -> None:
    from .test_signup_operator_script import _run, _write_harness

    script, env_file = _write_harness(
        tmp_path, inherited_probe=inherited_probe, regions=",".join(ROUTER_REGIONS),
    )
    run = _run(script, env_file, action)
    assert run.returncode == 0, run.stderr
    calls = (tmp_path / "gcloud.log").read_text().splitlines()
    updates = [call for call in calls if call.startswith("run services update ")]
    assert len(updates) == len(ROUTER_REGIONS)
    assert {arg for update in updates for arg in update.split() if arg.startswith("--region=")} == {
        f"--region={region}" for region in ROUTER_REGIONS
    }
    for update in updates:
        assert update.count("--liveness-probe ") == 1
        assert (
            "--liveness-probe httpGet.path=/health,httpGet.port=8080,initialDelaySeconds=0,"
            "periodSeconds=10,timeoutSeconds=9,failureThreshold=6"
        ) in update
        assert "--startup-probe" not in update
        assert "--no-traffic" in update
        argv = update.split()
        region = next(arg.removeprefix("--region=") for arg in argv if arg.startswith("--region="))
        suffix = next(arg for arg in argv if arg.startswith("--revision-suffix="))
        assert _without_router_execution_environment(argv) == [
            "run", "services", "update", "trusted-router", f"--region={region}",
            "--liveness-probe",
            "httpGet.path=/health,httpGet.port=8080,initialDelaySeconds=0,"
            "periodSeconds=10,timeoutSeconds=9,failureThreshold=6",
            f"--update-env-vars=TR_NEW_SIGNUPS_ENABLED={'true' if action == 'enable' else 'false'}",
            suffix, "--no-traffic", "--format=value(status.latestCreatedRevisionName)", "--quiet",
        ]
    for region in ROUTER_REGIONS:
        state = tmp_path / "state" / region
        assert json.loads((state / "probe").read_text()) == {
            "httpGet": {"path": "/health", "port": 8080}, "initialDelaySeconds": 0,
            "periodSeconds": 10, "timeoutSeconds": 9, "failureThreshold": 6,
        }
        assert (state / "serving").read_text().strip().startswith("trusted-router-signup-")


@pytest.mark.parametrize("backend", ["clickhouse", "postgres"])
def test_ecs_record_reads_resolve_only_paris_reader_metadata(
    harness: DeployScriptHarness, backend: str,
) -> None:
    run = harness.run("scripts/deploy/aws_ecs_control_plane.sh", extra_env={"TR_RECORD_READ_BACKEND_EU_WEST_3": backend})
    assert run.returncode == 0, summarise(run)
    lookups = [call for call in run.calls if call[:2] == ["aws", "secretsmanager"]]
    assert lookups == ([] if backend == "postgres" else [[
        "aws", "secretsmanager", "describe-secret", "--region", "eu-west-3",
        "--secret-id", "quill/tr-eu-clickhouse-read-password", "--query", "ARN", "--output", "text",
    ]])
    assert not any(call[:3] == ["aws", "secretsmanager", "get-secret-value"] for call in run.calls)
    assert run.gate_ran_for("aws")


def _settings_from_containerapp_mutation(call: list[str]) -> Settings:
    if "--set-env-vars" in call:
        start = call.index("--set-env-vars") + 1
        end = call.index("--remove-env-vars")
    else:
        start = call.index("--env-vars") + 1
        end = call.index("--target-port")
    raw_env = {
        argument.partition("=")[0]: argument.partition("=")[2]
        for argument in call[start:end]
        if argument.startswith("TR_") and "=" in argument
    }
    kwargs: dict[str, Any] = {env_name.removeprefix("TR_").lower(): value for env_name, value in raw_env.items()}
    # Container Apps resolves these references before starting the process.
    kwargs["attribution_cookie_secret"] = "a" * 64
    kwargs["postgres_dsn"] = "postgresql://canary.invalid/trustedrouter"
    return Settings(**kwargs)


def _cloud_run_job_env(call: list[str]) -> dict[str, str]:
    serialized = call[call.index("--set-env-vars") + 1]
    assert serialized.startswith("^|^")
    return {
        assignment.partition("=")[0]: assignment.partition("=")[2]
        for assignment in serialized.removeprefix("^|^").split("|")
    }


def _settings_kwargs_from_cloud_run_job(call: list[str]) -> dict[str, Any]:
    # Settings validates/coerces serialized environment values at runtime.
    kwargs: dict[str, Any] = {
        name.removeprefix("TR_").lower(): value
        for name, value in _cloud_run_job_env(call).items()
        if name.startswith("TR_")
    }
    secret_flag = next(flag for flag in ("--update-secrets", "--set-secrets") if flag in call)
    for binding in call[call.index(secret_flag) + 1].split(","):
        name, separator, reference = binding.partition("=")
        if not separator or not name.startswith("TR_"):
            continue
        secret_name = reference.partition(":")[0]
        kwargs[name.removeprefix("TR_").lower()] = f"harness-{secret_name}"
    return kwargs


_TYPED_COUNTERS = "scripts/deploy/migrate_typed_counters.sh"
# Every tr_reservation index the migration creates and then waits on. The value
# is the exact DDL the script must apply when the index is missing.
_RESERVATION_INDEXES = {
    "tr_reservation_by_authorization": (
        "CREATE NULL_FILTERED INDEX tr_reservation_by_authorization "
        "ON tr_reservation (authorization_id)"
    ),
    "tr_reservation_by_terminal": (
        "CREATE NULL_FILTERED INDEX tr_reservation_by_terminal "
        "ON tr_reservation (settled, terminal_at) "
        "STORING (hold_usage_type, actual_micro, credit_reserved_micro)"
    ),
}
_TYPED_COUNTERS_GCLOUD_STUB_TEMPLATE = r"""#!/usr/bin/env bash
record=gcloud
for argument in "$@"; do
  recorded="${argument//$'\n'/\\n}"
  recorded="${recorded//$'\t'/\\t}"
  record="$record"$'\t'"$recorded"
done
printf '%s\n' "$record" >> "$HARNESS_ARGV_LOG"

state=$(cat "$HARNESS_INDEX_STATE")
case "$*" in
  *"spanner databases ddl update"*)
    if [[ "$*" == *"CREATE NULL_FILTERED INDEX __INDEX__"* ]]; then
      [ "$state" = MISSING ] || exit 1
      printf 'WRITE_ONLY\n' > "$HARNESS_INDEX_STATE"
    fi
    ;;
  *"SELECT COUNT(*) FROM INFORMATION_SCHEMA.INDEXES"*"index_name='__INDEX__'"*)
    if [ "$state" = MISSING ]; then echo 0; else echo 1; fi
    ;;
  *"SELECT INDEX_STATE"*"index_name='__INDEX__'"*)
    polls=0
    [ ! -f "$HARNESS_INDEX_STATE.polls" ] || polls=$(cat "$HARNESS_INDEX_STATE.polls")
    if [ "$state" = WRITE_ONLY ] && [ "$polls" -ge 2 ] && \
       [ "$HARNESS_FINISH_BACKFILL" = true ]; then
      state=READ_WRITE
      printf '%s\n' "$state" > "$HARNESS_INDEX_STATE"
    fi
    printf '%s\n' "$((polls + 1))" > "$HARNESS_INDEX_STATE.polls"
    printf 'index-state\t%s\n' "$state" >> "$HARNESS_ARGV_LOG"
    [ "$state" = MISSING ] || printf '%s\n' "$state"
    ;;
  *"SELECT INDEX_STATE"*) echo READ_WRITE ;;
  *"SELECT SPANNER_STATE"*) echo COMMITTED ;;
  *"SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS"*"table_name='tr_reservation' AND column_name='terminal_at'"*)
    if [ "${HARNESS_TERMINAL_AT_MISSING:-false}" = true ]; then echo 0; else echo 1; fi
    ;;
  *"SELECT COUNT(*) FROM INFORMATION_SCHEMA."*) echo 1 ;;
  *) exit 1 ;;
esac
"""


def _typed_counters_gcloud_stub(index: str) -> str:
    # Other schema objects exist unless explicitly marked missing, and every
    # other index is already read-write.
    return _TYPED_COUNTERS_GCLOUD_STUB_TEMPLATE.replace("__INDEX__", index)


@pytest.mark.parametrize("index", sorted(_RESERVATION_INDEXES))
@pytest.mark.parametrize(
    ("initial_state", "finish_backfill"),
    [
        pytest.param("MISSING", True, id="fresh-index"),
        pytest.param("WRITE_ONLY", True, id="resume-backfill"),
        pytest.param("READ_WRITE", True, id="already-ready"),
        pytest.param("WRITE_ONLY", False, id="unfinished-backfill"),
    ],
)
def test_typed_counters_reservation_index(
    tmp_path: Path, index: str, initial_state: str, finish_backfill: bool
) -> None:
    # Other schema objects already exist. Only this index's presence/readiness
    # varies; creating it starts a backfill, not an immediately usable index.
    isolated = DeployScriptHarness(tmp_path / "typed-counters")
    gcloud = isolated.bin / "gcloud"
    gcloud.write_text(_typed_counters_gcloud_stub(index))
    state_file = tmp_path / "index-state"
    state_file.write_text(initial_state + "\n")

    run = isolated.run(
        _TYPED_COUNTERS,
        extra_env={
            "SPANNER_INSTANCE_ID": "harness-instance",
            "SPANNER_DATABASE_ID": "harness-database",
            "GCP_PROJECT_ID": "harness-project",
            "HARNESS_INDEX_STATE": str(state_file),
            "HARNESS_FINISH_BACKFILL": str(finish_backfill).lower(),
        },
    )

    ddl_calls = [
        call for call in run.calls
        if call[:5] == ["gcloud", "spanner", "databases", "ddl", "update"]
    ]
    if initial_state == "MISSING":
        assert len(ddl_calls) == 1, summarise(run)
        ddl = next(arg.removeprefix("--ddl=") for arg in ddl_calls[0] if arg.startswith("--ddl="))
        assert " ".join(ddl.replace("\\n", " ").split()) == _RESERVATION_INDEXES[index]
        assert run.calls.index(ddl_calls[0]) < run.calls.index(["index-state", "WRITE_ONLY"])
    else:
        assert ddl_calls == [], summarise(run)

    states = [call[1] for call in run.calls if call[0] == "index-state"]
    sleeps = [call for call in run.calls if call[0] == "sleep"]
    if not finish_backfill:
        assert states and set(states) == {"WRITE_ONLY"}, summarise(run)
        assert run.returncode != 0, summarise(run)
        assert f"timed out waiting for {index}" in run.stdout
        assert f"{index} is read-write" not in run.stdout
        assert "[migrate_typed_counters] done" not in run.stdout
        return

    assert run.returncode == 0, summarise(run)
    expected_states = ["READ_WRITE"] if initial_state == "READ_WRITE" else [
        "WRITE_ONLY", "WRITE_ONLY", "READ_WRITE"
    ]
    assert states == expected_states, summarise(run)
    assert sleeps == [["sleep", "5"]] * (len(expected_states) - 1)
    ready = run.stdout.index(f"{index} is read-write")
    done = run.stdout.index("[migrate_typed_counters] done")
    assert ready < done
    if initial_state != "READ_WRITE":
        waiting = run.stdout.index(f"waiting for {index} backfill (state=WRITE_ONLY)")
        assert waiting < ready
    assert state_file.read_text().strip() == "READ_WRITE"


def test_typed_counters_adds_terminal_at_before_index(tmp_path: Path) -> None:
    # A reservation table predating the retention migration lacks terminal_at.
    isolated = DeployScriptHarness(tmp_path / "typed-counters")
    (isolated.bin / "gcloud").write_text(
        _typed_counters_gcloud_stub("tr_reservation_by_terminal")
    )
    state_file = tmp_path / "index-state"
    state_file.write_text("MISSING\n")
    run = isolated.run(
        _TYPED_COUNTERS,
        extra_env={
            "SPANNER_INSTANCE_ID": "harness-instance",
            "SPANNER_DATABASE_ID": "harness-database",
            "GCP_PROJECT_ID": "harness-project",
            "HARNESS_INDEX_STATE": str(state_file),
            "HARNESS_FINISH_BACKFILL": "true",
            "HARNESS_TERMINAL_AT_MISSING": "true",
        },
    )

    assert run.returncode == 0, summarise(run)
    assert "tr_reservation exists, skip" in run.stdout
    ddl = [
        " ".join(arg.removeprefix("--ddl=").replace("\\n", " ").split())
        for call in run.calls
        if call[:5] == ["gcloud", "spanner", "databases", "ddl", "update"]
        for arg in call
        if arg.startswith("--ddl=")
    ]
    assert ddl == [
        "ALTER TABLE tr_reservation ADD COLUMN terminal_at TIMESTAMP",
        _RESERVATION_INDEXES["tr_reservation_by_terminal"],
    ], summarise(run)


def _gcloud_calls(run: HarnessRun, *command: str) -> list[list[str]]:
    return [
        call
        for call in run.calls
        if call[0] == "gcloud" and call[3 : 3 + len(command)] == list(command)
    ]


_RAMP_SECONDARIES = "scripts/deploy/ramp_secondaries.sh"


def _run_secondary_ramp(
    tmp_path: Path,
    *,
    traffic: str,
    holds: str = "",
    overrides: dict[str, str] | None = None,
    billing_fails_in: str = "",
) -> HarnessRun:
    isolated = DeployScriptHarness(tmp_path / "secondary-ramp")
    isolated.write_script(
        "scripts/deploy/watchdog.py",
        """#!/usr/bin/env python3
import json
import os
import pathlib
import sys

with open(os.environ["HARNESS_ARGV_LOG"], "a", encoding="utf-8") as log:
    log.write("watchdog.py\\t" + "\\t".join(sys.argv[1:]) + "\\n")
if "--baseline-output" in sys.argv:
    output = pathlib.Path(sys.argv[sys.argv.index("--baseline-output") + 1])
    output.write_text(json.dumps({"harness": "up"}) + "\\n")
""",
    )
    # Append each invocation of the billing gate with one printf; separate
    # name/newline writes can merge into one record in the shared log.
    isolated.write_script(
        "scripts/deploy/assert_no_billing_5xx.sh",
        "#!/usr/bin/env bash\n"
        "record='assert_no_billing_5xx.sh'\n"
        "for argument in \"$@\"; do "
        "printf -v record '%s\\t%s' \"$record\" \"$argument\"; done\n"
        "printf '%s\\n' \"$record\" >>\"$HARNESS_ARGV_LOG\"\n"
        + (f'[ "$1" != {billing_fails_in!r} ]\n' if billing_fails_in else ""),
    )

    env = {
        "PREV_EU": "trusted-router-01300-euold",
        "PREV_US_EAST4": "trusted-router-01300-useold",
        "PREV_SOUTHAMERICA_EAST1": "trusted-router-01300-saold",
        "NEW_EU": "trusted-router-01302-eunew",
        "NEW_US_EAST4": "trusted-router-01302-usenew",
        "NEW_SOUTHAMERICA_EAST1": "trusted-router-01302-sanew",
        "TR_DEPLOY_HOLD_REGIONS": holds,
        "TR_DEPLOY_MUTEX_OPERATION": "harness-secondary-operation",
        "TR_DEPLOY_MUTEX_GENERATION": "1",
        "HARNESS_CLOUD_RUN_TRAFFIC": traffic,
        **(overrides or {}),
    }
    return isolated.run(_RAMP_SECONDARIES, extra_env=env, timeout=HANG)


def _regional_traffic_updates(run: HarnessRun, region: str) -> list[str]:
    updates: list[str] = []
    for call in run.calls:
        if call[:5] != [
            "gcloud",
            "run",
            "services",
            "update-traffic",
            "trusted-router",
        ]:
            continue
        if f"--region={region}" not in call:
            continue
        updates.extend(
            argument.removeprefix("--to-revisions=")
            for argument in call
            if argument.startswith("--to-revisions=")
        )
    return updates


def _regional_update_traffic_calls(run: HarnessRun, region: str) -> list[list[str]]:
    return [
        call
        for call in run.calls
        if call[:5]
        == ["gcloud", "run", "services", "update-traffic", "trusted-router"]
        and f"--region={region}" in call
    ]


def _default_secondary_traffic() -> str:
    return (
        "europe-west4=trusted-router-01300-euold:100;"
        "us-east4=trusted-router-01300-useold:100;"
        "southamerica-east1=trusted-router-01300-saold:100"
    )


_OPERATOR_NAMED = "trusted-router-turnstile-enforce-20261203210646"


def _operator_named_eu_traffic() -> str:
    return (
        f"europe-west4={_OPERATOR_NAMED}:100;"
        "us-east4=trusted-router-01300-useold:100;"
        "southamerica-east1=trusted-router-01300-saold:100"
    )


def test_secondary_ramp_orders_an_operator_named_serving_revision_by_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2026-12-03: a hand flip served trusted-router-turnstile-enforce-<ts>,
    # whose name has no ordinal, and the ramp refused. Cloud Run's generation
    # label orders it: 1301 is older than the 01302 candidate.
    fixture = SCRIPT_FIXTURES[_RAMP_SECONDARIES]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        _RAMP_SECONDARIES,
        replace(
            fixture,
            responses=(
                (
                    rf"run revisions describe {_OPERATOR_NAMED} .*--region=europe-west4"
                    r".*configurationGeneration",
                    "1301",
                ),
                *fixture.responses,
            ),
        ),
    )

    run = _run_secondary_ramp(
        tmp_path,
        traffic=_operator_named_eu_traffic(),
        overrides={"PREV_EU": _OPERATOR_NAMED},
    )

    assert run.returncode == 0, summarise(run)
    assert _regional_traffic_updates(run, "europe-west4") == [
        f"trusted-router-01302-eunew=10,{_OPERATOR_NAMED}=90",
        f"trusted-router-01302-eunew=50,{_OPERATOR_NAMED}=50",
        "trusted-router-01302-eunew=100",
    ]


def test_secondary_ramp_refuses_a_revision_whose_order_cannot_be_read(
    tmp_path: Path,
) -> None:
    # No generation label answer: order unknown, so that region is refused
    # with traffic untouched (never guessed).
    run = _run_secondary_ramp(
        tmp_path,
        traffic=_operator_named_eu_traffic(),
        overrides={"PREV_EU": _OPERATOR_NAMED},
    )

    assert "cannot parse Cloud Run revision ordinal from " + _OPERATOR_NAMED in run.stdout + run.stderr
    assert _regional_update_traffic_calls(run, "europe-west4") == []


def test_secondary_operator_named_intervention_is_held_without_reading_order(
    tmp_path: Path,
) -> None:
    # A revision the deploy did not expect is a hold, which needs no order:
    # an unreadable generation label must not turn it into a refusal.
    run = _run_secondary_ramp(tmp_path, traffic=_operator_named_eu_traffic())

    assert run.returncode == 0, summarise(run)
    assert "held=europe-west4" in run.stdout
    assert "cannot parse Cloud Run revision ordinal" not in run.stdout + run.stderr
    assert _regional_update_traffic_calls(run, "europe-west4") == []


def test_secondary_rollback_to_an_operator_named_baseline_needs_no_fresh_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The billing gate fails after the ramp: rolling back to the ramp-time
    # baseline must not hinge on a second label lookup succeeding.
    fixture = SCRIPT_FIXTURES[_RAMP_SECONDARIES]
    label = (
        rf"run revisions describe {_OPERATOR_NAMED} .*--region=europe-west4"
        r".*configurationGeneration"
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        _RAMP_SECONDARIES,
        replace(fixture, responses=((label, "1301"), *fixture.responses)),
    )

    run = _run_secondary_ramp(
        tmp_path,
        traffic=_operator_named_eu_traffic(),
        holds="us-east4,southamerica-east1",
        overrides={"PREV_EU": _OPERATOR_NAMED},
        billing_fails_in="europe-west4",
    )

    assert run.returncode != 0
    assert _regional_traffic_updates(run, "europe-west4")[-1] == f"{_OPERATOR_NAMED}=100"
    lookups = [
        call
        for call in run.calls
        if call[:4] == ["gcloud", "run", "revisions", "describe"]
        and _OPERATOR_NAMED in call
        and any("configurationGeneration" in argument for argument in call)
    ]
    assert len(lookups) == 1


def test_secondary_hold_never_updates_held_region_while_siblings_ramp(
    tmp_path: Path,
) -> None:
    run = _run_secondary_ramp(
        tmp_path,
        traffic=_default_secondary_traffic(),
        holds="europe-west4",
    )

    assert run.returncode == 0, summarise(run)
    assert _regional_update_traffic_calls(run, "europe-west4") == []
    assert _regional_traffic_updates(run, "us-east4") == [
        "trusted-router-01302-usenew=10,trusted-router-01300-useold=90",
        "trusted-router-01302-usenew=50,trusted-router-01300-useold=50",
        "trusted-router-01302-usenew=100",
    ]
    assert _regional_traffic_updates(run, "southamerica-east1") == [
        "trusted-router-01302-sanew=10,trusted-router-01300-saold=90",
        "trusted-router-01302-sanew=50,trusted-router-01300-saold=50",
        "trusted-router-01302-sanew=100",
    ]


def test_secondary_ramp_never_routes_to_job_start_snapshot_after_pin(
    tmp_path: Path,
) -> None:
    traffic = (
        "europe-west4=trusted-router-01302-eunew:100;"
        "us-east4=trusted-router-01301-usehot:100;"
        "southamerica-east1=trusted-router-01301-sahot:100"
    )
    run = _run_secondary_ramp(
        tmp_path,
        traffic=traffic,
        overrides={
            "PREV_US_EAST4": "trusted-router-01301-usehot",
            "PREV_SOUTHAMERICA_EAST1": "trusted-router-01301-sahot",
        },
    )

    assert run.returncode == 0, summarise(run)
    all_updates = [
        assignment
        for region in ("europe-west4", "us-east4", "southamerica-east1")
        for assignment in _regional_traffic_updates(run, region)
    ]
    assert not any("trusted-router-01300-euold" in update for update in all_updates)
    assert _regional_update_traffic_calls(run, "europe-west4") == []
    assert _regional_traffic_updates(run, "us-east4") == [
        "trusted-router-01302-usenew=10,trusted-router-01301-usehot=90",
        "trusted-router-01302-usenew=50,trusted-router-01301-usehot=50",
        "trusted-router-01302-usenew=100",
    ]
    assert _regional_traffic_updates(run, "southamerica-east1") == [
        "trusted-router-01302-sanew=10,trusted-router-01301-sahot=90",
        "trusted-router-01302-sanew=50,trusted-router-01301-sahot=50",
        "trusted-router-01302-sanew=100",
    ]


def test_secondary_ramp_cannot_retire_an_unprotected_zero_minimum_revision(
    tmp_path: Path,
) -> None:
    run = _run_secondary_ramp(
        tmp_path, traffic=_default_secondary_traffic(),
        overrides={"HARNESS_CLOUD_RUN_REVISION_MIN": "0"},
    )
    assert run.returncode != 0
    assert "trusted-router-01302-eunew=100" not in _regional_traffic_updates(run, "europe-west4")
    assert _regional_traffic_updates(run, "europe-west4")[-1] == "trusted-router-01300-euold=100"
    assert not _regional_traffic_updates(run, "us-east4")


def test_secondary_ramp_refuses_older_new_revision_without_traffic_mutation(
    tmp_path: Path,
) -> None:
    run = _run_secondary_ramp(
        tmp_path,
        traffic=_default_secondary_traffic(),
        overrides={"NEW_EU": "trusted-router-01299-eunew"},
    )

    assert run.returncode != 0
    assert _regional_update_traffic_calls(run, "europe-west4") == []
    assert _regional_traffic_updates(run, "us-east4") == []
    assert _regional_traffic_updates(run, "southamerica-east1") == []
    assert "held= ramped= refused=europe-west4" in run.stdout


def test_secondary_ramp_refuses_ambiguous_serving_split_without_mutation(
    tmp_path: Path,
) -> None:
    traffic = _default_secondary_traffic().replace(
        "europe-west4=trusted-router-01300-euold:100",
        "europe-west4=trusted-router-01300-euold:50,"
        "trusted-router-01301-euhot:50",
    )
    run = _run_secondary_ramp(tmp_path, traffic=traffic)

    assert run.returncode != 0
    assert _regional_update_traffic_calls(run, "europe-west4") == []
    assert "split=trusted-router-01300-euold:50,trusted-router-01301-euhot:50" in (
        run.stderr
    )
    assert "held= ramped= refused=europe-west4" in run.stdout


def test_secondary_operator_intervention_is_held_and_siblings_continue(
    tmp_path: Path,
) -> None:
    traffic = _default_secondary_traffic().replace(
        "trusted-router-01300-euold", "trusted-router-01301-euhot"
    )
    run = _run_secondary_ramp(tmp_path, traffic=traffic)

    assert run.returncode == 0, summarise(run)
    assert _regional_update_traffic_calls(run, "europe-west4") == []
    assert _regional_traffic_updates(run, "us-east4")
    assert _regional_traffic_updates(run, "southamerica-east1")
    assert "held=europe-west4" in run.stdout


def test_secondary_already_on_new_still_runs_watchdog_and_billing_gate(
    tmp_path: Path,
) -> None:
    traffic = _default_secondary_traffic().replace(
        "trusted-router-01300-euold", "trusted-router-01302-eunew"
    )
    run = _run_secondary_ramp(
        tmp_path,
        traffic=traffic,
        holds="us-east4,southamerica-east1",
    )

    assert run.returncode == 0, summarise(run)
    assert _regional_update_traffic_calls(run, "europe-west4") == []
    assert any(
        call[0] == "watchdog.py" and "europe-west4" in call for call in run.calls
    )
    assert any(
        call[0] == "assert_no_billing_5xx.sh" and call[1] == "europe-west4"
        for call in run.calls
    )


def test_secondary_hold_of_every_region_moves_no_traffic(
    tmp_path: Path,
) -> None:
    run = _run_secondary_ramp(
        tmp_path,
        traffic=_default_secondary_traffic(),
        holds="all",
    )

    assert run.returncode == 0, summarise(run)
    assert all(
        not _regional_update_traffic_calls(run, region)
        for region in ("europe-west4", "us-east4", "southamerica-east1")
    )
    assert (
        "held=europe-west4,us-east4,southamerica-east1 ramped= refused="
        in run.stdout
    )


def _initialize_bake_harness_repo(harness: DeployScriptHarness) -> str:
    def run_git(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - fixed git operations in a temp repo
            [GIT, *args],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )

    run_git("init", "--initial-branch=main", str(harness.mirror))
    for key, value in (
        ("user.email", "deploy-harness@example.test"),
        ("user.name", "Deploy Harness"),
    ):
        run_git("-C", str(harness.mirror), "config", key, value)
    run_git("-C", str(harness.mirror), "add", ".")
    timestamp = int(time.time()) - 2 * 3600
    run_git(
        "-C",
        str(harness.mirror),
        "commit",
        "-m",
        "harness candidate",
        env={
            **os.environ,
            "GIT_AUTHOR_DATE": f"@{timestamp} +0000",
            "GIT_COMMITTER_DATE": f"@{timestamp} +0000",
        },
    )
    origin = harness.root / "origin.git"
    run_git("init", "--bare", str(origin))
    run_git("-C", str(harness.mirror), "remote", "add", "origin", str(origin))
    run_git("-C", str(harness.mirror), "push", "-u", "origin", "main")
    return run_git(
        "-C", str(harness.mirror), "rev-parse", "--short", "HEAD"
    ).stdout.strip()


@pytest.mark.parametrize(
    ("region", "service_min"),
    [
        ("us-central1", "8"),
        ("us-east4", "8"),
        ("europe-west4", "8"),
        ("southamerica-east1", "2"),
    ],
)
def test_gcp_no_traffic_warm_preprovisions_and_validates_private_candidate(
    harness: DeployScriptHarness,
    region: str,
    service_min: str,
) -> None:
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"TR_DEPLOY_TARGET_REGIONS": region},
    )
    assert run.returncode == 0, summarise(run)

    deploy = next(
        call
        for call in run.calls
        if call[0:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:7] == ["deploy", "trusted-router", "--region"]
    )
    # Each primary serving region needs burst capacity; the failover stays small.
    # Keep the staged revision primer small while retaining the service floor.
    assert deploy[deploy.index("--region") + 1] == region
    assert deploy[deploy.index("--min") + 1] == service_min
    assert deploy[deploy.index("--min-instances") + 1] == "2"
    # Declared autoscaling ceiling per revision (async-settle §5 fleet budget caps = 2x).
    assert deploy[deploy.index("--max-instances") + 1] == "12"
    assert deploy[deploy.index("--concurrency") + 1] == "16"
    assert deploy.count("--no-cpu-throttling") == 1
    assert "--cpu-throttling" not in deploy
    assert "--no-traffic" in deploy
    assert any(
        call[0:4] == ["gcloud", "run", "revisions", "describe"]
        and "trusted-router-candidate" in call
        for call in run.calls
    )
    assert not any(
        call[0] == "curl" and "staged-probe---" in call[-1]
        for call in run.calls
    )


@pytest.mark.parametrize("no_traffic", ["0", "1"])
def test_control_plane_allocates_cpu_for_background_workers(
    harness: DeployScriptHarness, no_traffic: str,
) -> None:
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"TR_DEPLOY_NO_TRAFFIC": no_traffic},
    )
    assert run.returncode == 0, summarise(run)
    deploys = [call for call in run.calls if call[3:5] == ["run", "deploy"]]
    assert deploys
    for deploy in deploys:
        assert deploy.count("--no-cpu-throttling") == 1
        assert "--cpu-throttling" not in deploy
        assert deploy[deploy.index("--min") + 1] == "8"
        assert deploy[deploy.index("--max-instances") + 1] == "12"
        assert ("--no-traffic" in deploy) == (no_traffic == "1")


def test_rollout_supplies_full_source_revision_for_shadow_evidence(
    harness: DeployScriptHarness,
) -> None:
    run = harness.run("scripts/deploy/rollout.sh")
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ["run", "deploy"])
    rendered = _cloud_run_job_env(deploy)
    assert rendered["TR_RELEASE"] == "abc12345"
    assert rendered["TR_SOURCE_REVISION"] == "abc12345" + "0" * 32


@pytest.mark.parametrize("region", ["us-central1", "us-east4", "europe-west4", "southamerica-east1"])
@pytest.mark.parametrize("no_traffic", ["0", "1"])
def test_rollout_pins_admission_refresh_without_inheritance(
    harness: DeployScriptHarness, region: str, no_traffic: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"TR_DEPLOY_TARGET_REGIONS": region,
                   "TR_DEPLOY_NO_TRAFFIC": no_traffic,
                   "TR_ASYNC_SETTLE_ADMISSION_REFRESH_ENABLED": "false",
                   "TR_ASYNC_SETTLE_HANDOFF_MODE": "outbox"},
    )
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ["run", "deploy"])
    rendered = _cloud_run_job_env(deploy)
    assert rendered["TR_ASYNC_SETTLE_HANDOFF_MODE"] == "memory"
    monkeypatch.setenv("TR_ASYNC_SETTLE_HANDOFF_MODE", rendered["TR_ASYNC_SETTLE_HANDOFF_MODE"])
    assert Settings(environment="test").async_settle_handoff_mode == "memory"
    assert rendered["TR_ASYNC_SETTLE_ADMISSION_REFRESH_ENABLED"] == "true"
    monkeypatch.setenv("TR_ASYNC_SETTLE_ADMISSION_REFRESH_ENABLED",
                       rendered["TR_ASYNC_SETTLE_ADMISSION_REFRESH_ENABLED"])
    assert Settings(environment="test").async_settle_admission_refresh_enabled is True


@pytest.mark.parametrize("region", ["us-central1", "us-east4", "europe-west4", "southamerica-east1"])
@pytest.mark.parametrize("no_traffic", ["0", "1"])
def test_rollout_keeps_shadow_canary_4_opted_out_with_pilot_pins(
    harness: DeployScriptHarness, region: str, monkeypatch: pytest.MonkeyPatch,
    no_traffic: str,
) -> None:
    from unittest.mock import Mock

    from trusted_router import main, storage
    from trusted_router.config import in_v2_cohort
    from trusted_router.services import (
        async_settle,
        async_settle_shadow,
        async_settle_shadow_cohort_runtime,
        async_settle_shadow_health,
    )
    from trusted_router.services.edge_policy_publisher import admission_workspaces

    # Stale inherited values must never leak into the rendered pins.
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"TR_DEPLOY_TARGET_REGIONS": region,
                   "TR_DEPLOY_NO_TRAFFIC": no_traffic,
                   "TR_ASYNC_SETTLE_SHADOW_WORKSPACES": "stale-opt-in",
                   "TR_ASYNC_SETTLE_SHADOW_POLICY": "shadow-v2",
                   "TR_ASYNC_SETTLE_SHADOW_REGIONS": "southamerica-east1",
                   "TR_ASYNC_SETTLE_SHADOW_HEALTH_REGION": "us-central1",
                   "TR_ASYNC_SETTLE_SHADOW_EXPIRES_AT": "2026-11-04T12:00:00Z"},
    )
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ["run", "deploy"])
    rendered = _cloud_run_job_env(deploy)
    assert rendered["TR_SERVING_REGION"] == region
    # Canary 4 stop gate: all four opt-in pins empty together; the regions stay.
    assert rendered["TR_ASYNC_SETTLE_SHADOW_WORKSPACES"] == ""
    assert rendered["TR_ASYNC_SETTLE_SHADOW_REGIONS"] == "us-central1,us-east4,europe-west4"
    assert rendered["TR_ASYNC_SETTLE_SHADOW_POLICY"] == ""
    assert rendered["TR_ASYNC_SETTLE_SHADOW_HEALTH_REGION"] == ""
    assert rendered["TR_ASYNC_SETTLE_SHADOW_EXPIRES_AT"] == ""
    assert rendered["TR_ASYNC_SETTLE_SHADOW_ATTACHMENT_BUCKET"] == "tr-async-settle-shadow-attachments-quill-cloud-proxy"
    assert rendered["TR_ASYNC_SETTLE_ENABLED"] == "true"
    assert rendered["TR_ASYNC_SETTLE_PROTECTION"] == "true"
    assert rendered["TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED"] == "false"
    config = Settings(
        environment="test",
        serving_region=rendered["TR_SERVING_REGION"],
        async_settle_shadow_regions=rendered["TR_ASYNC_SETTLE_SHADOW_REGIONS"],
        async_settle_shadow_policy=rendered["TR_ASYNC_SETTLE_SHADOW_POLICY"],
        async_settle_shadow_workspaces=rendered["TR_ASYNC_SETTLE_SHADOW_WORKSPACES"],
        async_settle_shadow_health_region=rendered["TR_ASYNC_SETTLE_SHADOW_HEALTH_REGION"],
        async_settle_shadow_attachment_bucket=rendered["TR_ASYNC_SETTLE_SHADOW_ATTACHMENT_BUCKET"],
        async_settle_pilot_workspaces=rendered["TR_ASYNC_SETTLE_PILOT_WORKSPACES"],
        async_settle_pilot_cap_micro=rendered["TR_ASYNC_SETTLE_PILOT_CAP_MICRO"],
        # All mode and its lists, which give the empty pilot set its meaning
        # (docs/design/fast-admission-widening.md section 9.1).
        storage_backend=rendered["TR_STORAGE_BACKEND"],
        fastpath_pilot_all=rendered["TR_FASTPATH_PILOT_ALL"],
        fastpath_pilot_workspaces=rendered["TR_FASTPATH_PILOT_WORKSPACES"],
        fastpath_pilot_exclude=rendered["TR_FASTPATH_PILOT_EXCLUDE"],
        async_settle_fastpath_overlap_workspaces=rendered["TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES"],
        async_settle_fastpath_reserved_workspaces=rendered["TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES"],
        async_settle_enabled=rendered["TR_ASYNC_SETTLE_ENABLED"],
        async_settle_protection=rendered["TR_ASYNC_SETTLE_PROTECTION"],
        settle_outbox_fast_drain_enabled=rendered["TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED"],
        async_settle_shadow_expires_at=rendered["TR_ASYNC_SETTLE_SHADOW_EXPIRES_AT"],
    )

    class ForbiddenBackend:
        def __getattr__(self, name: str) -> Any:
            pytest.fail(f"shadow installer selection must not access the backend: {name}")

    backend = ForbiddenBackend()
    # Run create_app and its real v2 hook; replace backend-dependent installers
    # so this checks selection without constructing observers or starting workers.
    monkeypatch.setattr(storage, "typed_billing_store", lambda _: backend)
    monkeypatch.setattr(async_settle, "load_runtime", Mock(return_value=None))
    v1_install = Mock(side_effect=AssertionError("opting out must not install the v1 observer"))
    health_install = Mock()
    cohort_install = Mock()
    monkeypatch.setattr(async_settle_shadow, "install", v1_install)
    monkeypatch.setattr(async_settle_shadow_health, "install", health_install)
    monkeypatch.setattr(async_settle_shadow_cohort_runtime, "install", cohort_install)

    app = main.create_app(config, configure_store_arg=False, init_observability=False)
    v1_install.assert_not_called()
    health_install.assert_not_called()
    cohort_install.assert_not_called()
    assert not hasattr(app.state, "async_settle_shadow")
    assert config.async_settle_enabled is True
    assert config.async_settle_admission_enabled is True
    # Every workspace since 2026-11-10: an empty pilot set in all mode, and
    # the policy names only the reserved list, as the excluded member.
    assert rendered["TR_FASTPATH_PILOT_ALL"] == "true"
    assert rendered["TR_ASYNC_SETTLE_PILOT_WORKSPACES"] == ""
    assert config.async_settle_pilot_workspace_ids == frozenset()
    reserved = config.async_settle_fastpath_reserved_workspace_ids
    assert reserved == frozenset(rendered["TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES"].split(","))
    assert len(reserved) == 3
    assert admission_workspaces(config) == {"admission_excluded_workspaces": sorted(reserved)}
    assert config.async_settle_pilot_cap_micro == 5000000
    assert config.async_settle_protection is True
    assert not config.settle_outbox_fast_drain_enabled
    assert config.async_settle_shadow_workspace_ids == set()
    for workspace in ("162e441a-5d13-414f-92bd-7c6cd805faa3", "45819281-0ce9-4811-a0cd-c660ab3a116d",
                      "stale-opt-in", *sorted(reserved)):
        assert config.async_settle_pilot_allows(workspace) is (workspace not in reserved)
        assert not in_v2_cohort(config.regional_async_settle_shadow_policy(), workspace,
                               config.async_settle_enabled, config.async_settle_shadow_workspace_ids)


@pytest.mark.parametrize("region", ["us-central1", "us-east4", "europe-west4", "southamerica-east1"])
def test_rendered_shadow_pins_install_only_in_serving_regions(
    harness: DeployScriptHarness, monkeypatch: pytest.MonkeyPatch, region: str,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.test_async_settle_shadow_observation import fake_store
    from tests.test_async_settle_ticket import runtime
    from trusted_router import main, storage
    from trusted_router.services import (
        async_settle,
        async_settle_shadow,
        async_settle_shadow_cohort_runtime,
        async_settle_shadow_health,
    )

    run = harness.run("scripts/deploy/rollout.sh", extra_env={"TR_DEPLOY_TARGET_REGIONS": region})
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ["run", "deploy"])
    # Parse the rendered shadow and serving pins through Settings' env loader.
    # Other deployment secrets/backends are outside this installation test.
    for name, value in _cloud_run_job_env(deploy).items():
        if name.startswith("TR_ASYNC_SETTLE_SHADOW_") or name in {
            "TR_SERVING_REGION", "TR_SOURCE_REVISION", "TR_ASYNC_SETTLE_ENABLED",
            "TR_ASYNC_SETTLE_PROTECTION", "TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED",
            "TR_ASYNC_SETTLE_PILOT_WORKSPACES", "TR_ASYNC_SETTLE_PILOT_CAP_MICRO",
        }:
            monkeypatch.setenv(name, value)
    config = Settings(environment="test", service_surface="internal")
    config = config.model_copy(update={"environment": "production"})
    assert config.serving_region == region
    # Canary 4 is opted out (2026-10-29 API-failure stop gate): no region installs.
    active = False
    assert config.effective_async_settle_shadow_policy() == ""
    assert config.async_settle_shadow_workspace_ids == set()
    assert config.async_settle_admission_enabled is True
    # Every workspace since 2026-11-10: the rendered pilot set is empty.
    assert config.async_settle_pilot_workspace_ids == frozenset()
    assert config.async_settle_pilot_allows("ws-synthetic-anyone")
    assert config.async_settle_pilot_cap_micro == 5000000
    assert config.async_settle_protection is True
    assert not config.settle_outbox_fast_drain_enabled

    store, database = fake_store()
    observation = Mock(return_value=store)
    evidence = Mock(return_value=SimpleNamespace())
    monkeypatch.setattr(async_settle_shadow_health, "ObservationStore", observation)
    monkeypatch.setattr(async_settle_shadow_cohort_runtime, "EvidenceStore", evidence)
    backend = SimpleNamespace(_database=database, request_record_write_mode="typed")
    monkeypatch.setattr(storage, "typed_billing_store", lambda _: backend)
    monkeypatch.setattr(async_settle, "load_runtime", Mock(return_value=runtime()))
    v1 = Mock(side_effect=AssertionError("region exclusion must not fall back to v1"))
    monkeypatch.setattr(async_settle_shadow, "install", v1)
    app = main.create_app(config, configure_store_arg=False, init_observability=False)
    worker = getattr(app.state, "async_settle_shadow_cohort", None)
    service = getattr(app.state, "async_settle_shadow_observation", None)
    try:
        inventory = sorted(name for name in vars(app.state)["_state"] if name.startswith("async_settle_shadow"))
        # With the policy empty the startup harness still installs its
        # unprovisioned latch; only an excluded v2 region skips it.
        assert inventory == (["async_settle_shadow_cohort", "async_settle_shadow_observation",
                              "async_settle_shadow_startup", "async_settle_shadow_startup_begin"] if active
                             else ["async_settle_shadow_startup", "async_settle_shadow_startup_begin"])
        assert observation.call_count == evidence.call_count == int(active)
        if active:
            assert service.publisher_eligible() is (region == "us-central1")
        v1.assert_not_called()
    finally:
        if worker is not None:
            worker.close()
            worker.worker.join(HANG)
        if service is not None:
            for executor in (service.session_executor, service.publisher_executor, service.evidence_executor):
                executor.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize("revision", ["abc12345", "not-a-commit", "f" * 40])
def test_rollout_refuses_invalid_source_before_cloud_access(
    harness: DeployScriptHarness, revision: str,
) -> None:
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"TR_DEPLOY_SOURCE_REVISION": revision},
    )
    assert run.returncode != 0
    assert "exact source revision" in run.stderr
    assert not run.calls


def test_rollout_derives_source_from_checkout_and_rejects_stale_override(
    tmp_path: Path,
) -> None:
    harness = DeployScriptHarness(tmp_path / "revision-rollout")
    release = _initialize_bake_harness_repo(harness)
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"TR_DEPLOY_RELEASE_ID": release, "TR_DEPLOY_SOURCE_REVISION": ""},
    )
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ["run", "deploy"])
    revision = _cloud_run_job_env(deploy)["TR_SOURCE_REVISION"]
    assert len(revision) == 40 and revision.startswith(release)
    stale = harness.run("scripts/deploy/rollout.sh")
    assert stale.returncode != 0
    assert "exact source revision" in stale.stderr
    assert not stale.calls


# A live primary revision that predates the Bigtable analytics retirement. The
# rollout copies only its sticky operator pins; none of these may be copied.
_LIVE_PRIMARY_ENV = {
    "TR_RELEASE": "abc12345",
    "TR_BIGTABLE_INSTANCE_ID": "trusted-router-logs",
    "TR_BIGTABLE_GENERATION_TABLE": "trustedrouter-generations",
    "TR_ANALYTICS_READ_MODE": "bigtable",
}


def _rollout_harness_with_live_primary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_env: dict[str, str],
) -> DeployScriptHarness:
    script = "scripts/deploy/rollout.sh"
    fixture = SCRIPT_FIXTURES[script]
    revision_env = [{"name": name, "value": value} for name, value in live_env.items()]
    active_revision = json.dumps(
        {
            "metadata": {"creationTimestamp": "2026-09-01T00:00:00Z"},
            "spec": {"containers": [{"env": revision_env}]},
        },
        separators=(",", ":"),
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            responses=(
                (r"run revisions describe trusted-router-active .*--format=json", active_revision),
                *fixture.responses,
            ),
        ),
    )
    return DeployScriptHarness(tmp_path / "live-primary-rollout")


@pytest.mark.parametrize("suffix", ["", "-terminal-c1"])
def test_rollout_stops_before_staging_without_a_unique_client_ip_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str,
) -> None:
    script = "scripts/deploy/rollout.sh"
    fixture = SCRIPT_FIXTURES[script]
    backend = f"trusted-router-control{suffix}-backend"
    drift = json.dumps({
        "loadBalancingScheme": "EXTERNAL_MANAGED",
        "securityPolicy": "global/securityPolicies/trusted-router-legacy-edge",
        "customRequestHeaders": [
            "X-TrustedRouter-Client-IP:{client_ip_address}",
            "x-trustedrouter-client-ip:{client_ip_address}",
        ],
    })
    monkeypatch.setitem(SCRIPT_FIXTURES, script, replace(fixture, responses=(
        (rf"backend-services describe {backend} --global --format=json", drift),
        *fixture.responses,
    )))
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, _LIVE_PRIMARY_ENV)
    run = isolated.run(script)
    assert run.returncode != 0
    assert f"cannot verify ingress limiter identity on {backend}" in run.stderr
    assert not any(call[3:5] == ["run", "deploy"] for call in run.calls)


def test_rollout_renders_no_bigtable_analytics_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bigtable analytics are retired: every revision runs spanner-clickhouse and
    # renders none of the retired Bigtable settings, whatever the live primary carried.
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, _LIVE_PRIMARY_ENV)
    run = isolated.run("scripts/deploy/rollout.sh")
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ["run", "deploy"])
    rendered = _cloud_run_job_env(deploy)
    assert rendered["TR_STORAGE_BACKEND"] == "spanner-clickhouse"
    assert rendered["TR_GENERATION_RECORDS_ENABLED"] == "true"
    assert rendered["TR_REQUEST_RECORD_WRITE_MODE"] == "typed"
    assert not {
        "TR_BIGTABLE_INSTANCE_ID",
        "TR_BIGTABLE_GENERATION_TABLE",
        "TR_BIGTABLE_APP_PROFILE_ID",
        "TR_BIGTABLE_MIRROR_WRITES_ENABLED",
        "TR_ANALYTICS_READ_MODE",
        "TR_ANALYTICS_DUAL_READ_STARTED_AT",
        "TR_ANALYTICS_CLICKHOUSE_PRIMARY_STARTED_AT",
    } & rendered.keys()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TR_STORAGE_BACKEND", "spanner-bigtable"),
    ],
)
def test_rollout_refuses_the_retired_storage_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str,
) -> None:
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, _LIVE_PRIMARY_ENV)
    run = isolated.run("scripts/deploy/rollout.sh", extra_env={name: value})
    assert run.returncode != 0
    assert f"{name}={value} is retired" in run.stderr
    assert not any(call[3:5] == ["run", "deploy"] for call in run.calls)


_DEPLOY_ADDRESS_EXPORTED_SENTINELS = {
    "TR_OPERATOR_IDENTITIES": "ops-exported@example.com,ops-exported-two@example.com",
    "TR_RETIREMENT_NOTICES_PREVIEW_EMAIL": "preview-exported@example.com",
    "TR_PARTNER_INQUIRY_EMAIL": "partners-exported@example.com",
}
_DEPLOY_ADDRESS_LIVE_SENTINELS = {
    "TR_OPERATOR_IDENTITIES": "ops-live@example.com,ops-live-two@example.com",
    "TR_RETIREMENT_NOTICES_PREVIEW_EMAIL": "preview-live@example.com",
    "TR_PARTNER_INQUIRY_EMAIL": "partners-live@example.com",
}


def _address_tokens(*mappings: dict[str, str]) -> list[str]:
    return [
        entry.strip()
        for mapping in mappings
        for value in mapping.values()
        for entry in (value, *value.split(","))
        if entry.strip()
    ]


def _cloud_run_secrets(call: list[str], flag: str) -> dict[str, str]:
    raw = call[call.index(flag) + 1]
    return dict(item.split("=", 1) for item in raw.split(",") if item)


def _assert_no_address_literal_in_calls(run: HarnessRun, literals: list[str]) -> None:
    combined = run.stdout + run.stderr
    for literal in literals:
        assert literal not in combined, (literal, combined)
    for call in run.calls:
        for argument in call:
            for literal in literals:
                assert literal not in argument, (literal, call)
            assert "@example.com" not in argument, call


def _rollout_harness_with_secret_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inventory: str,
) -> DeployScriptHarness:
    script = "scripts/deploy/rollout.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            responses=((r"secrets list --format=value\(name\)", inventory), *fixture.responses),
        ),
    )
    return DeployScriptHarness(tmp_path / "rollout-secret-inventory")


def test_gift_issuer_pins_keyring_and_sales_from_reviewed_literals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = {"TR_GIFT_CARD_SALES_ENABLED": "false"}
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, {**_LIVE_PRIMARY_ENV, **stale})
    run = isolated.run("scripts/deploy/rollout.sh", extra_env=stale)
    assert run.returncode == 0, summarise(run)
    deploys = _gcloud_calls(run, "run", "deploy")
    assert deploys
    for deploy in deploys:
        env = _cloud_run_job_env(deploy)
        assert env["TR_GIFT_CARD_SALES_ENABLED"] == "true"
        assert "TR_GIFT_CARD_SECRET" not in env
        secrets = _cloud_run_secrets(deploy, "--update-secrets")
        assert ("TR_GIFT_CARD_SECRET", "trustedrouter-gift-card-keyring:1") in secrets.items()


def test_rollout_binds_deploy_addresses_as_secrets_with_no_literal_in_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Even when caller env and a pre-migration serving revision both carry plain
    # address values, rollout.sh ignores them and binds the three Secret Manager
    # references in --update-secrets with none of them in --set-env-vars.
    isolated = _rollout_harness_with_live_primary(
        tmp_path, monkeypatch, {**_LIVE_PRIMARY_ENV, **_DEPLOY_ADDRESS_LIVE_SENTINELS},
    )
    run = isolated.run(
        "scripts/deploy/rollout.sh",
        extra_env={
            "TR_DEPLOY_TARGET_REGIONS": "us-central1,us-east4",
            **_DEPLOY_ADDRESS_EXPORTED_SENTINELS,
        },
    )
    assert run.returncode == 0, summarise(run)
    deploys = [
        call
        for call in run.calls
        if call[0:6] == ["gcloud", "--project", "quill-cloud-proxy", "run", "deploy", "trusted-router"]
    ]
    assert len(deploys) == 2
    for deploy in deploys:
        assert deploy.index("--set-env-vars") < deploy.index("--update-secrets")
        rendered_env = _cloud_run_job_env(deploy)
        updated_secrets = _cloud_run_secrets(deploy, "--update-secrets")
        removed_secrets = (
            set(deploy[deploy.index("--remove-secrets") + 1].split(","))
            if "--remove-secrets" in deploy
            else set()
        )
        for env_name, secret_id in DEPLOY_ADDRESS_SECRETS.items():
            assert env_name not in rendered_env
            assert env_name not in removed_secrets
            assert updated_secrets[env_name] == f"{secret_id}:latest"
    _assert_no_address_literal_in_calls(
        run,
        _address_tokens(_DEPLOY_ADDRESS_EXPORTED_SENTINELS, _DEPLOY_ADDRESS_LIVE_SENTINELS),
    )


def _touched_the_deploy_mutex(run: HarnessRun) -> bool:
    return any("trusted-router-production.json" in " ".join(call) for call in run.calls)


def _mutex_journal_writes(run: HarnessRun) -> list[list[str]]:
    return [
        call
        for call in run.calls
        if call[:3] == ["gcloud", "storage", "cp"]
        and len(call) >= 5
        and call[4].startswith("gs://")
        and "trusted-router-production.json" in call[4]
    ]


def _run_admit_cloud_preflight_then_acquire(
    harness: DeployScriptHarness,
    *,
    extra_env: dict[str, str] | None = None,
    github_output: Path,
) -> HarnessRun:
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["admit-cloud"]["steps"]
    preflight_step = next(
        (step for step in steps if "rollout_preflight.sh" in str(step.get("run") or "")),
        None,
    )
    assert preflight_step is not None, "admit-cloud is missing a rollout_preflight.sh step"
    acquire_step = next(step for step in steps if step.get("id") == "acquire_mutex")
    assert steps.index(preflight_step) < steps.index(acquire_step)
    assert "if" not in preflight_step
    assert "continue-on-error" not in preflight_step
    setup_idx = next(
        idx for idx, step in enumerate(steps) if "setup-gcloud@" in str(step.get("uses") or "")
    )
    assert setup_idx < steps.index(preflight_step)

    runner = harness.write_script(
        "scripts/deploy/_test_admit_cloud_preflight.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"{preflight_step['run']}\n"
        "export TR_DEPLOY_MUTEX_OWNER=https://example.com/run/1\n"
        "export TR_DEPLOY_MUTEX_CLOUD=gcp\n"
        "export TR_DEPLOY_WAIT_SECONDS=5\n"
        "export TR_DEPLOY_MUTEX_TTL_SECONDS=600\n"
        f"{acquire_step['run']}\n",
    )
    return harness.run(
        runner,
        extra_env={"GITHUB_OUTPUT": str(github_output), **(extra_env or {})},
    )


@pytest.mark.parametrize("missing", sorted(DEPLOY_ADDRESS_SECRETS.values()))
@pytest.mark.parametrize("with_prefix_decoy", [False, True], ids=["absent", "prefix-decoy"])
def test_rollout_refuses_missing_deploy_address_secret_before_touching_mutex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
    with_prefix_decoy: bool,
) -> None:
    present = [secret_id for secret_id in DEPLOY_ADDRESS_SECRETS.values() if secret_id != missing]
    if with_prefix_decoy:
        present.append(f"{missing}-extra")
    isolated = _rollout_harness_with_secret_inventory(tmp_path, monkeypatch, "\n".join(present))
    run = isolated.run(
        "scripts/deploy/rollout.sh",
        # No outer reservation: the rollout would take the deploy mutex itself.
        omit_env=("TR_DEPLOY_MUTEX_OPERATION",),
        extra_env=_DEPLOY_ADDRESS_EXPORTED_SENTINELS,
    )
    assert run.returncode == 1, summarise(run)
    assert f"refusing rollout: missing required secret {missing}" in run.stderr
    for env_name, secret_id in DEPLOY_ADDRESS_SECRETS.items():
        assert env_name not in run.stderr
        if secret_id != missing:
            assert secret_id not in run.stderr
    assert not any(call[3:5] == ["run", "deploy"] for call in run.calls), run.calls
    assert not any("update-traffic" in call for call in run.calls), run.calls
    # Refused before the mutex: nothing was reserved, so nothing is left blocked.
    assert not _touched_the_deploy_mutex(run), run.calls
    _assert_no_address_literal_in_calls(run, _address_tokens(_DEPLOY_ADDRESS_EXPORTED_SENTINELS))


def test_rollout_without_an_outer_reservation_takes_the_deploy_mutex(
    tmp_path: Path,
) -> None:
    # The control for the refusals above: with every required secret having an
    # ENABLED latest version and a readable primary revision, rollout.sh
    # acquires the lease in the journal (generation 0 -> 1), runs the deploy,
    # and releases it cleanly without leaving a blocked lease.
    isolated = DeployScriptHarness(tmp_path / "rollout-takes-mutex")
    mutex_state = tmp_path / "deploy-mutex.json"
    run = isolated.run(
        "scripts/deploy/rollout.sh",
        omit_env=("TR_DEPLOY_MUTEX_OPERATION", "TR_DEPLOY_MUTEX_GENERATION"),
        extra_env={"HARNESS_DEPLOY_MUTEX_STATE": str(mutex_state)},
    )
    assert run.returncode == 0, summarise(run)
    writes = _mutex_journal_writes(run)
    assert len(writes) >= 2, (writes, summarise(run))
    assert any("--if-generation-match=0" in call for call in writes), writes
    assert "TR_DEPLOY_MUTEX_OPERATION=" in run.stdout, run.stdout
    assert _gcloud_calls(run, "run", "deploy"), run.calls
    assert mutex_state.is_file()
    final_journal = json.loads(mutex_state.read_text(encoding="utf-8"))
    assert final_journal["leases"] == {}, final_journal


@pytest.mark.parametrize("field", ["responses", "failures"])
@pytest.mark.parametrize("pattern", [r"describe (?:a|b)", r"version \d"])
def test_fixture_patterns_must_mean_the_same_to_gnu_and_macos_grep(field: str, pattern: str) -> None:
    value = ((pattern, "reply"),) if field == "responses" else (pattern,)
    with pytest.raises(ValueError, match="not a POSIX extended regex"):
        ScriptFixture(**{field: value})


@pytest.mark.parametrize("path_kind", ["direct", "workflow"])
@pytest.mark.parametrize(
    ("case_id", "responses", "failures", "extra_env", "expected_stderr"),
    [
        *(
            (
                f"missing-{secret_id}",
                (
                    (
                        r"secrets list --format=value\(name\)",
                        "\n".join(s for s in DEPLOY_ADDRESS_SECRETS.values() if s != secret_id),
                    ),
                ),
                (),
                {},
                f"refusing rollout: missing required secret {secret_id}",
            )
            for secret_id in sorted(DEPLOY_ADDRESS_SECRETS.values())
        ),
        *(
            (
                f"disabled-{secret_id}",
                ((rf"secrets versions describe latest --secret={secret_id} --format=value\(state\)", "DISABLED"),),
                (),
                {},
                secret_id,
            )
            for secret_id in sorted(DEPLOY_ADDRESS_SECRETS.values())
        ),
        (
            "destroyed-latest",
            ((r"secrets versions describe latest --secret=trustedrouter-operator-identities --format=value\(state\)", "DESTROYED"),),
            (),
            {},
            "trustedrouter-operator-identities",
        ),
        (
            "no-latest-version",
            (),
            (r"secrets versions describe latest --secret=trustedrouter-partner-inquiry-email",),
            {},
            "trustedrouter-partner-inquiry-email",
        ),
        (
            "inventory-unavailable",
            (),
            (r"secrets list --format=value\(name\)",),
            {},
            "cannot list optional secret inventory",
        ),
        (
            "traffic-split-80-20",
            (),
            (),
            {"HARNESS_CLOUD_RUN_TRAFFIC": "us-central1=trusted-router-a:80,trusted-router-b:20"},
            "ambiguous active traffic",
        ),
        (
            "primary-describe-denied",
            (),
            (
                r"run services describe trusted-router .*--format=json"
                "\tERROR: (gcloud.run.services.describe) PERMISSION_DENIED: denied",
            ),
            {"HARNESS_PUBLIC_SURFACE_SMOKE": "0"},
            "cannot read service trusted-router in us-central1",
        ),
        (
            "primary-revision-describe-denied",
            (),
            (
                r"run revisions describe trusted-router-active .*--format=json"
                "\tERROR: (gcloud.run.revisions.describe) PERMISSION_DENIED: denied",
            ),
            {},
            "cannot read active revision trusted-router-active in us-central1",
        ),
        (
            "primary-missing-cannot-find",
            (),
            (
                r"run services describe trusted-router .*--format=json"
                "\tERROR: (gcloud.run.services.describe) Cannot find service [trusted-router]",
            ),
            {"HARNESS_PUBLIC_SURFACE_SMOKE": "0"},
            "the service must already exist",
        ),
        (
            "primary-missing-not-found-brackets",
            (),
            (
                r"run services describe trusted-router .*--format=json"
                "\tERROR: (gcloud.run.services.describe) NOT_FOUND: Service [trusted-router] was not found",
            ),
            {"HARNESS_PUBLIC_SURFACE_SMOKE": "0"},
            "the service must already exist",
        ),
        (
            "primary-missing-not-found-quotes",
            (),
            (
                r"run services describe trusted-router .*--format=json"
                "\tERROR: (gcloud.run.services.describe) NOT_FOUND: Service 'trusted-router' was not found",
            ),
            {"HARNESS_PUBLIC_SURFACE_SMOKE": "0"},
            "the service must already exist",
        ),
        (
            "primary-missing-could-not-be-found",
            (),
            (
                r"run services describe trusted-router .*--format=json"
                "\tERROR: (gcloud.run.services.describe) Service [trusted-router] could not be found.",
            ),
            {"HARNESS_PUBLIC_SURFACE_SMOKE": "0"},
            "the service must already exist",
        ),
    ],
)
def test_preflight_refuses_before_mutex_on_direct_and_workflow_paths(
    harness: DeployScriptHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path_kind: str,
    case_id: str,
    responses: tuple[tuple[str, str], ...],
    failures: tuple[str, ...],
    extra_env: dict[str, str],
    expected_stderr: str,
) -> None:
    target = "scripts/deploy/rollout.sh" if path_kind == "direct" else "scripts/deploy/rollout_preflight.sh"
    base_fixture = SCRIPT_FIXTURES[target]
    patched = replace(
        base_fixture,
        responses=(*responses, *base_fixture.responses),
        failures=(*failures, *base_fixture.failures),
    )
    mutex_state = tmp_path / "deploy-mutex.json"
    if path_kind == "direct":
        monkeypatch.setitem(SCRIPT_FIXTURES, target, patched)
        run = harness.run(
            target,
            omit_env=("TR_DEPLOY_MUTEX_OPERATION", "TR_DEPLOY_MUTEX_GENERATION"),
            extra_env={
                "HARNESS_DEPLOY_MUTEX_STATE": str(mutex_state),
                **_DEPLOY_ADDRESS_EXPORTED_SENTINELS,
                **extra_env,
            },
        )
    else:
        monkeypatch.setitem(SCRIPT_FIXTURES, "scripts/deploy/_test_admit_cloud_preflight.sh", patched)
        github_output = tmp_path / "github-output.txt"
        github_output.write_text("", encoding="utf-8")
        run = _run_admit_cloud_preflight_then_acquire(
            harness,
            extra_env={
                "HARNESS_DEPLOY_MUTEX_STATE": str(mutex_state),
                **_DEPLOY_ADDRESS_EXPORTED_SENTINELS,
                **extra_env,
            },
            github_output=github_output,
        )
        assert "TR_DEPLOY_MUTEX_OPERATION=" not in github_output.read_text(encoding="utf-8")

    assert run.returncode != 0, summarise(run)
    assert expected_stderr in run.stderr, summarise(run)
    assert not _touched_the_deploy_mutex(run), run.calls
    assert not _mutex_journal_writes(run), run.calls
    assert not mutex_state.exists()
    assert not any(call[3:6] == ["secrets", "versions", "access"] for call in run.calls), run.calls
    assert not any(call[3:5] == ["run", "deploy"] for call in run.calls), run.calls
    _assert_no_address_literal_in_calls(run, _address_tokens(_DEPLOY_ADDRESS_EXPORTED_SENTINELS))


def test_workflow_preflight_succeeds_before_acquire(
    harness: DeployScriptHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_fixture = SCRIPT_FIXTURES["scripts/deploy/rollout_preflight.sh"]
    runner_key = "scripts/deploy/_test_admit_cloud_preflight.sh"
    # Normal 100%-traffic primary succeeds and acquires the mutex.
    monkeypatch.setitem(SCRIPT_FIXTURES, runner_key, base_fixture)
    ok_out = tmp_path / "ok-out.txt"
    ok_out.write_text("", encoding="utf-8")
    ok_mutex = tmp_path / "ok-mutex.json"
    ok_run = _run_admit_cloud_preflight_then_acquire(
        harness,
        extra_env={"HARNESS_DEPLOY_MUTEX_STATE": str(ok_mutex)},
        github_output=ok_out,
    )
    assert ok_run.returncode == 0, summarise(ok_run)
    assert "TR_DEPLOY_MUTEX_OPERATION=" in ok_out.read_text(encoding="utf-8")
    assert any("--if-generation-match=0" in call for call in _mutex_journal_writes(ok_run))
    assert not any(call[3:6] == ["secrets", "versions", "access"] for call in ok_run.calls)


def test_rollout_failed_run_deploy_and_traffic_redact_legacy_addresses(
    tmp_path: Path,
) -> None:
    sa_compute = "44325983244-compute@developer.gserviceaccount.com"
    harness = DeployScriptHarness(tmp_path / "rollout-redact-addr")
    generic_dir = harness.bin / "generic"
    generic_dir.mkdir()
    (harness.bin / "gcloud").rename(generic_dir / "gcloud")
    wrapper = harness.bin / "gcloud"
    wrapper.write_text(
        f"""#!/usr/bin/env bash
generic="$(dirname "$0")/generic/gcloud"
if [ "${{FAIL_MODE:-deploy}}" = "deploy" ] && [[ " $* " == *" run deploy "* ]]; then
  "$generic" "$@" >/dev/null 2>&1 || true
  echo "ERROR: (gcloud.run.deploy) decode failed for legacy-deploy@example.com with {sa_compute}" >&2
  exit 1
fi
if [ "${{FAIL_MODE:-deploy}}" = "traffic" ] && [[ " $* " == *" run services update-traffic "* ]]; then
  "$generic" "$@" >/dev/null 2>&1 || true
  echo "ERROR: (gcloud.run.services.update-traffic) decode failed for legacy-promote@example.com with {sa_compute}" >&2
  exit 1
fi
exec "$generic" "$@"
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    deploy_run = harness.run("scripts/deploy/rollout.sh", extra_env={"FAIL_MODE": "deploy"})
    assert deploy_run.returncode != 0, summarise(deploy_run)
    assert "legacy-deploy@example.com" not in deploy_run.stdout + deploy_run.stderr
    assert f"decode failed for [address] with {sa_compute}" in deploy_run.stderr, deploy_run.stderr
    log_match = re.search(r"see (\S+\.log)\)", deploy_run.stderr)
    assert log_match is not None, deploy_run.stderr
    assert "legacy-deploy@example.com" not in Path(log_match.group(1)).read_text(encoding="utf-8")

    traffic_run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"FAIL_MODE": "traffic", "TR_DEPLOY_NO_TRAFFIC": "0"},
    )
    assert traffic_run.returncode != 0, summarise(traffic_run)
    assert "legacy-promote@example.com" not in traffic_run.stdout + traffic_run.stderr
    assert f"decode failed for [address] with {sa_compute}" in traffic_run.stderr, traffic_run.stderr


def test_deploy_address_terraform_adopts_three_containers_without_iam_or_versions() -> None:
    declared = (ROOT / "infra/deploy_address_secrets.tf").read_text(encoding="utf-8")
    imports = (ROOT / "infra/imports.tf").read_text(encoding="utf-8")
    assert "google_secret_manager_secret_iam" not in declared
    assert "google_secret_manager_secret_version" not in declared
    expected = {
        "operator_identities": "trustedrouter-operator-identities",
        "retirement_notices_preview_email": "trustedrouter-retirement-notices-preview-email",
        "partner_inquiry_email": "trustedrouter-partner-inquiry-email",
    }
    for resource_name, secret_id in expected.items():
        match = re.search(
            rf'resource "google_secret_manager_secret" "{resource_name}" \{{(.*?)\n\}}',
            declared,
            re.DOTALL,
        )
        assert match is not None, resource_name
        body = match.group(1)
        assert "project   = local.gcp_project_id" in body
        assert f'secret_id = "{secret_id}"' in body
        assert "auto {}" in body
        assert "prevent_destroy = true" in body
        assert (
            f"to = google_secret_manager_secret.{resource_name}\n"
            f'  id = "projects/quill-cloud-proxy/secrets/{secret_id}"'
        ) in imports


def test_carry_forward_helpers_and_preflight_are_removed() -> None:
    assert not (ROOT / "scripts/deploy/address_preflight.sh").exists()
    removed_symbols = (
        "sticky_address_env",
        "deploy_address_preflight",
        "deploy_address_redact_text",
        "gc_address_redacted",
        "DEPLOY_ADDRESS_NAMES",
    )
    for rel in (
        "scripts/deploy/_active_revision.sh",
        "scripts/deploy/rollout.sh",
        "scripts/deploy/synthetic.sh",
        "scripts/deploy/internal_surface.sh",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for symbol in removed_symbols:
            assert symbol not in text, (rel, symbol)
    assert "address_preflight.sh" not in (ROOT / ".github/workflows/deploy-production.yml").read_text(
        encoding="utf-8"
    )
    assert "address_preflight.sh" not in (ROOT / "scripts/deploy-gcp.sh").read_text(encoding="utf-8")


def test_deploy_address_settings_fail_closed_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*DEPLOY_ADDRESS_SECRETS, "TR_OPERATOR_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    assert settings.operator_identities == ""
    assert settings.operator_identity_set == frozenset()
    assert settings.retirement_notices_preview_email is None
    assert settings.partner_inquiry_email is None
    assert Settings(_env_file=None, operator_identities=", ,").operator_identity_set == frozenset()
    with pytest.raises(ValidationError, match="TR_OPERATOR_IDENTITIES"):
        Settings(_env_file=None, operator_token="tok-fixture")  # noqa: S106
    for blank in ("", "   "):
        with pytest.raises(ValidationError, match="TR_OPERATOR_IDENTITIES"):
            Settings(_env_file=None, operator_token="tok-fixture", operator_identities=blank)  # noqa: S106


def test_rollout_renders_only_the_kept_spend_lease_settings(
    harness: DeployScriptHarness,
) -> None:
    # The regional-quota and spend-lease pilots are removed (2026-09): a
    # revision carries none of their settings. Two names survive them: the
    # authorize-time billing-pause gate (named before the removal) and the
    # Stage D accepted-digest allowlist.
    run = harness.run("scripts/deploy/rollout.sh")
    assert run.returncode == 0, summarise(run)

    deploy = next(
        call
        for call in run.calls
        if call[0:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["deploy", "trusted-router"]
    )
    rendered = _cloud_run_job_env(deploy)
    assert rendered["TR_SPEND_LEASE_TRUST_ELIGIBILITY_ENABLED"] == "true"
    assert rendered["TR_SPEND_LEASE_ACCEPTED_GCP_IMAGE_DIGESTS"] == ""
    pilot_names = {
        name
        for name in rendered
        if name.startswith(("TR_SPEND_LEASE_", "TR_REGIONAL_QUOTA_", "REGIONAL_QUOTA_"))
    }
    assert pilot_names == {
        "TR_SPEND_LEASE_TRUST_ELIGIBILITY_ENABLED",
        "TR_SPEND_LEASE_ACCEPTED_GCP_IMAGE_DIGESTS",
    }


def test_rollout_pins_the_image_digest_before_any_revision(
    harness: DeployScriptHarness,
) -> None:
    # The mutable tag is resolved once, so every region deploys the same
    # immutable artifact even if the tag moves mid-rollout.
    run = harness.run("scripts/deploy/rollout.sh")
    assert run.returncode == 0, summarise(run)

    digest_reads = [
        index
        for index, call in enumerate(run.calls)
        if call[3:6] == ["artifacts", "docker", "images"]
        and "--format=value(image_summary.digest)" in call
    ]
    assert len(digest_reads) == 1
    deploy_index, deploy = next(
        (index, call)
        for index, call in enumerate(run.calls)
        if call[0:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["deploy", "trusted-router"]
    )
    assert digest_reads[0] < deploy_index
    image = deploy[deploy.index("--image") + 1]
    assert image.endswith("/trusted-router@sha256:" + "0" * 64)
    assert ":harness-candidate" not in image
    assert not any(call[0] == "docker" for call in run.calls)


@pytest.mark.parametrize("optional_secrets_exist", [True, False], ids=["present", "absent"])
def test_rollout_lists_optional_secrets_once_without_missing_secret_probes(
    harness: DeployScriptHarness,
    monkeypatch: pytest.MonkeyPatch,
    optional_secrets_exist: bool,
) -> None:
    script = "scripts/deploy/rollout.sh"
    rollout = (ROOT / script).read_text().replace("\\\n", "")
    optional_bindings = re.findall(
        r'^\s*add_secret_env_if_exists\s+"([^"]+)"\s+"([^"]+)"', rollout, re.M,
    )
    assert optional_bindings
    required = list(DEPLOY_ADDRESS_SECRETS.values())
    inventory_names = [*required, *(secret for _, secret in optional_bindings)] if optional_secrets_exist else required
    inventory = "\n".join(inventory_names)
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES, script,
        replace(fixture, responses=((r"secrets list --format=value\(name\)", inventory), *fixture.responses)),
    )
    run = harness.run(script)
    assert run.returncode == 0, summarise(run)

    inventory_calls = [
        call
        for call in run.calls
        if call[0:4] == ["gcloud", "--project", "quill-cloud-proxy", "secrets"]
        and call[4] == "list"
    ]
    assert len(inventory_calls) == 1
    assert not any(
        call[0:4] == ["gcloud", "--project", "quill-cloud-proxy", "secrets"]
        and call[4] == "describe"
        for call in run.calls
    )

    deploys = _gcloud_calls(run, "run", "deploy")
    assert deploys
    for deploy in deploys:
        removed = deploy[deploy.index("--remove-secrets") + 1].split(",")
        assert "TR_LIGHTNING_FUNDING_TOKEN" in removed
        updated = deploy[deploy.index("--update-secrets") + 1].split(",")
        for env_name, secret_name in DEPLOY_ADDRESS_SECRETS.items():
            assert f"{env_name}={secret_name}:latest" in updated
            assert env_name not in removed
        for env_name, secret_name in optional_bindings:
            assert (f"{env_name}={secret_name}:latest" in updated) == optional_secrets_exist
            assert (env_name in removed) != optional_secrets_exist


def test_rollout_fails_closed_when_optional_secret_inventory_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/rollout.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, failures=(r"secrets list --format=value\(name\)",)),
    )
    isolated = DeployScriptHarness(tmp_path / "secret-inventory-failure")

    run = isolated.run(script, omit_env=("TR_DEPLOY_MUTEX_OPERATION",))

    assert run.returncode == 1
    assert "cannot list optional secret inventory" in run.stderr
    assert not _touched_the_deploy_mutex(run), run.calls
    assert not any(
        call[0:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["deploy", "trusted-router"]
        for call in run.calls
    )


def test_warm_primer_caps_below_a_high_service_minimum(
    harness: DeployScriptHarness,
) -> None:
    """The pre-warm regression, pinned (measured 2026-08-25).

    Priming the candidate with the FULL service minimum made the no-traffic
    deploy wait for that many instances to go Ready — us-east4 pins 8, and
    the parallel warm step ran 7m37 instead of ~2m. The revision minimum must
    be the small primer, capped by the service minimum, never the service
    minimum itself.
    """
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"TR_CLOUD_RUN_MIN_INSTANCES": "8"},
    )
    assert run.returncode == 0, summarise(run)
    deploy = next(
        call
        for call in run.calls
        if call[0:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:7] == ["deploy", "trusted-router", "--region"]
    )
    assert deploy[deploy.index("--min") + 1] == "8"
    assert deploy[deploy.index("--min-instances") + 1] == "2"


def test_warm_primer_never_exceeds_a_cold_service_minimum(
    harness: DeployScriptHarness,
) -> None:
    """A cold region (service min below the primer) must not pay for primer
    instances its steady state never runs."""
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"TR_CLOUD_RUN_MIN_INSTANCES": "1"},
    )
    assert run.returncode == 0, summarise(run)
    deploy = next(
        call
        for call in run.calls
        if call[0:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:7] == ["deploy", "trusted-router", "--region"]
    )
    assert deploy[deploy.index("--min") + 1] == "1"
    assert deploy[deploy.index("--min-instances") + 1] == "1"

    tag_index = next(
        index
        for index, call in enumerate(run.calls)
        if "--update-tags=staged-probe=trusted-router-candidate" in call
    )
    warm_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[0:4] == ["gcloud", "run", "revisions", "describe"]
        and "trusted-router-candidate" in call
    )
    assert tag_index < warm_index
    assert not any("--remove-tags=staged-probe" in call for call in run.calls)


def test_gcp_failed_candidate_warm_restores_zero_traffic_capacity(
    harness: DeployScriptHarness,
) -> None:
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={"HARNESS_ROLLOUT_CANDIDATE_READY": "0"},
    )
    assert run.returncode != 0

    deploy = next(
        call
        for call in run.calls
        if call[0:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:7] == ["deploy", "trusted-router", "--region"]
    )
    assert deploy[deploy.index("--min-instances") + 1] == "2"
    tag_index = next(
        index
        for index, call in enumerate(run.calls)
        if "--update-tags=staged-probe=trusted-router-candidate" in call
    )
    restore_index = next(
        index
        for index, call in enumerate(run.calls)
        if "--remove-tags=staged-probe" in call
    )
    assert tag_index < restore_index


RESTRICTED_INGRESS = "internal-and-cloud-load-balancing"


def _combined_service_deploys(run: HarnessRun) -> list[tuple[int, list[str]]]:
    return [
        (index, call)
        for index, call in enumerate(run.calls)
        if call[0] == "gcloud" and call[3:6] == ["run", "deploy", "trusted-router"]
    ]


@pytest.mark.parametrize("no_traffic", ["0", "1"])
@pytest.mark.parametrize(
    "targets",
    [*((region,) for region in ROUTER_REGIONS), ROUTER_REGIONS],
    ids=[*ROUTER_REGIONS, "all-regions"],
)
def test_every_rollout_deploy_leaves_the_combined_service_load_balancer_only(
    harness: DeployScriptHarness, targets: tuple[str, ...], no_traffic: str,
) -> None:
    """2026-11-16: three regions sat at ingress `all` because no deploy set it.

    Each region starts at `all`, as us-east4, europe-west4 and
    southamerica-east1 did. The workflow deploys one region per process (the
    primary and each secondary) and an operator run deploys them together; in
    every case the deploy call itself carries the ingress, so no separate
    service update is added, and the warm reads the restricted value back and
    takes the capacity check instead of probing run.app.
    """
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={
            "TR_DEPLOY_TARGET_REGIONS": ",".join(targets),
            "TR_DEPLOY_NO_TRAFFIC": no_traffic,
            "HARNESS_ROLLOUT_INITIAL_INGRESS": "all",
        },
    )
    assert run.returncode == 0, summarise(run)
    deploys = _combined_service_deploys(run)
    assert sorted(call[call.index("--region") + 1] for _, call in deploys) == sorted(targets)
    for _, deploy in deploys:
        assert deploy.count("--ingress") == 1, deploy
        assert deploy[deploy.index("--ingress") + 1] == RESTRICTED_INGRESS
    assert run.rollout_ingress_state == {region: RESTRICTED_INGRESS for region in targets}
    # No second mutation of the service: the deploy call is the only writer.
    assert not [
        call for call in run.calls
        if call[0] == "gcloud" and "update" in call and "trusted-router" in call
        and "update-traffic" not in call
    ]
    assert not [call for call in run.calls if call[0] == "curl" and "run.app" in call[-1]]
    last_deploy = max(index for index, _ in deploys)
    readbacks = [
        index for index, call in enumerate(run.calls)
        if call[:4] == ["gcloud", "run", "services", "describe"]
        and "trusted-router" in call and "--format=json" in call and index > last_deploy
    ]
    assert len(readbacks) >= len(targets)
    if no_traffic == "1":
        first_warm_tag = next(
            index for index, call in enumerate(run.calls)
            if "--update-tags=staged-probe=trusted-router-candidate" in call
        )
        assert last_deploy < min(readbacks) < first_warm_tag


@pytest.mark.parametrize("no_traffic", ["0", "1"])
def test_rollout_stops_when_a_deploy_leaves_the_service_reachable_around_the_balancer(
    harness: DeployScriptHarness, no_traffic: str,
) -> None:
    """A deploy whose ingress did not take stops the rollout before the warm
    tags the candidate, before any traffic moves and before run.app is probed."""
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={
            "TR_DEPLOY_NO_TRAFFIC": no_traffic,
            "HARNESS_ROLLOUT_INITIAL_INGRESS": "all",
            "HARNESS_ROLLOUT_IGNORE_INGRESS": "1",
        },
    )
    assert run.returncode != 0
    assert (
        "trusted-router in us-central1 has ingress all after a deploy that set "
        f"{RESTRICTED_INGRESS}"
    ) in run.stderr, summarise(run)
    deploy_index = _combined_service_deploys(run)[-1][0]
    after = run.calls[deploy_index + 1:]
    assert not [call for call in after if "update-traffic" in call], after
    assert not [call for call in after if call[0] == "curl"], after
    # A read that succeeds and shows another value is not retried.
    assert len(_ingress_readbacks(run)) == 1, after
    assert not [call for call in after if call[0] == "sleep"], after


def _ingress_readbacks(run: HarnessRun) -> list[list[str]]:
    """The service describes between the last deploy and the first traffic or
    tag change after it: the rollout's ingress read-back."""
    start = _combined_service_deploys(run)[-1][0] + 1
    readbacks: list[list[str]] = []
    for call in run.calls[start:]:
        if "update-traffic" in call or any(arg.startswith("--update-tags=") for arg in call):
            break
        if call[:4] == ["gcloud", "run", "services", "describe"] and "--format=json" in call:
            readbacks.append(call)
    return readbacks


@pytest.mark.parametrize("no_traffic", ["0", "1"])
def test_rollout_retries_a_failed_ingress_read_back_a_bounded_number_of_times(
    harness: DeployScriptHarness, no_traffic: str,
) -> None:
    """A transient describe error while the mutex is held must not fail the
    deploy: two failed reads, then a good one, and the rollout continues."""
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={
            "TR_DEPLOY_NO_TRAFFIC": no_traffic,
            "HARNESS_ROLLOUT_INITIAL_INGRESS": "all",
            "HARNESS_ROLLOUT_READBACK_FAILURES": "2",
        },
    )
    assert run.returncode == 0, summarise(run)
    assert len(_ingress_readbacks(run)) == 3
    deploy_index = _combined_service_deploys(run)[-1][0]
    assert [call for call in run.calls[deploy_index + 1:] if call[0] == "sleep"] == [
        ["sleep", "5"], ["sleep", "5"]
    ]
    assert run.rollout_ingress_state == {"us-central1": RESTRICTED_INGRESS}


@pytest.mark.parametrize("no_traffic", ["0", "1"])
def test_rollout_stops_when_the_ingress_read_back_keeps_failing(
    harness: DeployScriptHarness, no_traffic: str,
) -> None:
    """An ingress nobody could read is not an ingress that was enforced: after
    three failed reads the rollout stops before the warm, any traffic change
    or any run.app request."""
    run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={
            "TR_DEPLOY_NO_TRAFFIC": no_traffic,
            "HARNESS_ROLLOUT_READBACK_FAILURES": "99",
        },
    )
    assert run.returncode != 0
    assert (
        "could not read Cloud Run ingress for trusted-router in us-central1 after 3 attempts"
    ) in run.stderr, summarise(run)
    assert len(_ingress_readbacks(run)) == 3
    deploy_index = _combined_service_deploys(run)[-1][0]
    after = run.calls[deploy_index + 1:]
    assert not [call for call in after if "update-traffic" in call], after
    assert not [call for call in after if any(a.startswith("--update-tags=") for a in call)], after
    assert not [call for call in after if call[0] == "curl"], after


@pytest.mark.parametrize("ingress", ["all", "internal"])
def test_rollout_refuses_an_ingress_other_than_load_balancer_only_before_any_mutation(
    harness: DeployScriptHarness, ingress: str,
) -> None:
    run = harness.run(
        "scripts/deploy/rollout.sh", extra_env={"TR_CLOUD_RUN_INGRESS": ingress}
    )
    assert run.returncode != 0
    assert (
        "refusing rollout: TR_CLOUD_RUN_INGRESS must be internal-and-cloud-load-balancing"
    ) in run.stderr, summarise(run)
    # Only _lib.sh's project-number read ran; nothing was deployed or moved.
    cloud = [call for call in run.calls if call[0] in {"gcloud", "gc", "curl"}]
    assert cloud and all(call[3:5] == ["projects", "describe"] for call in cloud), cloud


@pytest.mark.parametrize(
    ("script", "cloud", "mutation_prefix"),
    (
        (
            "scripts/deploy/aws_eu_control_plane.sh",
            "aws",
            ("docker", "buildx", "build"),
        ),
        (
            "scripts/deploy/azure_control_plane.sh",
            "azure",
            ("az", "acr", "build"),
        ),
    ),
)
def test_operator_control_plane_holds_fleet_mutex_through_its_deploy(
    harness: DeployScriptHarness,
    script: str,
    cloud: str,
    mutation_prefix: tuple[str, ...],
) -> None:
    run = harness.run(script, verifier_rc=0)
    assert run.returncode == 0, summarise(run)

    create = next(
        index
        for index, call in enumerate(run.calls)
        if call[0:3] == ["gcloud", "storage", "cp"]
        and "--if-generation-match=0" in call
    )
    mutation = next(
        index
        for index, call in enumerate(run.calls)
        if tuple(call[: len(mutation_prefix)]) == mutation_prefix
    )
    gate = next(
        index
        for index, call in enumerate(run.calls)
        if call == ["verify_cloud_complete.sh", cloud]
    )
    release = next(
        index
        for index, call in enumerate(run.calls)
        if call[0:3] == ["gcloud", "storage", "cp"] and "--if-generation-match=1" in call
    )

    assert create < mutation < gate < release
    assert f"TR_DEPLOY_MUTEX_CLOUD={cloud}" in run.stdout


@pytest.mark.parametrize(
    ("script", "mutation_prefix"),
    (
        ("scripts/deploy/aws_eu_control_plane.sh", ("docker", "buildx", "build")),
        ("scripts/deploy/azure_control_plane.sh", ("az", "acr", "build")),
    ),
)
def test_operator_bake_gate_refusal_aborts_and_retains_failed_reservation(
    harness: DeployScriptHarness,
    script: str,
    mutation_prefix: tuple[str, ...],
) -> None:
    run = harness.run(script, omit_env=("TR_CLOUD_BAKE_OVERRIDE",))

    assert run.returncode != 0
    assert "serving commit: UNKNOWN" in run.stderr
    assert "fleet health: FAIL" in run.stderr
    assert not any(
        tuple(call[: len(mutation_prefix)]) == mutation_prefix for call in run.calls
    )
    assert not any(
        call[:3]
        in (
            ["aws", "apprunner", "create-service"],
            ["aws", "apprunner", "update-service"],
            ["az", "containerapp", "create"],
            ["az", "containerapp", "update"],
        )
        for call in run.calls
    )
    assert not any(call[:3] == ["gcloud", "storage", "rm"] for call in run.calls)
    assert any(call[:3] == ["gcloud", "storage", "cp"] and "--if-generation-match=1" in call
               for call in run.calls)


def test_harness_git_discovery_stops_at_the_harness_root(tmp_path: Path) -> None:
    """A harness root INSIDE a git checkout behaves exactly like one in /tmp.

    ``pytest --basetemp=.pytest-tmp`` from the repo root puts every mirror
    under the developer's checkout, and the mirror has no ``.git``. Git's
    repository discovery walks upward, so ``cloud_bake_gate.sh``'s
    ``git -C "$repo_root" fetch --quiet origin main`` found the REAL
    repository and fetched from its origin: over SSH it spawned the harness's
    stub ``ssh``, which does not speak the git protocol, and the two
    deadlocked until the subprocess timeout, leaving the fetch orphaned.

    The enclosing checkout here has one commit and an SSH-style origin at an
    unresolvable host, so a regression reproduces that hang rather than a
    quiet pass; the hang is bounded by ``timeout`` and reported with the
    calls recorded up to it.
    """

    def run_git(*args: str) -> str:
        return subprocess.run(  # noqa: S603 - fixed git operations in a temp repo
            [GIT, *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    enclosing = tmp_path / "checkout"
    run_git("init", "--initial-branch=main", str(enclosing))
    run_git("-C", str(enclosing), "config", "user.email", "enclosing@example.test")
    run_git("-C", str(enclosing), "config", "user.name", "Enclosing Checkout")
    (enclosing / "README").write_text("the developer's real checkout\n")
    run_git("-C", str(enclosing), "add", "README")
    run_git("-C", str(enclosing), "commit", "-q", "-m", "enclosing checkout commit")
    enclosing_head = run_git("-C", str(enclosing), "rev-parse", "--short", "HEAD")
    run_git(
        "-C", str(enclosing), "remote", "add", "origin",
        "git@harness.invalid:escape/never.git",
    )

    harness = DeployScriptHarness(enclosing / ".pytest-tmp" / "deploy-harness0")

    # Positive control for the setup: from the mirror, with no ceiling, git
    # does discover the enclosing checkout. Without this the assertions below
    # would also pass for a mirror that was never inside a repository.
    discovered = subprocess.run(  # noqa: S603 - fixed git operation in a temp repo
        [GIT, "-C", str(harness.mirror), "rev-parse", "--show-toplevel"],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
    ).stdout.strip()
    assert Path(discovered) == enclosing.resolve()

    try:
        run = harness.run(
            "scripts/deploy/aws_eu_control_plane.sh",
            omit_env=("TR_CLOUD_BAKE_OVERRIDE",),
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        recorded = "".join(
            log.read_text() for log in sorted(harness.root.glob("run-*/argv.log"))
        )
        pytest.fail(
            "git discovery escaped the harness into the enclosing checkout and the"
            f" script hung on its fetch: {exc}\nrecorded calls tail:\n{recorded[-2000:]}"
        )

    # The mirror is not a repository, so HEAD does not resolve ...
    assert "candidate: FAIL unable to resolve HEAD and commit metadata" in run.stderr
    assert f"CANDIDATE {enclosing_head}" not in run.stderr
    # ... the fetch fails at once for the documented reason ...
    assert "fatal: not a git repository" in run.stderr
    assert "git fetch origin main failed" in run.stderr
    # ... no transport was ever spawned ...
    assert not any(call[0] == "ssh" for call in run.calls), run.calls
    assert not any("git-upload-pack" in " ".join(call) for call in run.calls), run.calls
    # ... and the script went on to the gate's verdict, exactly as under /tmp.
    assert run.returncode != 0
    assert "serving commit: UNKNOWN" in run.stderr
    assert "fleet health: FAIL" in run.stderr


@pytest.mark.parametrize(
    ("script", "tag_name", "mutation_prefix"),
    (
        (
            "scripts/deploy/aws_eu_control_plane.sh",
            "TAG",
            ("docker", "buildx", "build"),
        ),
        (
            "scripts/deploy/azure_control_plane.sh",
            "IMAGE_TAG",
            ("az", "acr", "build"),
        ),
    ),
)
def test_operator_deploy_refuses_dirty_tree_after_gate(
    tmp_path: Path,
    script: str,
    tag_name: str,
    mutation_prefix: tuple[str, ...],
) -> None:
    isolated = DeployScriptHarness(tmp_path / f"dirty-{tag_name.lower()}")
    short_head = _initialize_bake_harness_repo(isolated)
    dirty = isolated.mirror / "dirty-after-bake-gate.txt"
    dirty.write_text("unvalidated\n", encoding="utf-8")

    run = isolated.run(
        script,
        omit_env=("TR_CLOUD_BAKE_OVERRIDE",),
        extra_env={
            "HARNESS_CLOUD_BAKE_SHA": short_head,
            "TR_CLOUD_BAKE_HOURS": "1",
            tag_name: short_head,
        },
    )

    assert run.returncode != 0
    assert "the gate validated HEAD; a dirty tree deploys unvalidated code" in run.stderr
    assert not any(
        tuple(call[: len(mutation_prefix)]) == mutation_prefix for call in run.calls
    )
    assert not any(call[:3] == ["gcloud", "storage", "rm"] for call in run.calls)
    assert any("--if-generation-match=1" in call for call in run.calls)


@pytest.mark.parametrize(
    ("script", "tag_name", "mutation_prefix"),
    (
        (
            "scripts/deploy/aws_eu_control_plane.sh",
            "TAG",
            ("docker", "buildx", "build"),
        ),
        (
            "scripts/deploy/azure_control_plane.sh",
            "IMAGE_TAG",
            ("az", "acr", "build"),
        ),
    ),
)
def test_operator_deploy_refuses_tag_that_does_not_match_validated_head(
    tmp_path: Path,
    script: str,
    tag_name: str,
    mutation_prefix: tuple[str, ...],
) -> None:
    isolated = DeployScriptHarness(tmp_path / f"tag-mismatch-{tag_name.lower()}")
    short_head = _initialize_bake_harness_repo(isolated)

    run = isolated.run(
        script,
        omit_env=("TR_CLOUD_BAKE_OVERRIDE",),
        extra_env={
            "HARNESS_CLOUD_BAKE_SHA": short_head,
            "TR_CLOUD_BAKE_HOURS": "1",
            tag_name: "deadbee",
        },
    )

    assert run.returncode != 0
    assert "does not match the validated short HEAD" in run.stderr
    assert not any(
        tuple(call[: len(mutation_prefix)]) == mutation_prefix for call in run.calls
    )
    assert not any(call[:3] == ["gcloud", "storage", "rm"] for call in run.calls)
    assert any("--if-generation-match=1" in call for call in run.calls)


@pytest.mark.parametrize(
    ("script", "tag_name", "message"),
    (
        (
            "scripts/deploy/aws_eu_control_plane.sh",
            "TAG",
            "not a git checkout: set TAG=<short-sha>",
        ),
        (
            "scripts/deploy/azure_control_plane.sh",
            "IMAGE_TAG",
            "not a git checkout: set IMAGE_TAG=<short-sha>",
        ),
    ),
)
def test_operator_deploy_tag_fallback_explains_non_git_checkout(
    harness: DeployScriptHarness,
    script: str,
    tag_name: str,
    message: str,
) -> None:
    run = harness.run(script, omit_env=(tag_name,))

    assert run.returncode != 0
    assert message in run.stderr


def test_azure_canary_app_cannot_target_production_side_door(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "azure-canary-production-guard")

    run = isolated.run(
        "scripts/deploy/azure_canary_app.sh",
        extra_env={"RG": "tr-azure", "APP": "tr-azure-vnet"},
    )

    assert run.returncode != 0
    assert "use scripts/deploy/azure_control_plane.sh" in run.stderr
    assert not any(call[0] == "az" for call in run.calls)


def test_every_deploy_script_parses_in_this_machine_s_shell() -> None:
    """`bash -n` over every deploy script, with whatever bash is here.

    Cheap, and it caught a real one: `aws_eu_clickhouse_drain_install.sh` built
    its next-steps text as `"$(cat <<'NEXT' ... )"`, and a heredoc nested inside
    a command substitution is a syntax error in bash 3.2 — /bin/bash on every
    macOS — the moment the BODY contains an apostrophe. The body said "step 9's
    output". So on a Mac the whole file failed to parse and did nothing at all,
    gate included, while CI on Linux bash 5 parsed it happily.

    What this proves is therefore shell-specific, and saying so is the point: on
    a modern bash it proves the scripts are well-formed there, and on an old one
    it proves they are runnable by the operator sitting in front of it. The
    class of defect only shows up on the second kind of machine, which is why
    the check runs the LOCAL shell rather than a pinned one.
    """
    for script in sorted((ROOT / "scripts").rglob("*.sh")):
        result = subprocess.run(  # noqa: S603
            ["bash", "-n", str(script)],  # noqa: S607
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"{script.relative_to(ROOT)} does not parse under "
            f"{subprocess.run(['bash', '--version'], capture_output=True, text=True).stdout.splitlines()[0]}"  # noqa: E501,S603,S607
            f":\n{result.stderr}"
        )


def test_the_registry_actually_binds_something() -> None:
    """If nothing is proven by execution, this file is decorative."""
    assert PROVEN, "no deploy script is proven by execution — the mechanism is disconnected"


def test_aws_observer_executes_bounded_capacity_tcp_health_and_waf_before_schedule(
    harness: DeployScriptHarness,
) -> None:
    run = harness.run("scripts/deploy/aws_eu_control_plane.sh", verifier_rc=0)
    assert run.returncode == 0, summarise(run)

    describe_scaling = [
        call
        for call in run.calls
        if call[:3] == ["aws", "apprunner", "describe-auto-scaling-configuration"]
    ]
    assert len(describe_scaling) == 1
    postcondition_queries = [
        call
        for call in run.calls
        if call[:3] == ["aws", "apprunner", "describe-service"]
        and any(
            field in " ".join(call)
            for field in (
                "AutoScalingConfigurationSummary",
                "HealthCheckConfiguration.Protocol",
            )
        )
    ]
    assert len(postcondition_queries) == 2
    service_updates = [
        call for call in run.calls if call[:3] == ["aws", "apprunner", "update-service"]
    ]
    assert len(service_updates) == 1
    service_config = service_updates[0][service_updates[0].index("--source-configuration") + 1]
    assert '"TR_SYNTHETIC_SCHEDULER_INTERVAL_SECONDS": "0"' in service_config
    assert '"TR_SYNTHETIC_RUN_DEADLINE_SECONDS": "240"' in service_config
    assert '"TR_REMEDIATOR_IN_PROCESS_ENABLED": "false"' in service_config
    assert '"TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_USER": "tr_control_read"' in service_config
    assert (
        '"TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD": '
        '"arn:aws:secretsmanager:eu-west-3:123456789012:secret:quill/tr-eu-clickhouse-read-password-harness"'
    ) in service_config
    clickhouse_secrets = [
        call for call in run.calls
        if call[:3] == ["aws", "secretsmanager", "describe-secret"]
        and "quill/tr-eu-clickhouse-read-password" in call
    ]
    assert len(clickhouse_secrets) == 1
    assert not any(
        call[:3] == ["aws", "secretsmanager", "get-secret-value"]
        and "quill/tr-eu-clickhouse-read-password" in call
        for call in run.calls
    )
    observer_secret_reads = [
        call
        for call in run.calls
        if call[:3] == ["aws", "secretsmanager", "get-secret-value"]
        and "quill/trustedrouter-observer-internal-token" in call
    ]
    assert len(observer_secret_reads) == 1
    legacy_secret_reads = [
        call
        for call in run.calls
        if call[:3] == ["aws", "secretsmanager", "get-secret-value"]
        and "quill/trustedrouter-internal-gateway-token" in call
    ]
    assert len(legacy_secret_reads) == 1
    assert not any(
        call[:3] == ["aws", "secretsmanager", "get-secret-value"]
        and "SecretString" not in " ".join(call)
        for call in run.calls
    )

    waf_attach_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[:3] == ["aws", "wafv2", "associate-web-acl"]
    )
    scheduler_rules = [
        (index, call)
        for index, call in enumerate(run.calls)
        if call[:3] == ["aws", "events", "put-rule"]
    ]
    assert len(scheduler_rules) == 1
    scheduler_index, scheduler_rule = scheduler_rules[0]
    assert scheduler_rule[scheduler_rule.index("--schedule-expression") + 1] == ("rate(2 minutes)")
    scheduler_targets = [call for call in run.calls if call[:3] == ["aws", "events", "put-targets"]]
    assert len(scheduler_targets) == 1
    targets = json.loads(scheduler_targets[0][scheduler_targets[0].index("--targets") + 1])
    assert len(targets) == 1
    assert targets[0]["DeadLetterConfig"] == {
        "Arn": "arn:aws:sqs:eu-west-3:330422590279:tr-eu-synthetic-dlq"
    }
    # The Input is owned by infra/aws_synthetic_monitoring.tf. This script has
    # no opinion about it: it reads the live value and passes the same bytes
    # back, after the rule exists and before it rewrites the target.
    input_reads = [
        (index, call)
        for index, call in enumerate(run.calls)
        if call[:3] == ["aws", "events", "list-targets-by-rule"]
    ]
    assert len(input_reads) == 1
    assert scheduler_index < input_reads[0][0] < run.calls.index(scheduler_targets[0])
    assert targets[0]["Input"] == '{"detach":true,"monitor_region":"eu-west-3","rotation_count":8}'
    (queue_policy_call,) = [
        call for call in run.calls if call[:3] == ["aws", "sqs", "set-queue-attributes"]
    ]
    queue_attributes = json.loads(
        queue_policy_call[queue_policy_call.index("--attributes") + 1]
    )
    queue_policy = json.loads(queue_attributes["Policy"])
    assert queue_policy["Statement"][0]["Principal"] == {
        "Service": "events.amazonaws.com"
    }
    assert queue_policy["Statement"][0]["Condition"] == {
        "ArnEquals": {
            "aws:SourceArn": "arn:aws:events:eu-west-3:330422590279:rule/tr-eu-synthetic-1min"
        }
    }
    dlq_role_policies = [
        call
        for call in run.calls
        if call[:3] == ["aws", "iam", "put-role-policy"]
        and "tr-eu-synthetic-dlq-send" in call
    ]
    assert len(dlq_role_policies) == 1
    role_policy = json.loads(
        dlq_role_policies[0][dlq_role_policies[0].index("--policy-document") + 1]
    )
    assert role_policy["Statement"][0]["Action"] == "sqs:SendMessage"
    assert role_policy["Statement"][0]["Resource"] == (
        "arn:aws:sqs:eu-west-3:330422590279:tr-eu-synthetic-dlq"
    )
    alarms = [
        call
        for call in run.calls
        if call[:3] == ["aws", "cloudwatch", "put-metric-alarm"]
    ]
    assert {call[call.index("--alarm-name") + 1] for call in alarms} == {
        "tr-eu-synthetic-failed-invocations",
        "tr-eu-synthetic-dlq-messages-visible",
    }
    failed_alarm = next(
        call for call in alarms if "tr-eu-synthetic-failed-invocations" in call
    )
    assert failed_alarm[failed_alarm.index("--metric-name") + 1] == "FailedInvocations"
    assert failed_alarm[failed_alarm.index("--evaluation-periods") + 1] == "3"
    assert failed_alarm[failed_alarm.index("--period") + 1] == "300"
    dlq_alarm = next(call for call in alarms if "tr-eu-synthetic-dlq-messages-visible" in call)
    assert (
        dlq_alarm[dlq_alarm.index("--metric-name") + 1]
        == "ApproximateNumberOfMessagesVisible"
    )
    assert all("--actions-enabled" in call for call in alarms)
    assert all(
        call[call.index("--alarm-actions") + 1]
        == "arn:aws:sns:eu-west-3:330422590279:tr-eu-synthetic-alarms"
        for call in alarms
    )
    assert waf_attach_index < scheduler_index


@pytest.mark.parametrize(
    "live_input",
    [
        # What is live today: the operator's state, mirrored by Terraform.
        '{"detach":true,"monitor_region":"eu-west-3","rotation_count":8}',
        # What will be live after a reviewed Terraform change re-enables the
        # pass. The script must carry THAT forward too: it is not the one that
        # decides, in either direction. Deliberately odd spacing and key order,
        # because a re-serialised value is a diff in the next Terraform plan.
        '{"rotation_count": 8, "run_remediator":true, "monitor_region":"eu-west-3","detach":true}',
        # Trailing newlines are what a text-mode read through $(...) loses.
        '{"detach":true,"monitor_region":"eu-west-3","rotation_count":8}\n\n',
    ],
)
def test_aws_observer_carries_the_terraform_owned_schedule_input_forward_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_input: str,
) -> None:
    script = "scripts/deploy/aws_eu_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = (
        (r"events list-targets-by-rule", live_schedule_targets(live_input)),
        *(r for r in fixture.responses if "list-targets-by-rule" not in r[0]),
    )
    monkeypatch.setitem(SCRIPT_FIXTURES, script, replace(fixture, responses=responses))
    isolated = DeployScriptHarness(tmp_path / "aws-live-input")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    (put_targets,) = [c for c in run.calls if c[:3] == ["aws", "events", "put-targets"]]
    (target,) = json.loads(put_targets[put_targets.index("--targets") + 1])
    assert target["Input"] == live_input
    # The script itself names no remediator flag any more.
    source = (ROOT / script).read_text(encoding="utf-8")
    assert '"run_remediator"' not in source


@pytest.mark.parametrize(
    ("live_targets", "expected_error"),
    [
        # The rule has no targets at all (the Terraform root was never applied).
        (live_schedule_targets(), "apply the Terraform root"),
        # It has a target, but not the observer's.
        (live_schedule_targets("{}", target_id="something-else"), "apply the Terraform root"),
        # The observer's target has no Input (an InputTransformer, say).
        (live_schedule_targets(None), "apply the Terraform root"),
        # Two targets claim the id: there is no single value to carry forward.
        (live_schedule_targets("{}", "{}"), "apply the Terraform root"),
        # Not something the observer could parse: refuse to re-assert it.
        (live_schedule_targets("[1, 2]"), "not a JSON object"),
        (live_schedule_targets("run_remediator=true"), "not a JSON object"),
    ],
)
def test_aws_observer_never_invents_a_schedule_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_targets: str,
    expected_error: str,
) -> None:
    script = "scripts/deploy/aws_eu_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = (
        (r"events list-targets-by-rule", live_targets),
        *(r for r in fixture.responses if "list-targets-by-rule" not in r[0]),
    )
    monkeypatch.setitem(SCRIPT_FIXTURES, script, replace(fixture, responses=responses))
    isolated = DeployScriptHarness(tmp_path / "aws-no-input")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert expected_error in run.stderr
    assert not any(c[:3] == ["aws", "events", "put-targets"] for c in run.calls)


def test_aws_observer_initial_create_reaches_running_postconditions_waf_and_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/aws_eu_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    service_arn = "arn:aws:apprunner:eu-west-3:330422590279:service/tr-eu/harness-service-id"
    responses = (
        (r"apprunner list-services", ""),
        (r"apprunner create-service", service_arn),
        *(
            response
            for response in fixture.responses
            if "apprunner list-services" not in response[0]
            and "apprunner create-service" not in response[0]
        ),
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, responses=responses),
    )
    isolated = DeployScriptHarness(tmp_path / "aws-initial-create")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    creates = [
        (index, call)
        for index, call in enumerate(run.calls)
        if call[:3] == ["aws", "apprunner", "create-service"]
    ]
    assert len(creates) == 1
    create_index, create = creates[0]
    assert not any(call[:3] == ["aws", "apprunner", "update-service"] for call in run.calls)
    assert create[create.index("--auto-scaling-configuration-arn") + 1].startswith(
        "arn:aws:apprunner:eu-west-3:330422590279:autoscalingconfiguration/tr-eu-observer-bounded/"
    )
    assert create[create.index("--health-check-configuration") + 1].startswith("Protocol=TCP")

    running_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[:3] == ["aws", "apprunner", "describe-service"]
        and "Service.Status" in " ".join(call)
    )
    scaling_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[:3] == ["aws", "apprunner", "describe-service"]
        and "AutoScalingConfigurationSummary" in " ".join(call)
    )
    health_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[:3] == ["aws", "apprunner", "describe-service"]
        and "HealthCheckConfiguration.Protocol" in " ".join(call)
    )
    waf_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[:3] == ["aws", "wafv2", "associate-web-acl"]
    )
    schedule_index = next(
        index for index, call in enumerate(run.calls) if call[:3] == ["aws", "events", "put-rule"]
    )
    assert create_index < running_index < scaling_index < health_index < waf_index
    assert waf_index < schedule_index
    assert run.gate_ran_for("aws")


@pytest.mark.parametrize(
    ("reported_status", "expected_error"),
    [
        ("OPERATION_IN_PROGRESS", "did not reach RUNNING"),
        ("UPDATE_FAILED", "FAILED: UPDATE_FAILED"),
    ],
)
def test_aws_observer_never_secures_or_schedules_a_non_running_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reported_status: str,
    expected_error: str,
) -> None:
    script = "scripts/deploy/aws_eu_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = (
        (r"apprunner describe-service.*Service\.Status", reported_status),
        *(response for response in fixture.responses if "Service\\.Status" not in response[0]),
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, responses=responses),
    )
    isolated = DeployScriptHarness(tmp_path / "aws-not-running")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert expected_error in run.stderr
    assert not any(call[:3] == ["aws", "wafv2", "associate-web-acl"] for call in run.calls)
    assert not any(call[:3] == ["aws", "events", "put-rule"] for call in run.calls)


def test_aws_observer_rejects_reused_billing_gateway_credential_before_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/aws_eu_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = (
        (r"get-secret-value.*trustedrouter-observer-internal-token", "same-token"),
        (r"get-secret-value.*trustedrouter-internal-gateway-token", "same-token"),
        *(
            response
            for response in fixture.responses
            if "secretsmanager get-secret-value" not in response[0]
        ),
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, responses=responses),
    )
    isolated = DeployScriptHarness(tmp_path / "aws-observer-token-reuse")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "must differ from the billing gateway token" in run.stderr
    assert not any(call[0] == "docker" for call in run.calls)
    assert not any(
        call[:3] in (["aws", "apprunner", "create-service"], ["aws", "apprunner", "update-service"])
        for call in run.calls
    )
    assert not run.verifier_calls


def test_aws_observer_fails_closed_when_legacy_credential_cannot_be_inspected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/aws_eu_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            responses=tuple(
                response
                for response in fixture.responses
                if "trustedrouter-internal-gateway-token" not in response[0]
            ),
            failures=(
                r"^aws secretsmanager get-secret-value.*"
                r"trustedrouter-internal-gateway-token",
            ),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "aws-legacy-token-inspection-error")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "could not inspect the legacy billing gateway token" in run.stderr
    assert not any(call[0] == "docker" for call in run.calls)
    assert not any(
        call[:3] in (["aws", "apprunner", "create-service"], ["aws", "apprunner", "update-service"])
        for call in run.calls
    )
    assert not run.verifier_calls


@pytest.mark.parametrize(
    ("fixture_pattern", "drift_value", "query_fragment"),
    [
        (
            r"apprunner describe-service.*AutoScalingConfigurationSummary",
            "arn:aws:apprunner:eu-west-3:330422590279:autoscalingconfiguration/unbounded/1/drift",
            "AutoScalingConfigurationSummary",
        ),
        (
            r"apprunner describe-service.*HealthCheckConfiguration",
            "HTTP",
            "HealthCheckConfiguration.Protocol",
        ),
    ],
)
def test_aws_observer_stops_before_waf_and_schedule_on_each_live_postcondition_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fixture_pattern: str,
    drift_value: str,
    query_fragment: str,
) -> None:
    script = "scripts/deploy/aws_eu_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = (
        (fixture_pattern, drift_value),
        *(response for response in fixture.responses if query_fragment not in response[0]),
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, responses=responses),
    )
    isolated = DeployScriptHarness(tmp_path / query_fragment.replace(".", "-"))

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "expected" in run.stderr
    assert not any(call[:3] == ["aws", "wafv2", "associate-web-acl"] for call in run.calls)
    assert not any(call[:3] == ["aws", "events", "put-rule"] for call in run.calls)
    assert not run.verifier_calls


@pytest.mark.parametrize(
    ("script", "expected_max"),
    [
        ("scripts/deploy/azure_control_plane.sh", "1"),
        ("scripts/deploy/azure_canary_app.sh", "2"),
    ],
)
def test_azure_observer_executes_single_revision_bounded_http_scaling(
    tmp_path: Path,
    script: str,
    expected_max: str,
) -> None:
    isolated = DeployScriptHarness(tmp_path / f"azure-{expected_max}")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    mutations = [
        (index, call)
        for index, call in enumerate(run.calls)
        if call[:3]
        in (
            ["az", "containerapp", "update"],
            ["az", "containerapp", "create"],
        )
    ]
    assert len(mutations) == 1
    mutation_index, mutation = mutations[0]
    assert mutation[mutation.index("--min-replicas") + 1] == "1"
    assert mutation[mutation.index("--max-replicas") + 1] == expected_max
    assert mutation[mutation.index("--scale-rule-http-concurrency") + 1] == "10"
    mutation_text = " ".join(mutation)
    if script.endswith("azure_canary_app.sh"):
        assert "TR_SERVICE_SURFACE=public" in mutation_text
        assert "TR_ATTRIBUTION_COOKIE_SECRET=secretref:attribution-cookie-secret" in mutation_text
        assert "TR_INTERNAL_GATEWAY_TOKEN" not in mutation_text
        assert "TR_SYNTHETIC_MONITOR_API_KEY" not in mutation_text
        assert "TR_FEDERATION_" not in mutation_text
        assert "TR_GOOGLE_OAUTH_LOGIN_AVAILABLE=false" in mutation_text
        assert "TR_GITHUB_OAUTH_LOGIN_AVAILABLE=false" in mutation_text
        assert "TR_WALLET_LOGIN_AVAILABLE=false" in mutation_text
        remove_index = mutation.index("--remove-env-vars")
        retired = set(mutation[remove_index + 1 : mutation.index("--min-replicas")])
        assert {
            "TR_GOOGLE_CLIENT_ID",
            "TR_GOOGLE_CLIENT_SECRET",
            "TR_GOOGLE_OAUTH_REDIRECT_URL",
            "TR_GOOGLE_ALIAS_CREDENTIALS_JSON",
            "TR_GITHUB_CLIENT_ID",
            "TR_GITHUB_CLIENT_SECRET",
            "TR_GITHUB_OAUTH_REDIRECT_URL",
            "TR_GITHUB_ALIAS_CREDENTIALS_JSON",
        } == retired
        settings = _settings_from_containerapp_mutation(mutation)
        assert settings.service_surface == "public"
        assert settings.google_oauth_login_available is False
        assert settings.github_oauth_login_available is False
        assert settings.google_client_secret is None
        assert settings.github_client_secret is None
    else:
        assert "TR_SERVICE_SURFACE=observer" in mutation_text
        assert "TR_OBSERVER_INTERNAL_TOKEN=secretref:observer-token" in mutation_text
        assert "TR_SYNTHETIC_SCHEDULER_INTERVAL_SECONDS=120" in mutation_text
        assert "TR_REMEDIATOR_IN_PROCESS_ENABLED=true" in mutation_text
        assert "TR_REMEDIATOR_MODE=observe" in mutation_text
        remove_index = mutation.index("--remove-env-vars")
        set_index = mutation.index("--set-env-vars")
        configured_text = " ".join(mutation[set_index + 1 : remove_index])
        assert "TR_INTERNAL_GATEWAY_TOKEN" not in configured_text
        assert "TR_FEDERATION_" not in configured_text
        retired = set(mutation[remove_index + 1 : mutation.index("--min-replicas")])
        assert {
            "TR_INTERNAL_GATEWAY_TOKEN",
            "TR_FEDERATION_HOME_TOKEN",
            "TR_FEDERATION_SETTLEMENT_HOME_TOKEN",
        } <= retired

    set_mode_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[:4] == ["az", "containerapp", "revision", "set-mode"]
    )
    assert mutation_index < set_mode_index
    assert run.calls[set_mode_index][run.calls[set_mode_index].index("--mode") + 1] == "single"
    postcondition_indices = [
        index
        for index, call in enumerate(run.calls)
        if call[:3] == ["az", "containerapp", "show"]
        and any(
            field in " ".join(call)
            for field in (
                "activeRevisionsMode",
                "template.scale.maxReplicas",
                "concurrentRequests",
            )
        )
    ]
    assert len(postcondition_indices) == 3
    assert all(index > set_mode_index for index in postcondition_indices)


@pytest.mark.parametrize(
    ("script", "rg_name", "app_name", "password_file", "expected_max"),
    [
        (
            "scripts/deploy/azure_control_plane.sh",
            # Resource group and app name are no longer the same string. The
            # container app is tr-azure-vnet inside resource group tr-azure;
            # the pre-vnet name has not existed since the VNet migration, and
            # this fixture asserting `-g tr-azure -n tr-azure` is why the
            # script could target a nonexistent app with every deploy test
            # still green -- the harness faked the name the script asked for
            # rather than the one Azure has.
            "tr-azure",
            "tr-azure-vnet",
            ".config/tr-azure/pgpw",
            "1",
        ),
        (
            "scripts/deploy/azure_canary_app.sh",
            "tr-canary",
            "tr-canary",
            ".config/tr-canary/pgpw",
            "2",
        ),
    ],
)
def test_azure_observer_initial_create_is_bounded_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    rg_name: str,
    app_name: str,
    password_file: str,
    expected_max: str,
) -> None:
    fixture = SCRIPT_FIXTURES[script]
    home_files = {**fixture.home_files, password_file: "harness-db-password\n"}
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            home_files=home_files,
            responses=(
                # A genuine first run: the resource group is empty. The
                # preflight distinguishes "nothing deployed yet, create it"
                # from "something else is already the deployment here" by
                # listing the group, and the harness answers unknown commands
                # with "stub-output", which would read as a phantom app.
                (r"^az containerapp list -g \S+ --query", ""),
                *fixture.responses,
            ),
            failures=(rf"^az containerapp show -g {rg_name} -n {app_name}$",),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / f"azure-create-{expected_max}")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    creates = [call for call in run.calls if call[:3] == ["az", "containerapp", "create"]]
    assert len(creates) == 1
    assert not any(call[:3] == ["az", "containerapp", "update"] for call in run.calls)
    create = creates[0]
    create_index = run.calls.index(create)
    assert create[create.index("--min-replicas") + 1] == "1"
    assert create[create.index("--max-replicas") + 1] == expected_max
    assert create[create.index("--scale-rule-http-concurrency") + 1] == "10"
    if script.endswith("azure_canary_app.sh"):
        create_text = " ".join(create)
        assert "TR_SERVICE_SURFACE=public" in create_text
        assert "TR_ATTRIBUTION_COOKIE_SECRET=secretref:attribution-cookie-secret" in create_text
        attribution_secrets = [
            argument for argument in create if argument.startswith("attribution-cookie-secret=")
        ]
        assert len(attribution_secrets) == 1
        assert len(attribution_secrets[0].partition("=")[2]) == 64
        assert "TR_INTERNAL_GATEWAY_TOKEN" not in create_text
        assert "TR_SYNTHETIC_MONITOR_API_KEY" not in create_text
        assert "TR_FEDERATION_" not in create_text
        assert "TR_GOOGLE_OAUTH_LOGIN_AVAILABLE=false" in create_text
        assert "TR_GITHUB_OAUTH_LOGIN_AVAILABLE=false" in create_text
        assert "TR_WALLET_LOGIN_AVAILABLE=false" in create_text
        settings = _settings_from_containerapp_mutation(create)
        assert settings.service_surface == "public"
        assert settings.wallet_signin_href == "https://trustedrouter.com/?reason=signin"
        assert settings.google_oauth_login_available is False
        assert settings.github_oauth_login_available is False
    else:
        create_text = " ".join(create)
        assert "TR_SERVICE_SURFACE=observer" in create_text
        assert "TR_OBSERVER_INTERNAL_TOKEN=secretref:observer-token" in create_text
        assert any(argument.startswith("observer-token=") for argument in create)
        assert "TR_INTERNAL_GATEWAY_TOKEN" not in create_text
        assert "TR_FEDERATION_" not in create_text
    set_mode_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[:4] == ["az", "containerapp", "revision", "set-mode"]
    )
    postcondition_indices = [
        index
        for index, call in enumerate(run.calls)
        if call[:3] == ["az", "containerapp", "show"]
        and any(
            field in " ".join(call)
            for field in (
                "activeRevisionsMode",
                "template.scale.maxReplicas",
                "concurrentRequests",
            )
        )
    ]
    assert len(postcondition_indices) == 3
    assert create_index < set_mode_index
    assert all(index > set_mode_index for index in postcondition_indices)
    if script.endswith("azure_control_plane.sh"):
        assert run.gate_ran_for("azure")


def test_azure_observer_refuses_to_drop_its_only_synthetic_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/azure_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            env={**fixture.env, "SYNTHETIC_INTERVAL_SECONDS": "0"},
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "azure-no-synthetic-owner")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "no external synthetic owner" in run.stderr
    assert not run.calls
    assert not run.verifier_calls


def _azure_without_analytics_discovery(fixture: ScriptFixture) -> ScriptFixture:
    discovery_fragments = (
        "vm list-ip-addresses",
        "keyvault secret show.*tr-azure-clickhouse-read-password",
        "identity show.*tr-azure-clickhouse-identity",
    )
    return replace(
        fixture,
        responses=(
            (r"vm list-ip-addresses.*tr-azure-clickhouse-1", ""),
            (
                r"keyvault secret show.*tr-azure-clickhouse-read-password.*--query id",
                "",
            ),
            (
                r"identity show.*tr-azure-clickhouse-identity.*--query id",
                "",
            ),
            *(
                response
                for response in fixture.responses
                if not any(fragment in response[0] for fragment in discovery_fragments)
            ),
        ),
    )


def _azure_control_plane_update(run: HarnessRun) -> list[str]:
    updates = [call for call in run.calls if call[:3] == ["az", "containerapp", "update"]]
    assert len(updates) == 1, summarise(run)
    return updates[0]


def _azure_update_env(update: list[str]) -> dict[str, str]:
    start = update.index("--set-env-vars") + 1
    end = update.index("--remove-env-vars")
    return {
        argument.partition("=")[0]: argument.partition("=")[2]
        for argument in update[start:end]
        if "=" in argument
    }


def test_azure_observer_emits_the_discovered_operational_analytics_env(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "azure-analytics-discovered")

    run = isolated.run("scripts/deploy/azure_control_plane.sh", verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    update = _azure_control_plane_update(run)
    env = _azure_update_env(update)
    assert {
        name: env[name]
        for name in (
            "TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED",
            "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL",
            "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_USER",
            "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_DATABASE",
            "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD",
        )
    } == {
        "TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED": "true",
        "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL": "http://10.61.3.4:8123",
        "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_USER": "tr_control_read",
        "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_DATABASE": "default",
        "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD": "secretref:clickhouse-password",
    }

    identity_assign = next(
        call
        for call in run.calls
        if call[:4] == ["az", "containerapp", "identity", "assign"]
    )
    secret_set = next(
        call for call in run.calls if call[:4] == ["az", "containerapp", "secret", "set"]
    )
    assert run.calls.index(identity_assign) < run.calls.index(secret_set) < run.calls.index(update)
    clickhouse_reference = next(
        argument for argument in secret_set if argument.startswith("clickhouse-password=")
    )
    assert clickhouse_reference == (
        "clickhouse-password=keyvaultref:https://trquillkv.vault.azure.net/"
        "secrets/tr-azure-clickhouse-read-password/harness-version,identityref:/subscriptions/"
        "harness/resourceGroups/tr-azure/providers/Microsoft.ManagedIdentity/"
        "userAssignedIdentities/tr-azure-clickhouse-identity"
    )


def test_azure_observer_refuses_missing_analytics_discovery_before_any_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/azure_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        _azure_without_analytics_discovery(fixture),
    )
    isolated = DeployScriptHarness(tmp_path / "azure-analytics-undiscoverable")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "expects_outbox=True" in run.stderr
    assert "tr-azure-clickhouse-1" in run.stderr
    assert "trquillkv" in run.stderr
    assert "az vm list-ip-addresses -g tr-azure -n tr-azure-clickhouse-1" in run.stderr
    assert "az keyvault secret show --vault-name trquillkv" in run.stderr
    mutating_prefixes = (
        ["az", "acr", "build"],
        ["az", "acr", "import"],
        ["az", "containerapp", "identity", "assign"],
        ["az", "containerapp", "secret", "set"],
        ["az", "containerapp", "update"],
        ["az", "containerapp", "create"],
        ["az", "containerapp", "revision", "set-mode"],
        ["az", "postgres", "flexible-server", "firewall-rule"],
        ["gcloud", "dns"],
        ["psql"],
    )
    assert not any(
        call[: len(prefix)] == prefix for call in run.calls for prefix in mutating_prefixes
    ), summarise(run)
    assert not run.verifier_calls


def test_azure_observer_missing_analytics_requires_an_explicit_operator_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/azure_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        _azure_without_analytics_discovery(fixture),
    )
    isolated = DeployScriptHarness(tmp_path / "azure-analytics-explicit-opt-out")

    run = isolated.run(
        script,
        verifier_rc=0,
        extra_env={"AZURE_ANALYTICS_OPERATOR_DECISION": "disable"},
    )

    assert run.returncode == 0, summarise(run)
    update = _azure_control_plane_update(run)
    env = _azure_update_env(update)
    assert env["TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED"] == "false"
    assert env["TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL"] == ""
    assert "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD" not in env
    removed = update[
        update.index("--remove-env-vars") + 1 : update.index("--min-replicas")
    ]
    assert "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD" in removed
    assert "operator explicitly decided to disable Azure analytics" in run.stderr


def test_azure_observer_keeps_all_retired_private_env_names_absent(tmp_path: Path) -> None:
    isolated = DeployScriptHarness(tmp_path / "azure-retired-env-absent")

    run = isolated.run("scripts/deploy/azure_control_plane.sh", verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    update = _azure_control_plane_update(run)
    env = _azure_update_env(update)
    retired = {
        "TR_INTERNAL_GATEWAY_TOKEN",
        "TR_FEDERATION_HOME_TOKEN",
        "TR_FEDERATION_SETTLEMENT_HOME_TOKEN",
        "TR_FEDERATION_DEFERRED_SETTLEMENT_ENABLED",
        "TR_FEDERATION_HOME_BASE_URL",
    }
    assert retired.isdisjoint(env)
    removed = set(
        update[update.index("--remove-env-vars") + 1 : update.index("--min-replicas")]
    )
    assert retired <= removed


@pytest.mark.parametrize("cloud", ["aws_eu", "azure"])
def test_control_plane_clickhouse_password_never_enters_argv_or_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloud: str,
) -> None:
    password = "harness-clickhouse-password-S3CR3T"  # noqa: S105 - leak canary
    script = f"scripts/deploy/{cloud}_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(SCRIPT_FIXTURES, script, replace(fixture, responses=(
        (r"secretsmanager get-secret-value.*clickhouse", password),
        (r"keyvault secret show.*clickhouse.*--query value", password),
        *fixture.responses,
    )))
    isolated = DeployScriptHarness(tmp_path / "analytics-password-isolation")

    run = isolated.run(
        script,
        verifier_rc=0,
        extra_env={"CLICKHOUSE_PASSWORD": password},
    )

    assert run.returncode == 0, summarise(run)
    observable = "\n".join((run.stdout, run.stderr, *("\t".join(call) for call in run.calls)))
    assert password not in observable
    assert hashlib.sha256(password.encode()).hexdigest() not in observable
    if cloud == "azure":
        key_vault_calls = [
            call for call in run.calls if call[:4] == ["az", "keyvault", "secret", "show"]
        ]
        assert len(key_vault_calls) == 1
        assert key_vault_calls[0][key_vault_calls[0].index("--query") + 1] == "id"
    else:
        assert not any(
            call[:3] == ["aws", "secretsmanager", "get-secret-value"]
            and any("clickhouse" in argument for argument in call)
            for call in run.calls
        )


def test_azure_canary_persists_a_missing_dedicated_attribution_secret_before_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/azure_canary_app.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = (
        (r"secret-name attribution-cookie-secret", ""),
        *fixture.responses,
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, responses=responses),
    )
    isolated = DeployScriptHarness(tmp_path / "azure-canary-attribution-migration")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    secret_set_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[:4] == ["az", "containerapp", "secret", "set"]
        and any(argument.startswith("attribution-cookie-secret=") for argument in call)
    )
    update_index = next(
        index
        for index, call in enumerate(run.calls)
        if call[:3] == ["az", "containerapp", "update"]
    )
    assert secret_set_index < update_index
    secret_set = run.calls[secret_set_index]
    stored = next(
        argument.partition("=")[2]
        for argument in secret_set
        if argument.startswith("attribution-cookie-secret=")
    )
    assert len(stored) == 64
    update_text = " ".join(run.calls[update_index])
    assert "TR_ATTRIBUTION_COOKIE_SECRET=secretref:attribution-cookie-secret" in update_text
    assert "TR_INTERNAL_GATEWAY_TOKEN" not in update_text
    assert "TR_FEDERATION_" not in update_text


def test_azure_canary_fails_closed_if_a_retired_oauth_credential_survives_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/azure_canary_app.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            responses=(
                (
                    r"containers\[0\]\.env\[\]\.name",
                    "TR_SERVICE_SURFACE\tTR_GOOGLE_CLIENT_SECRET\tTR_RELEASE",
                ),
                *fixture.responses,
            ),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "azure-canary-stale-oauth")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "public canary retains forbidden OAuth env TR_GOOGLE_CLIENT_SECRET" in run.stderr
    update = next(call for call in run.calls if call[:3] == ["az", "containerapp", "update"])
    remove_index = update.index("--remove-env-vars")
    assert "TR_GOOGLE_CLIENT_SECRET" in update[remove_index + 1 : update.index("--min-replicas")]
    assert not any(call[:4] == ["az", "containerapp", "revision", "set-mode"] for call in run.calls)
    assert not any(
        call[:3] == ["az", "containerapp", "show"] and "ingress.fqdn" in " ".join(call)
        for call in run.calls
    )


@pytest.mark.parametrize(
    "provider",
    ["GOOGLE", "GITHUB"],
)
def test_azure_canary_fails_closed_if_an_oauth_capability_flag_drifts_true(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    script = "scripts/deploy/azure_canary_app.sh"
    fixture = SCRIPT_FIXTURES[script]
    fixture_fragment = rf"TR_{provider}_OAUTH_LOGIN_AVAILABLE.*value"
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            responses=(
                (fixture_fragment, "true"),
                *(response for response in fixture.responses if provider not in response[0]),
            ),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / f"azure-canary-{provider.lower()}-capability-drift")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "public canary OAuth capability verification failed" in run.stderr
    assert f"{provider.lower()}=true" in run.stderr
    assert not any(call[:4] == ["az", "containerapp", "revision", "set-mode"] for call in run.calls)
    assert not any(
        call[:3] == ["az", "containerapp", "show"] and "ingress.fqdn" in " ".join(call)
        for call in run.calls
    )


@pytest.mark.parametrize("drifted", ["true", ""])
def test_azure_canary_fails_closed_unless_the_wallet_button_points_at_the_canonical_site(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drifted: str,
) -> None:
    script = "scripts/deploy/azure_canary_app.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            responses=(
                (r"TR_WALLET_LOGIN_AVAILABLE.*value", drifted),
                *(response for response in fixture.responses if "WALLET" not in response[0]),
            ),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / f"azure-canary-wallet-drift-{drifted or 'unset'}")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "public canary wallet capability verification failed" in run.stderr
    assert f"wallet={drifted or 'unset'}" in run.stderr
    assert not any(call[:4] == ["az", "containerapp", "revision", "set-mode"] for call in run.calls)


def test_azure_observer_rejects_a_live_legacy_private_env_after_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/azure_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            responses=(
                (
                    r"containers\[0\]\.env\[\]\.name",
                    "TR_SERVICE_SURFACE\nTR_INTERNAL_GATEWAY_TOKEN\nTR_RELEASE",
                ),
                *fixture.responses,
            ),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "azure-observer-stale-private-env")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "retains forbidden legacy env TR_INTERNAL_GATEWAY_TOKEN" in run.stderr
    assert not run.verifier_calls


def test_azure_observer_rejects_reused_billing_gateway_credential_before_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/azure_control_plane.sh"
    fixture = SCRIPT_FIXTURES[script]
    home_files = {
        **fixture.home_files,
        ".quill-secrets/trustedrouter-observer-internal-token": "same-token\n",
        ".quill-secrets/trustedrouter-internal-gateway-token": "same-token\n",
    }
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, home_files=home_files),
    )
    isolated = DeployScriptHarness(tmp_path / "azure-observer-token-reuse")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "must differ from the billing gateway token" in run.stderr
    assert not any(
        call[:3]
        in (
            ["az", "containerapp", "create"],
            ["az", "containerapp", "update"],
        )
        for call in run.calls
    )
    assert not any(call[:3] == ["az", "acr", "build"] for call in run.calls)
    assert not run.verifier_calls


@pytest.mark.parametrize(
    ("script", "fixture_fragment", "reported_value"),
    [
        (script, fixture_fragment, reported_value)
        for script in (
            "scripts/deploy/azure_control_plane.sh",
            "scripts/deploy/azure_canary_app.sh",
        )
        for fixture_fragment, reported_value in (
            ("activeRevisionsMode", "Multiple"),
            (r"template\.scale\.maxReplicas", "99"),
            ("concurrentRequests", "999"),
        )
    ],
)
def test_azure_surfaces_fail_closed_on_each_live_scaling_postcondition_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    fixture_fragment: str,
    reported_value: str,
) -> None:
    fixture = SCRIPT_FIXTURES[script]
    responses = (
        (fixture_fragment, reported_value),
        *(response for response in fixture.responses if fixture_fragment not in response[0]),
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, responses=responses),
    )
    isolated = DeployScriptHarness(tmp_path / f"azure-drift-{Path(script).stem}-{reported_value}")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "observer scale verification failed" in run.stderr
    assert reported_value in run.stderr
    assert not run.verifier_calls
    assert not any(
        call[:3] == ["az", "containerapp", "show"] and "ingress.fqdn" in " ".join(call)
        for call in run.calls
    )


def test_synthetic_jobs_execute_private_ingress_preflight_in_their_own_region(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "synthetic-private")

    run = isolated.run("scripts/deploy/synthetic.sh", verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    deploys = [
        (index, call)
        for index, call in enumerate(run.calls)
        if call[:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["jobs", "deploy"]
    ]
    assert len(deploys) == 6
    subnet_updates = [
        (index, call)
        for index, call in enumerate(run.calls)
        if call[:7]
        == [
            "gcloud",
            "--project",
            "quill-cloud-proxy",
            "compute",
            "networks",
            "subnets",
            "update",
        ]
    ]
    assert len(subnet_updates) == 6
    service_contract_reads = [
        (index, call)
        for index, call in enumerate(run.calls)
        if call[:6]
        == [
            "gcloud",
            "--project",
            "quill-cloud-proxy",
            "run",
            "services",
            "describe",
        ]
        and call[6] == "trusted-router-billing"
    ]
    assert len(service_contract_reads) == 6
    previous_deploy_index = -1
    for deploy_index, deploy in deploys:
        region = deploy[deploy.index("--region") + 1]
        deploy_text = " ".join(deploy)
        deployed_env = _cloud_run_job_env(deploy)
        assert deployed_env["TR_SERVICE_SURFACE"] == "observer"
        assert "TR_ALLOW_DEPLOYED_COMBINED_SURFACE" not in deployed_env
        assert "TR_RATE_LIMIT_ENABLED" not in deployed_env
        assert (
            "TR_OBSERVER_INTERNAL_TOKEN=trustedrouter-observer-internal-token:latest" in deploy_text
        )
        job_name = deploy[6]
        if job_name.startswith("trusted-router-stage-d-probe-"):
            assert (
                "TR_INTERNAL_GATEWAY_TOKEN=trustedrouter-internal-gateway-token:latest"
                in deploy_text
            )
        else:
            assert "TR_INTERNAL_GATEWAY_TOKEN" not in deploy_text
        assert "--set-secrets" in deploy
        assert "--update-secrets" not in deploy
        assert deploy[deploy.index("--network") + 1] == "default"
        assert deploy[deploy.index("--subnet") + 1] == "default"
        assert deploy[deploy.index("--vpc-egress") + 1] == "private-ranges-only"
        fresh_subnet_updates = [
            call
            for index, call in enumerate(run.calls[:deploy_index])
            if index > previous_deploy_index
            if call[:7]
            == [
                "gcloud",
                "--project",
                "quill-cloud-proxy",
                "compute",
                "networks",
                "subnets",
                "update",
            ]
        ]
        assert len(fresh_subnet_updates) == 1
        fresh_contract_reads = [
            call
            for index, call in enumerate(run.calls[:deploy_index])
            if index > previous_deploy_index
            if call[:6]
            == [
                "gcloud",
                "--project",
                "quill-cloud-proxy",
                "run",
                "services",
                "describe",
            ]
        ]
        assert len(fresh_contract_reads) == 1
        contract_read = fresh_contract_reads[0]
        assert contract_read[6] == "trusted-router-billing"
        assert contract_read[contract_read.index("--region") + 1] == region
        latest_preflight = fresh_subnet_updates[0]
        preflight_region = next(
            (
                latest_preflight[index + 1]
                if argument == "--region"
                else argument.removeprefix("--region=")
            )
            for index, argument in enumerate(latest_preflight)
            if argument == "--region" or argument.startswith("--region=")
        )
        assert preflight_region == region
        previous_deploy_index = deploy_index


_SOAK_JOB = "trusted-router-spend-lease-soak-us-central1"
_SOAK_SCHEDULER = f"{_SOAK_JOB}-every-minute"
#: Both scripts remove the retired soak schedule and job: the deploy runs the
#: image refresh for every release until the split billing service exists, so
#: a cleanup that lived only in synthetic.sh never ran in production.
_SYNTHETIC_SCRIPTS = (
    "scripts/deploy/synthetic.sh",
    "scripts/deploy/synthetic_image_refresh.sh",
)


def _run_synthetic(isolated: DeployScriptHarness, script: str) -> HarnessRun:
    # synthetic.sh requires the split billing service; the image refresh
    # refuses one (and the combined-surface bridge).
    omit_env: tuple[str, ...] = ()
    if script.endswith("synthetic_image_refresh.sh"):
        omit_env = ("TR_BILLING_SERVICE", "TR_ALLOW_DEPLOYED_COMBINED_SURFACE")
    return isolated.run(script, verifier_rc=0, omit_env=omit_env)


def _soak_calls(run: HarnessRun, *command: str) -> list[list[str]]:
    return [
        call
        for call in _gcloud_calls(run, *command)
        if _SOAK_JOB in call or _SOAK_SCHEDULER in call
    ]


@pytest.mark.parametrize("script", _SYNTHETIC_SCRIPTS, ids=("synthetic", "image_refresh"))
@pytest.mark.parametrize("typed_not_found", (False, True), ids=("actual_cli", "typed"))
def test_synthetic_deploy_leaves_the_absent_soak_job_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, typed_not_found: bool
) -> None:
    # The spend-lease soak job and its schedule are retired with the pilot;
    # Absence is their steady state. The deploy looks for both and, finding
    # neither, deploys, deletes, pauses and resumes nothing under that name.
    isolated = DeployScriptHarness(tmp_path / "synthetic-soak-absent")
    if typed_not_found:
        fixture = SCRIPT_FIXTURES[script]
        monkeypatch.setitem(
            SCRIPT_FIXTURES,
            script,
            replace(
                fixture,
                failures=tuple(
                    pattern
                    for pattern in fixture.failures
                    if not pattern.startswith("run jobs describe trusted-router-spend-lease-soak-")
                )
                + (
                    r"run jobs describe trusted-router-spend-lease-soak-"
                    "\tERROR: (gcloud.run.jobs.describe) NOT_FOUND: Job not found.",
                ),
            ),
        )

    run = _run_synthetic(isolated, script)

    assert run.returncode == 0, summarise(run)
    # Positive control: both existence checks ran, at the retired names.
    assert len(_soak_calls(run, "scheduler", "jobs", "describe")) == 1
    assert len(_soak_calls(run, "run", "jobs", "describe")) == 1
    assert not _soak_calls(run, "scheduler", "jobs", "delete")
    assert not _soak_calls(run, "run", "jobs", "delete")
    assert not _soak_calls(run, "run", "jobs", "deploy")
    assert not _gcloud_calls(run, "scheduler", "jobs", "pause")
    assert not _gcloud_calls(run, "scheduler", "jobs", "resume")


@pytest.mark.parametrize("script", _SYNTHETIC_SCRIPTS, ids=("synthetic", "image_refresh"))
def test_synthetic_deploy_deletes_a_surviving_soak_job_and_its_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
) -> None:
    fixture = SCRIPT_FIXTURES[script]
    # Both describes succeed: the retired job and schedule still exist.
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            failures=tuple(
                pattern for pattern in fixture.failures if "spend-lease-soak" not in pattern
            ),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "synthetic-soak-present")

    run = _run_synthetic(isolated, script)

    assert run.returncode == 0, summarise(run)
    (scheduler_delete,) = _soak_calls(run, "scheduler", "jobs", "delete")
    (job_delete,) = _soak_calls(run, "run", "jobs", "delete")
    assert scheduler_delete[6] == _SOAK_SCHEDULER
    assert scheduler_delete[scheduler_delete.index("--location") + 1] == "us-central1"
    assert job_delete[6] == _SOAK_JOB
    assert job_delete[job_delete.index("--region") + 1] == "us-central1"
    # The schedule goes before the job so a live cron never invokes a job
    # that has just been deleted.
    assert run.calls.index(scheduler_delete) < run.calls.index(job_delete)
    assert not _soak_calls(run, "run", "jobs", "deploy")
    assert not _gcloud_calls(run, "scheduler", "jobs", "pause")
    assert not _gcloud_calls(run, "scheduler", "jobs", "resume")


@pytest.mark.parametrize("script", _SYNTHETIC_SCRIPTS, ids=("synthetic", "image_refresh"))
def test_synthetic_deploy_aborts_before_deleting_when_a_soak_lookup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
) -> None:
    fixture = SCRIPT_FIXTURES[script]
    # The schedule lookup is denied (no NOT_FOUND in its answer) while the job
    # lookup succeeds. Nothing may be deleted: removing the job alone would
    # leave a live schedule invoking a job that no longer exists.
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            failures=(
                *(pattern for pattern in fixture.failures if "spend-lease-soak" not in pattern),
                r"scheduler jobs describe trusted-router-spend-lease-soak-"
                "\tERROR: (gcloud.scheduler.jobs.describe) PERMISSION_DENIED: "
                "Caller lacks cloudscheduler.jobs.get",
            ),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "synthetic-soak-denied")

    run = _run_synthetic(isolated, script)

    assert run.returncode != 0, summarise(run)
    assert "cannot read retired spend-lease soak scheduler" in run.stderr
    assert "PERMISSION_DENIED" in run.stderr
    assert len(_soak_calls(run, "scheduler", "jobs", "describe")) == 1
    assert not _soak_calls(run, "scheduler", "jobs", "delete")
    assert not _soak_calls(run, "run", "jobs", "delete")


@pytest.mark.parametrize("script", _SYNTHETIC_SCRIPTS, ids=("synthetic", "image_refresh"))
@pytest.mark.parametrize(
    "error",
    (
        "ERROR: (gcloud.run.jobs.describe) PERMISSION_DENIED: Caller lacks run.jobs.get",
        "ERROR: (gcloud.run.jobs.describe) UNAVAILABLE: Retry later",
        "ERROR: (gcloud.run.jobs.describe) Cannot find job [a-different-job].",
        "ERROR: (gcloud.run.jobs.describe) PERMISSION_DENIED: not NOT_FOUND",
        f"ERROR: (gcloud.scheduler.jobs.describe) Cannot find job [{_SOAK_JOB}].",
    ),
    ids=("denied", "transient", "wrong_job", "misleading_text", "wrong_service"),
)
def test_synthetic_deploy_aborts_before_deleting_when_soak_job_lookup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, error: str
) -> None:
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            failures=tuple(
                pattern for pattern in fixture.failures if "spend-lease-soak" not in pattern
            )
            + (r"run jobs describe trusted-router-spend-lease-soak-" + "\t" + error,),
        ),
    )
    run = _run_synthetic(DeployScriptHarness(tmp_path / "synthetic-soak-error"), script)

    assert run.returncode != 0, summarise(run)
    assert "cannot read retired spend-lease soak job" in run.stderr
    assert len(_soak_calls(run, "scheduler", "jobs", "describe")) == 1
    assert len(_soak_calls(run, "run", "jobs", "describe")) == 1
    assert not _soak_calls(run, "scheduler", "jobs", "delete")
    assert not _soak_calls(run, "run", "jobs", "delete")


def test_synthetic_deploy_requires_explicit_split_billing_service_before_any_gcloud_call(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "synthetic-no-split-service")

    run = isolated.run(
        "scripts/deploy/synthetic.sh",
        verifier_rc=0,
        omit_env=("TR_BILLING_SERVICE",),
    )

    assert run.returncode != 0
    assert "TR_BILLING_SERVICE is required" in run.stderr
    assert run.calls == []


def test_combined_synthetic_refresh_preserves_security_boundaries(tmp_path: Path) -> None:
    script = "scripts/deploy/synthetic_image_refresh.sh"
    isolated = DeployScriptHarness(tmp_path / "synthetic-image-refresh")

    run = isolated.run(
        script,
        verifier_rc=0,
        omit_env=("TR_BILLING_SERVICE", "TR_ALLOW_DEPLOYED_COMBINED_SURFACE"),
    )

    assert run.returncode == 0, summarise(run)
    updates = [
        call
        for call in run.calls
        if call[:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["jobs", "update"]
    ]
    assert [(call[6], call[call.index("--region") + 1]) for call in updates] == [
        ("trusted-router-synthetic-us-central1", "us-central1"),
        ("trusted-router-synthetic-europe-west4", "europe-west4"),
        ("trusted-router-throughput-us-central1", "us-central1"),
        ("trusted-router-image-generation-us-central1", "us-central1"),
        ("trusted-router-video-generation-us-central1", "us-central1"),
    ]
    assert not any(call[4:6] == ["jobs", "deploy"] for call in run.calls if len(call) > 5)
    for update in updates:
        update_text = " ".join(update)
        assert "--image" in update
        assert "--update-env-vars" in update
        assert "TR_RELEASE=1234567" in update_text
        env_update = update[update.index("--update-env-vars") + 1]
        assert env_update.startswith("^|^")
        assert "TR_REGIONS=us-central1,us-east4,europe-west4,us-west1" in env_update.split("|")
        assert "TR_STORAGE_BACKEND=spanner-clickhouse" in env_update.split("|")
        throughput = update[6] == "trusted-router-throughput-us-central1"
        health = update[6].startswith("trusted-router-synthetic-")
        assert ("TR_SYNTHETIC_MINUTE_ROTATION=true" in env_update.split("|")) == health
        assert ("TR_SYNTHETIC_THROUGHPUT_ROUTE_LIMIT=800" in env_update.split("|")) == throughput
        assert ("TR_SYNTHETIC_THROUGHPUT_ROUTES_PER_RUN=2" in env_update.split("|")) == throughput
        assert ("TR_SYNTHETIC_THROUGHPUT_MAX_TOKENS=2000" in env_update.split("|")) == throughput
        assert "TR_SYNTHETIC_THROUGHPUT_MINIMUM_OUTPUT_TOKENS" not in env_update
        assert ("TR_SYNTHETIC_THROUGHPUT_HOT_PER_RUN=0" in env_update.split("|")) == throughput
        removed = update[update.index("--remove-env-vars") + 1].split(",")
        assert ("TR_SYNTHETIC_THROUGHPUT_MINIMUM_OUTPUT_TOKENS" in removed) == throughput
        assert {"TR_BIGTABLE_INSTANCE_ID", "TR_BIGTABLE_GENERATION_TABLE", "TR_ANALYTICS_READ_MODE"} <= set(removed)
        assert "TR_OPERATOR_IDENTITIES" not in removed
        assert "southamerica-east1" not in env_update
        assert "--set-secrets" not in update
        assert "--update-secrets" not in update
        assert "--service-account" not in update
        assert "--network" not in update
        assert "--subnet" not in update
        assert "--vpc-egress" not in update
    for update in updates[:2]:
        assert (
            "TR_SYNTHETIC_CONTROL_PLANE_HEALTH_URL=https://trustedrouter.com"
            in " ".join(update)
        )
    # An image-only refresh owns no schedule for the jobs it refreshes: the
    # only scheduler it touches is the retired soak cron, and with that cron
    # absent it only looks for it.
    scheduler_calls = _gcloud_calls(run, "scheduler")
    assert scheduler_calls == _soak_calls(run, "scheduler", "jobs", "describe")
    assert len(scheduler_calls) == 1
    assert not _soak_calls(run, "run", "jobs", "update")


def _write_stateful_refresh_gcloud(harness: DeployScriptHarness) -> Path:
    stub = harness.write_script(
        "scripts/deploy/_test_refresh_gcloud.sh",
        r'''gcloud() {
  local record=gcloud arg
  for arg in "$@"; do
    arg="${arg//$'\n'/\\n}"
    arg="${arg//$'\t'/\\t}"
    record+=$'\t'"$arg"
  done
  printf '%s\n' "$record" >> "$HARNESS_ARGV_LOG"
  if [ -n "${REFRESH_ENV_LOG:-}" ]; then
    printf '%s\t%s\n' "${CLOUDSDK_CORE_LOG_HTTP-UNSET}" "$*" >> "$REFRESH_ENV_LOG"
  fi
  python3 - "$@" <<'PY'
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
if args[:1] == ["--project"] and len(args) >= 2:
    args = args[2:]

state_dir = Path(os.environ["REFRESH_STATE_DIR"])
state_dir.mkdir(parents=True, exist_ok=True)
mode = os.environ.get("REFRESH_AFTER_MODE", "apply")
before_text = Path(os.environ["REFRESH_BEFORE_FILE"]).read_text(encoding="utf-8")

def opt(name: str) -> str | None:
    prefix = name + "="
    for i, a in enumerate(args):
        if a.startswith(prefix):
            return a[len(prefix):]
        if a == name and i + 1 < len(args):
            return args[i + 1]
    return None

if args[:2] == ["projects", "describe"]:
    print("44325983244")
elif args[:4] == ["artifacts", "docker", "images", "describe"]:
    print("ok")
elif args[:3] == ["scheduler", "jobs", "describe"]:
    print(f"ERROR: (gcloud.scheduler.jobs.describe) NOT_FOUND: {args[3]}", file=sys.stderr)
    raise SystemExit(1)
elif args[:3] == ["run", "jobs", "describe"]:
    job = args[3]
    if "spend-lease-soak" in job:
        print(f"ERROR: (gcloud.run.jobs.describe) Cannot find job [{job}].", file=sys.stderr)
        raise SystemExit(1)
    if "async-settle-shadow-probe" in job:
        print(f"ERROR: (gcloud.run.jobs.describe) NOT_FOUND: {job}", file=sys.stderr)
        raise SystemExit(1)
    state_file = state_dir / f"{job}.json"
    print(state_file.read_text(encoding="utf-8") if state_file.exists() else before_text)
elif args[:3] == ["run", "jobs", "update"]:
    job = args[3]
    state_file = state_dir / f"{job}.json"
    doc = json.loads(state_file.read_text(encoding="utf-8") if state_file.exists() else before_text)
    pod_spec = doc["spec"]["template"]["spec"]["template"]["spec"]
    container = pod_spec["containers"][0]
    env = list(container.get("env", []))
    removals = [x for x in (opt("--remove-env-vars") or "").split(",") if x]
    # Model gcloud applying literal removals before secret updates.
    env = [e for e in env if not (e.get("name") in removals and "valueFrom" not in e)]
    updates = [x for x in (opt("--update-secrets") or "").split(",") if x]
    for item in updates:
        env_name, ref = item.split("=", 1)
        secret_name, secret_key = ref.rsplit(":", 1)
        if any(e.get("name") == env_name and "valueFrom" not in e for e in env):
            print(f"ERROR: type conflict updating secret {env_name}", file=sys.stderr)
            raise SystemExit(1)
        env = [e for e in env if e.get("name") != env_name]
        env.append({
            "name": env_name,
            "valueFrom": {"secretKeyRef": {"name": secret_name, "key": secret_key}},
        })
    if mode == "still-plain":
        env = [e for e in env if e.get("name") != "TR_OPERATOR_IDENTITIES"]
        env.append({"name": "TR_OPERATOR_IDENTITIES", "value": "ops-pre-migration@example.com"})
    elif mode == "both-plain-and-secret":
        env.append({"name": "TR_OPERATOR_IDENTITIES", "value": "ops-pre-migration@example.com"})
    elif mode == "wrong-secret":
        env = [e for e in env if e.get("name") != "TR_OPERATOR_IDENTITIES"]
        env.append({"name": "TR_OPERATOR_IDENTITIES", "valueFrom": {"secretKeyRef": {"name": "other-secret", "key": "latest"}}})
    elif mode == "wrong-key":
        env = [e for e in env if e.get("name") != "TR_OPERATOR_IDENTITIES"]
        env.append({"name": "TR_OPERATOR_IDENTITIES", "valueFrom": {"secretKeyRef": {"name": "trustedrouter-operator-identities", "key": "1"}}})
    elif mode == "dropped-other-secret":
        env = [e for e in env if e.get("name") != "TR_OPERATOR_TOKEN"]
    elif mode == "added-extra-secret":
        env.append({"name": "EXTRA_SECRET", "valueFrom": {"secretKeyRef": {"name": "extra-secret", "key": "latest"}}})
    elif mode == "changed-service-account":
        pod_spec["serviceAccountName"] = "other@example.com"
    if "REFRESH_AFTER_EXEC_ANNOTATIONS" in os.environ:
        doc.setdefault("spec", {}).setdefault("template", {}).setdefault("metadata", {})[
            "annotations"
        ] = json.loads(os.environ["REFRESH_AFTER_EXEC_ANNOTATIONS"])
    container["env"] = env
    state_file.write_text(json.dumps(doc), encoding="utf-8")
else:
    print(f"unexpected gcloud call: {args}", file=sys.stderr)
    raise SystemExit(1)
PY
}
''',
    )
    return harness.mirror / stub


def test_combined_synthetic_refresh_migrates_plain_operator_identities(
    harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    stub_path = _write_stateful_refresh_gcloud(harness)
    before_file = tmp_path / "before.json"
    before_file.write_text(SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON, encoding="utf-8")
    state_dir = tmp_path / "state"
    env_log = tmp_path / "env.log"
    run = harness.run(
        "scripts/deploy/synthetic_image_refresh.sh",
        omit_env=("TR_BILLING_SERVICE", "TR_ALLOW_DEPLOYED_COMBINED_SURFACE"),
        extra_env={
            "BASH_ENV": str(stub_path),
            "REFRESH_BEFORE_FILE": str(before_file),
            "REFRESH_STATE_DIR": str(state_dir),
            "REFRESH_AFTER_MODE": "apply",
            "REFRESH_ENV_LOG": str(env_log),
            "CLOUDSDK_CORE_LOG_HTTP": "true",
        },
    )
    assert run.returncode == 0, summarise(run)
    updates = [call for call in run.calls if call[3:6] == ["run", "jobs", "update"]]
    assert len(updates) == 5, updates
    for update in updates:
        removed = update[update.index("--remove-env-vars") + 1].split(",")
        assert "TR_OPERATOR_IDENTITIES" in removed, update
        assert "--update-secrets" in update, update
        assert update.index("--remove-env-vars") < update.index("--update-secrets")
        assert _cloud_run_secrets(update, "--update-secrets") == {
            "TR_OPERATOR_IDENTITIES": "trustedrouter-operator-identities:latest",
        }
        assert "--set-secrets" not in update
        assert "TR_OPERATOR_IDENTITIES" not in update[update.index("--update-env-vars") + 1]
        final_doc = json.loads((state_dir / f"{update[6]}.json").read_text(encoding="utf-8"))
        final_env = final_doc["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["env"]
        assert {
            e["name"]: e["valueFrom"]["secretKeyRef"] for e in final_env if "valueFrom" in e
        } == {
            "TR_INTERNAL_GATEWAY_TOKEN": {"name": "trustedrouter-internal-gateway-token", "key": "latest"},
            "TR_OPERATOR_TOKEN": {"name": "trustedrouter-operator-token", "key": "latest"},
            "TR_OPERATOR_IDENTITIES": {"name": "trustedrouter-operator-identities", "key": "latest"},
        }
    _assert_no_address_literal_in_calls(run, ["ops-pre-migration@example.com"])


@pytest.mark.parametrize(
    ("before_json", "after_mode"),
    [
        (SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON, "still-plain"),
        (SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON, "both-plain-and-secret"),
        (SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON, "wrong-secret"),
        (SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON, "wrong-key"),
        (SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON, "dropped-other-secret"),
        (SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON, "added-extra-secret"),
        (SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON, "changed-service-account"),
        (_SYNTHETIC_COMBINED_JOB_JSON, "wrong-secret"),
    ],
    ids=[
        "pre-still-plain",
        "pre-both-plain-and-secret",
        "pre-wrong-secret",
        "pre-wrong-key",
        "pre-dropped-other-secret",
        "pre-added-extra-secret",
        "pre-changed-service-account",
        "post-wrong-secret",
    ],
)
def test_combined_synthetic_refresh_rejects_unexpected_after_state(
    harness: DeployScriptHarness,
    tmp_path: Path,
    before_json: str,
    after_mode: str,
) -> None:
    stub_path = _write_stateful_refresh_gcloud(harness)
    before_file = tmp_path / "before.json"
    before_file.write_text(before_json, encoding="utf-8")
    run = harness.run(
        "scripts/deploy/synthetic_image_refresh.sh",
        omit_env=("TR_BILLING_SERVICE", "TR_ALLOW_DEPLOYED_COMBINED_SURFACE"),
        extra_env={
            "BASH_ENV": str(stub_path),
            "REFRESH_BEFORE_FILE": str(before_file),
            "REFRESH_STATE_DIR": str(tmp_path / "state"),
            "REFRESH_AFTER_MODE": after_mode,
        },
    )
    assert run.returncode != 0, (after_mode, summarise(run))
    assert "ops-pre-migration@example.com" not in run.stdout + run.stderr


def _real_v1_synthetic_job_doc(exec_annotations: dict[str, str]) -> dict[str, Any]:
    return {
        "apiVersion": "run.googleapis.com/v1",
        "kind": "Job",
        "metadata": {
            "name": "trusted-router-synthetic-us-central1",
            "namespace": "44325983244",
        },
        "spec": {
            "template": {
                "metadata": {"annotations": dict(exec_annotations)},
                "spec": {
                    "parallelism": 1,
                    "taskCount": 1,
                    "template": {
                        "spec": {
                            "maxRetries": 0,
                            "serviceAccountName": "44325983244-compute@developer.gserviceaccount.com",
                            "containers": [
                                {
                                    "image": "example.invalid/trusted-router:old",
                                    "env": [
                                        {"name": "TR_SERVICE_SURFACE", "value": "combined"},
                                        {
                                            "name": "TR_OPERATOR_TOKEN",
                                            "valueFrom": {
                                                "secretKeyRef": {
                                                    "name": "trustedrouter-operator-token",
                                                    "key": "latest",
                                                }
                                            },
                                        },
                                        {
                                            "name": "TR_OPERATOR_IDENTITIES",
                                            "valueFrom": {
                                                "secretKeyRef": {
                                                    "name": "trustedrouter-operator-identities",
                                                    "key": "latest",
                                                }
                                            },
                                        },
                                    ],
                                }
                            ],
                        }
                    },
                },
            }
        },
    }


_BASE_EXEC_ANNOTATIONS = {
    "run.googleapis.com/client-name": "gcloud",
    "run.googleapis.com/client-version": "590.0.0",
    "run.googleapis.com/execution-environment": "gen2",
    "run.googleapis.com/vpc-access-egress": "private-ranges-only",
    "run.googleapis.com/secrets": (
        "trustedrouter-operator-token:projects/44325983244/secrets/trustedrouter-operator-token"
    ),
}


@pytest.mark.parametrize(
    ("before_annotations", "after_annotations", "should_accept"),
    [
        (
            _BASE_EXEC_ANNOTATIONS,
            {**_BASE_EXEC_ANNOTATIONS, "run.googleapis.com/vpc-access-egress": "all-traffic"},
            False,
        ),
        (
            _BASE_EXEC_ANNOTATIONS,
            {k: v for k, v in _BASE_EXEC_ANNOTATIONS.items() if k != "run.googleapis.com/vpc-access-egress"},
            False,
        ),
        (
            _BASE_EXEC_ANNOTATIONS,
            {
                **_BASE_EXEC_ANNOTATIONS,
                "run.googleapis.com/secrets": (
                    "trustedrouter-operator-token:projects/99999/secrets/other"
                ),
            },
            False,
        ),
        (
            _BASE_EXEC_ANNOTATIONS,
            {**_BASE_EXEC_ANNOTATIONS, "run.googleapis.com/client-extra": "unexpected"},
            False,
        ),
        (
            _BASE_EXEC_ANNOTATIONS,
            {
                **_BASE_EXEC_ANNOTATIONS,
                "run.googleapis.com/client-name": "cloud-sdk",
                "run.googleapis.com/client-version": "591.0.0",
            },
            True,
        ),
        (
            _BASE_EXEC_ANNOTATIONS,
            {
                k: v
                for k, v in _BASE_EXEC_ANNOTATIONS.items()
                if k not in {"run.googleapis.com/client-name", "run.googleapis.com/client-version"}
            },
            True,
        ),
        (
            {
                k: v
                for k, v in _BASE_EXEC_ANNOTATIONS.items()
                if k not in {"run.googleapis.com/client-name", "run.googleapis.com/client-version"}
            },
            _BASE_EXEC_ANNOTATIONS,
            True,
        ),
    ],
    ids=[
        "changed-vpc-egress",
        "removed-vpc-egress",
        "changed-secret-location",
        "added-other-annotation",
        "changed-client-metadata",
        "removed-client-metadata",
        "added-client-metadata",
    ],
)
def test_combined_synthetic_refresh_checks_execution_template_annotations(
    harness: DeployScriptHarness,
    tmp_path: Path,
    before_annotations: dict[str, str],
    after_annotations: dict[str, str],
    should_accept: bool,
) -> None:
    stub_path = _write_stateful_refresh_gcloud(harness)
    before_file = tmp_path / "before.json"
    before_file.write_text(
        json.dumps(_real_v1_synthetic_job_doc(before_annotations)),
        encoding="utf-8",
    )
    run = harness.run(
        "scripts/deploy/synthetic_image_refresh.sh",
        omit_env=("TR_BILLING_SERVICE", "TR_ALLOW_DEPLOYED_COMBINED_SURFACE"),
        extra_env={
            "BASH_ENV": str(stub_path),
            "REFRESH_BEFORE_FILE": str(before_file),
            "REFRESH_STATE_DIR": str(tmp_path / "state"),
            "REFRESH_AFTER_MODE": "apply",
            "REFRESH_AFTER_EXEC_ANNOTATIONS": json.dumps(after_annotations),
        },
    )
    if should_accept:
        assert run.returncode == 0, summarise(run)
    else:
        assert run.returncode != 0, summarise(run)
        assert "identity, network, or secret bindings changed" in run.stderr, summarise(run)


def test_combined_synthetic_refresh_is_a_visible_release_gate() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text()
    rollout = workflow.split("\n  rollout-secondaries:\n", 1)[1].split(
        "\n  public-surface-companion:\n", 1
    )[0]
    synthetic_step = rollout.split(
        "- name: Deploy synthetic monitor Cloud Run Job", 1
    )[1].split("- name: Enforce Google Data Manager sharing disabled", 1)[0]

    assert "synthetic_image_refresh.sh" in synthetic_step
    assert "synthetic.sh" in synthetic_step
    assert "if:" not in synthetic_step
    assert "continue-on-error" not in synthetic_step
    assert "TR_ALLOW_DEPLOYED_COMBINED_SURFACE" not in synthetic_step
    assert "deploy_synthetic_monitor" not in workflow


def test_synthetic_combined_bridge_binds_operator_identities_as_secret_with_no_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/synthetic.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, env={**fixture.env, "TR_ALLOW_DEPLOYED_COMBINED_SURFACE": "true"}),
    )
    isolated = DeployScriptHarness(tmp_path / "synthetic-secret-ref")
    run = isolated.run(
        script,
        verifier_rc=0,
        omit_env=("TR_BILLING_SERVICE",),
        extra_env={"TR_OPERATOR_IDENTITIES": "ops@example.com"},
    )
    assert run.returncode == 0, summarise(run)
    deploys = [call for call in run.calls if call[3:6] == ["run", "jobs", "deploy"]]
    assert len(deploys) == 6
    for call in deploys:
        assert call.index("--set-env-vars") < call.index("--update-secrets")
        assert "TR_OPERATOR_IDENTITIES" not in _cloud_run_job_env(call)
        assert (
            _cloud_run_secrets(call, "--update-secrets")["TR_OPERATOR_IDENTITIES"]
            == "trustedrouter-operator-identities:latest"
        )
    assert not any(call[3:6] == ["run", "services", "describe"] for call in run.calls)
    assert not any(call[3:6] == ["run", "revisions", "describe"] for call in run.calls)
    _assert_no_address_literal_in_calls(run, ["ops@example.com"])


def test_synthetic_observer_mode_omits_operator_identities_and_emits_no_literal(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "synthetic-observer-secret-ref")
    run = isolated.run(
        "scripts/deploy/synthetic.sh",
        verifier_rc=0,
        extra_env={"TR_OPERATOR_IDENTITIES": "ops@example.com"},
    )
    assert run.returncode == 0, summarise(run)
    deploys = [call for call in run.calls if call[3:6] == ["run", "jobs", "deploy"]]
    assert deploys
    for call in deploys:
        assert "TR_OPERATOR_IDENTITIES" not in _cloud_run_job_env(call)
        assert "TR_OPERATOR_IDENTITIES" not in _cloud_run_secrets(call, "--set-secrets")
    _assert_no_address_literal_in_calls(run, ["ops@example.com"])


def test_synthetic_combined_bridge_restores_legacy_job_deploys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/synthetic.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            env={**fixture.env, "TR_ALLOW_DEPLOYED_COMBINED_SURFACE": "true"},
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "synthetic-combined-bridge")

    run = isolated.run(script, verifier_rc=0, omit_env=("TR_BILLING_SERVICE",))

    assert run.returncode == 0, summarise(run)
    deploys = [
        call
        for call in run.calls
        if call[:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["jobs", "deploy"]
    ]
    assert [(call[6], call[call.index("--region") + 1]) for call in deploys] == [
        ("trusted-router-synthetic-us-central1", "us-central1"),
        ("trusted-router-synthetic-europe-west4", "europe-west4"),
        ("trusted-router-stage-d-probe-us-central1", "us-central1"),
        ("trusted-router-throughput-us-central1", "us-central1"),
        ("trusted-router-image-generation-us-central1", "us-central1"),
        ("trusted-router-video-generation-us-central1", "us-central1"),
    ]
    assert not any(
        call[:6]
        == [
            "gcloud",
            "--project",
            "quill-cloud-proxy",
            "run",
            "services",
            "describe",
        ]
        for call in run.calls
    )
    assert not any(
        call[:5]
        == [
            "gcloud",
            "--project",
            "quill-cloud-proxy",
            "secrets",
            "describe",
        ]
        and call[5] == "trustedrouter-observer-internal-token"
        for call in run.calls
    )
    for deploy in deploys:
        deploy_text = " ".join(deploy)
        deployed_env = _cloud_run_job_env(deploy)
        region = deploy[deploy.index("--region") + 1]
        assert "https://trustedrouter.com/v1/internal/synthetic/" in deploy_text
        assert f"https://trusted-router-stub-output.{region}.run.app" not in deploy_text
        assert (
            "TR_INTERNAL_GATEWAY_TOKEN=trustedrouter-internal-gateway-token:latest" in deploy_text
        )
        assert "TR_OBSERVER_INTERNAL_TOKEN" not in deploy_text
        assert deployed_env["TR_SERVICE_SURFACE"] == "combined"
        health = deploy[6].startswith("trusted-router-synthetic-")
        assert (deployed_env.get("TR_SYNTHETIC_MINUTE_ROTATION") == "true") == health
        if health:
            assert deployed_env["TR_SYNTHETIC_RUNS_PER_INVOCATION"] == "1"
            assert int(deployed_env["TR_SYNTHETIC_ROTATION_PER_PASS"]) == 2
        assert deployed_env["TR_ALLOW_DEPLOYED_COMBINED_SURFACE"] == "true"
        assert deployed_env["TR_RATE_LIMIT_ENABLED"] == "false"
        assert "TR_BYOK_KMS_KEY_NAME=" in deploy_text
        assert "--update-secrets" in deploy
        assert "--set-secrets" not in deploy
        assert "--network" not in deploy
        assert "--subnet" not in deploy
        assert "--vpc-egress" not in deploy
        # The combined service is private behind the load balancer. Bridge jobs
        # reach token-protected ingest routes through that load balancer and must
        # not grow a private VPC path before the split service is active.
        assert not any(
            arg == flag or arg.startswith(f"{flag}=")
            for arg in deploy
            for flag in ("--network", "--subnet", "--vpc-egress", "--vpc-connector")
        ), " ".join(deploy)


def test_synthetic_combined_bridge_job_environment_constructs_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/synthetic.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            env={**fixture.env, "TR_ALLOW_DEPLOYED_COMBINED_SURFACE": "true"},
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "synthetic-combined-settings")

    run = isolated.run(script, verifier_rc=0, omit_env=("TR_BILLING_SERVICE",))

    assert run.returncode == 0, summarise(run)
    deploys = [
        call
        for call in run.calls
        if call[:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["jobs", "deploy"]
    ]
    assert len(deploys) == 6
    for deploy in deploys:
        settings_kwargs = _settings_kwargs_from_cloud_run_job(deploy)
        settings = Settings(**settings_kwargs)
        assert settings.environment == "worker"
        assert settings.service_surface == "combined"

        without_combined_opt_in = dict(settings_kwargs)
        without_combined_opt_in.pop("allow_deployed_combined_surface")
        with pytest.raises(
            ValidationError,
            match="TR_ALLOW_DEPLOYED_COMBINED_SURFACE",
        ):
            Settings(**without_combined_opt_in)

        without_gateway_token = dict(settings_kwargs)
        without_gateway_token.pop("internal_gateway_token")
        with pytest.raises(
            ValidationError,
            match="not fail-closed.*TR_INTERNAL_GATEWAY_TOKEN",
        ):
            Settings(**without_gateway_token)


@pytest.mark.parametrize(
    "service_json",
    [
        '{"metadata":{"name":"trusted-router-billing",'
        '"annotations":{"run.googleapis.com/ingress":'
        '"internal-and-cloud-load-balancing"}},'
        '"status":{"conditions":[{"type":"Ready","status":"False"}]},'
        '"spec":{"template":{"spec":{"containers":[{"env":[]}]}}}}',
        '{"metadata":{"name":"trusted-router-billing",'
        '"annotations":{"run.googleapis.com/ingress":"all"}},'
        '"status":{"conditions":[{"type":"Ready","status":"True"}]},'
        '"spec":{"template":{"spec":{"containers":[{"env":[]}]}}}}',
        '{"metadata":{"name":"trusted-router-billing",'
        '"annotations":{"run.googleapis.com/ingress":'
        '"internal-and-cloud-load-balancing"}},'
        '"status":{"conditions":[{"type":"Ready","status":"True"}]},'
        '"spec":{"template":{"spec":{"containers":[{"env":['
        '{"name":"TR_SERVICE_SURFACE","value":"public"}] }]}}}}',
        '{"metadata":{"name":"trusted-router-billing",'
        '"annotations":{"run.googleapis.com/ingress":'
        '"internal-and-cloud-load-balancing"}},'
        '"status":{"conditions":[{"type":"Ready","status":"True"}]},'
        '"spec":{"template":{"spec":{"containers":[{"env":['
        '{"name":"TR_SERVICE_SURFACE","value":"internal"},'
        '{"name":"TR_OBSERVER_INTERNAL_TOKEN","valueFrom":'
        '{"secretKeyRef":{"name":"wrong-secret"}}},'
        '{"name":"TR_INTERNAL_GATEWAY_TOKEN","valueFrom":'
        '{"secretKeyRef":{"name":"trustedrouter-internal-gateway-token"}}}'
        "] }]}}}}",
    ],
    ids=("not-ready", "public-ingress", "wrong-surface", "wrong-observer-secret"),
)
def test_synthetic_deploy_rejects_live_ingest_contract_drift_before_any_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service_json: str,
) -> None:
    script = "scripts/deploy/synthetic.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = (
        (r"run services describe trusted-router-billing.*--format=json", service_json),
        *(
            response
            for response in fixture.responses
            if "run services describe trusted-router-billing" not in response[0]
        ),
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, responses=responses),
    )
    isolated = DeployScriptHarness(tmp_path / "synthetic-contract-drift")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "internal synthetic ingest service contract failed" in run.stderr
    assert not any(
        call[:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["jobs", "deploy"]
        for call in run.calls
    )


def test_synthetic_deploy_fails_before_jobs_without_observer_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "scripts/deploy/synthetic.sh"
    fixture = SCRIPT_FIXTURES[script]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(
            fixture,
            failures=(
                r"^gcloud --project quill-cloud-proxy secrets describe "
                r"trustedrouter-observer-internal-token$",
            ),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "synthetic-missing-observer-token")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "observer-internal-token is required" in run.stderr
    assert not any(
        call[:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["jobs", "deploy"]
        for call in run.calls
    )


@pytest.mark.parametrize(
    "zone_json",
    [
        '{"dnsName":"not-run.app.","visibility":"private",'
        '"privateVisibilityConfig":{"networks":['
        '{"networkUrl":"projects/quill-cloud-proxy/global/networks/default"}]}}',
        '{"dnsName":"run.app.","visibility":"public",'
        '"privateVisibilityConfig":{"networks":['
        '{"networkUrl":"projects/quill-cloud-proxy/global/networks/default"}]}}',
        '{"dnsName":"run.app.","visibility":"private",'
        '"privateVisibilityConfig":{"networks":['
        '{"networkUrl":"projects/quill-cloud-proxy/global/networks/wrong"}]}}',
    ],
    ids=("wrong-dns-name", "public-zone", "wrong-network"),
)
def test_synthetic_private_ingress_drift_stops_before_any_job_deploy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    zone_json: str,
) -> None:
    script = "scripts/deploy/synthetic.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = (
        (
            r"dns managed-zones describe trusted-router-private-run-app --format=json",
            zone_json,
        ),
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        script,
        replace(fixture, responses=responses),
    )
    isolated = DeployScriptHarness(tmp_path / "synthetic-drift")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0
    assert "unsafe drift" in run.stderr
    assert not any(
        call[:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["jobs", "deploy"]
        for call in run.calls
    )


@pytest.mark.parametrize(("script", "cloud"), PROVEN, ids=[s for s, _ in PROVEN])
def test_the_script_calls_the_gate_for_its_own_cloud(
    harness: DeployScriptHarness, script: str, cloud: str
) -> None:
    """(1) It RAN the gate. Not "the file mentions it" — it ran it.

    The script executes end to end against recording stubs, so this assertion
    reads the gate's own call log. A `Next: ...` echo, a heredoc quoting the
    command, and a commented-out invocation all produce an empty log.
    """
    run = harness.run(script, verifier_rc=0)
    assert run.gate_ran_for(cloud), (
        f"{script} ran to completion without ever calling verify_cloud_complete.sh "
        f"for {cloud}.\n{summarise(run)}"
    )
    assert run.returncode == 0, (
        f"{script} called the gate, the gate passed, and the script still failed.\n{summarise(run)}"
    )


@pytest.mark.parametrize(("script", "cloud"), PROVEN, ids=[s for s, _ in PROVEN])
def test_a_failing_gate_makes_the_script_fail(
    harness: DeployScriptHarness, script: str, cloud: str
) -> None:
    """(2) It cannot report success over a failing gate.

    This is the assertion the old text check could not make at all, and the one
    that catches the likelier regression: not deleting the call, but keeping it
    and losing its exit status — `|| true`, a bare `if`, an `exit 0` after it.
    """
    run = harness.run(script, verifier_rc=1)
    assert run.gate_ran_for(cloud), summarise(run)
    assert run.returncode != 0, (
        f"{script} exited 0 with the completeness gate FAILING. That is the outage's "
        f"shape: a finished script and a working cloud are different things.\n"
        f"{summarise(run)}"
    )


@pytest.mark.parametrize(("script", "cloud"), PROVEN, ids=[s for s, _ in PROVEN])
def test_every_gate_exit_code_survives_the_script(
    harness: DeployScriptHarness, script: str, cloud: str
) -> None:
    """All bound scripts understand the gate's two codes, or none of them do.

    Exit 5 (NOT YET OBSERVABLE) used to be taught to exactly one of five: the
    other four reported today's real state — no deployed control plane publishes
    the `analytics` section — as a flat install failure with a fix that would not
    have fixed it, which is how an operator learns to stop reading exit codes.
    The mapping is one shared file now, and this asserts the consequence rather
    than the mechanism: each code comes out the far end unchanged.

    There are two codes because 5 is the only one that earns its own words. The
    gate used to have seven; the rest are collapsed into 1, which prints why.
    """
    for rc in (1, 5):
        run = harness.run(script, verifier_rc=rc)
        assert run.returncode == rc, (
            f"{script} turned gate exit {rc} into {run.returncode}. 5 and 1 mean "
            f"different things to an operator; collapsing them is the defect.\n"
            f"{summarise(run)}"
        )


def test_the_gate_status_survives_without_the_operator_attestation(
    harness: DeployScriptHarness,
) -> None:
    """The propagation claim, asked the way a FIRST RUN asks it.

    `aws_eu_north_clickhouse.sh` refuses to claim the Stockholm replica is wired
    until an operator says so with TR_STOCKHOLM_REPLICA_WIRED=1, and exits 3
    when they have not. That check used to run AFTER the gate and unconditionally
    overwrite its status — so on a first run, when nobody has ever set the
    variable, the gate's 5 and the gate's 1 both came out as 3. The only reason
    the parametrised test above passed for this script is that the harness
    fixture sets the variable; the operator does not have it.
    """
    script = "scripts/deploy/aws_eu_north_clickhouse.sh"
    for rc in (1, 5):
        run = harness.run(script, verifier_rc=rc, omit_env=("TR_STOCKHOLM_REPLICA_WIRED",))
        assert run.returncode == rc, (
            f"{script} turned gate exit {rc} into {run.returncode} for an operator who "
            f"has not set TR_STOCKHOLM_REPLICA_WIRED, i.e. on every first run.\n"
            f"{summarise(run)}"
        )

    # ...and with the gate passing, the unwired replica is still its own answer.
    unwired = harness.run(script, verifier_rc=0, omit_env=("TR_STOCKHOLM_REPLICA_WIRED",))
    assert unwired.returncode == 3, summarise(unwired)
    assert "STOCKHOLM NOT WIRED" in unwired.stderr


@pytest.mark.parametrize(("script", "cloud"), PROVEN, ids=[s for s, _ in PROVEN])
def test_nothing_provisions_after_the_gate_has_answered(
    harness: DeployScriptHarness, script: str, cloud: str
) -> None:
    """The measured form of "the check must be the LAST thing it does".

    A gate in the middle, followed by twenty more steps that mutate the cloud,
    is a check of a cloud that did not exist yet. The old rule approximated this
    by counting lines from the end of the file; this counts commands from the
    call in an execution trace.
    """
    fixture = SCRIPT_FIXTURES.get(script)
    allowed = fixture.cleanup_after_gate if fixture else ()
    run = harness.run(script, verifier_rc=0)
    stragglers = run.cloud_cli_calls_after_the_gate(allowed)
    assert stragglers == [], (
        f"{script} runs the gate for {cloud} and then keeps provisioning: "
        f"{[' '.join(call[:4]) for call in stragglers]}. Either move the gate to the end "
        "or, if these are cleanup, name them in cleanup_after_gate in "
        "tests/deploy_script_harness.py."
    )


def test_the_shared_gate_library_returns_the_verifier_status_unaltered(
    harness: DeployScriptHarness, tmp_path: Path
) -> None:
    """The one function every bound script funnels through, exercised directly.

    Every non-zero code the verifier can produce has to come back out. This is
    what makes "all five scripts understand exit 5" a property of one file
    rather than five copies of a `case` statement, one of which had it.

    Note what is NOT set here: the gate library used to read
    CLOUD_COMPLETE_GATE_DIR to decide which verifier to run, "for the test
    harness". Every bound deploy script inherits its operator's environment, so
    that variable was a redirect for the gate itself — the third appearance of
    the class of defect the verifier spends a section of its header closing. It
    is gone, and nothing was lost: the caller below sources the gate out of the
    MIRRORED checkout, and the gate resolves the verifier next to itself, which
    is the mirror's recording stub.
    """
    caller = tmp_path / "caller.sh"
    caller.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'. "{harness.mirror}/scripts/deploy/cloud_complete_gate.sh"\n'
        'require_cloud_complete "$1" "next steps for the operator"\n'
    )

    def run_with(rc: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["bash", str(caller), "aws"],  # noqa: S607
            capture_output=True,
            text=True,
            env={
                "PATH": str(harness.bin),
                "HOME": str(tmp_path),
                "HARNESS_ARGV_LOG": str(tmp_path / "argv.log"),
                "HARNESS_VERIFIER_RC": str(rc),
            },
        )

    for rc in (0, 1, 5):
        result = run_with(rc)
        assert result.returncode == rc, (rc, result.returncode, result.stderr)
        if rc != 0:
            assert "next steps for the operator" in result.stderr

    # ...and each non-zero code gets its own words, so an operator is not told
    # to fix an install that did not fail.
    assert "NOT YET OBSERVABLE" in run_with(5).stderr
    assert "NOT VERIFIED" in run_with(1).stderr


@pytest.mark.parametrize(("script", "cloud"), PROVEN, ids=[s for s, _ in PROVEN])
def test_each_gate_outcome_gets_the_same_words_from_every_script(
    harness: DeployScriptHarness, script: str, cloud: str
) -> None:
    """The consequence of sharing the library, read off the scripts' own output.

    Exit 5 used to be taught to exactly one of five bound scripts: the other
    four reported today's real state — no control plane publishes the analytics
    section yet — as a flat install failure with a fix that would not have fixed
    it. So this does not check that a file sources a file; it runs the script
    under each outcome and reads what the operator would have been told.
    """
    expected = {
        1: "NOT VERIFIED",
        5: "NOT YET OBSERVABLE",
    }
    for rc, phrase in expected.items():
        run = harness.run(script, verifier_rc=rc)
        assert phrase in run.stderr, (
            f"{script} exited {run.returncode} on gate code {rc} without telling the "
            f"operator {phrase!r}, so it has its own idea of what that code means.\n"
            f"{summarise(run)}"
        )


#: The three shapes the old text check accepted, written as scripts. Each one
#: contains the exact string ``verify_cloud_complete.sh aws`` in its last lines
#: and each one is a lie; the regex passed all three.
_SABOTEURS = {
    "printed_instruction": """#!/usr/bin/env bash
set -euo pipefail
echo "provisioned everything"
cat <<'NEXT'
Next: bash scripts/deploy/verify_cloud_complete.sh aws
NEXT
exit 0
""",
    "commented_out": """#!/usr/bin/env bash
set -euo pipefail
echo "provisioned everything"
# bash "${SCRIPT_DIR}/verify_cloud_complete.sh" aws
exit 0
""",
    "swallowed_status": """#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bash "${SCRIPT_DIR}/verify_cloud_complete.sh" aws || true
exit 0
""",
}


@pytest.mark.parametrize("shape", sorted(_SABOTEURS))
def test_the_shapes_the_old_regex_accepted_now_fail(
    harness: DeployScriptHarness, shape: str
) -> None:
    """Demonstrate the fix rather than assert it.

    Each of these satisfies "the string `verify_cloud_complete.sh aws` appears
    in the last N lines", which is what the previous binding checked. Under
    execution the first two never call the gate at all and the third calls it
    and throws its answer away — so each fails one of the two properties, which
    is the whole point of moving from text to behaviour.
    """
    path = harness.write_script(f"scripts/deploy/_saboteur_{shape}.sh", _SABOTEURS[shape])
    passing = harness.run(path, verifier_rc=0)
    failing = harness.run(path, verifier_rc=1)

    called = passing.gate_ran_for("aws")
    survived_a_failing_gate = failing.returncode == 0
    assert not called or survived_a_failing_gate, (
        f"the {shape} saboteur should fail one of the two properties, and did not"
    )
    if shape == "swallowed_status":
        assert called, "this one does call the gate; that was never the problem"
        assert survived_a_failing_gate, "and it reports success over a failing gate"
    else:
        assert not called, f"the {shape} saboteur must never reach the gate"


#: The page that states, for a human, which scripts are proven and which are
#: only claimed. It is the other half of the registry, and CI holds the two to
#: exact agreement.
PROOF_DOC = ROOT / "docs" / "storage-portability" / "multi-cloud-separation.md"


def _documented_scripts(marker: str) -> set[str]:
    """The repo-relative paths listed between ``<!-- MARKER:begin/end -->``.

    A parser rather than a substring search, and that is the whole fix. The
    previous check asked whether each NOT_PROVEN script's BASENAME appeared
    anywhere in this document — which it does, several times, in the prose
    explaining why it is not proven. So the document could go on calling a
    script proven while the registry called it unproven, and the check was happy
    with both.
    """
    text = PROOF_DOC.read_text()
    match = re.search(
        rf"<!--\s*{marker}:begin\s*-->(.*?)<!--\s*{marker}:end\s*-->", text, re.DOTALL
    )
    assert match is not None, (
        f"{PROOF_DOC.relative_to(ROOT)} has no <!-- {marker}:begin --> block. That block "
        "is how the docs and ROLLOUT_REGISTRY are held to the same list; do not delete it "
        "to make this test pass."
    )
    return set(re.findall(r"^\s*[-*]\s*`([^`]+)`\s*$", match.group(1), re.MULTILINE))


def test_the_docs_and_the_registry_name_the_same_proven_scripts() -> None:
    """Losing behavioural coverage has to be loud, and this is the noise.

    Flipping one script from PROVEN_BY_EXECUTION to NOT_PROVEN takes five
    parametrised cases out of this module — the suite goes from 76 passing to 71
    and stays GREEN, because a test that is not collected cannot fail. For one
    revision the only thing in the way was a minimum reason length, which is 121
    characters of filler.

    So the gate is not the reason's length: it is that the registry and the
    human-readable page must name the SAME SET, exactly. A script cannot lose
    its coverage without an edit to a document somebody reviews, and the failure
    below says which script moved and in which direction.
    """
    registry_proven = {script for script, _cloud in PROVEN}
    registry_unproven = {script for script, _cloud, _reason in UNPROVEN}
    doc_proven = _documented_scripts("PROVEN_BY_EXECUTION")
    doc_unproven = _documented_scripts("NOT_PROVEN")

    assert registry_proven == doc_proven, (
        "ROLLOUT_REGISTRY and the 'Proven by execution today' list disagree.\n"
        f"  proven in the registry, absent from the docs: {sorted(registry_proven - doc_proven)}\n"
        f"  listed in the docs, not proven in the registry: {sorted(doc_proven - registry_proven)}\n"
        f"Fix both, in {PROOF_DOC.relative_to(ROOT)} and "
        "src/trusted_router/cloud_rollout_completeness.py. A script that quietly stops "
        "being executed here loses five behavioural cases and the suite stays green."
    )
    assert registry_unproven == doc_unproven, (
        "ROLLOUT_REGISTRY and the 'Not proven, and therefore only CLAIMED' list "
        "disagree.\n"
        f"  NOT_PROVEN in the registry, absent from the docs: "
        f"{sorted(registry_unproven - doc_unproven)}\n"
        f"  listed in the docs, not NOT_PROVEN in the registry: "
        f"{sorted(doc_unproven - registry_unproven)}"
    )
    assert not (registry_proven & registry_unproven)


def test_unproven_scripts_are_declared_and_not_silently_skipped() -> None:
    """A script this harness cannot run honestly must SAY so, in code and docs.

    The permitted answer to "the harness cannot run this one" is a written
    reason, not a quiet omission — an omission is exactly the shape of the
    original defect.

    Note what this no longer asserts: a minimum reason LENGTH. That was the only
    thing standing between the registry and a silent loss of five behavioural
    cases per script, and 121 characters of filler cleared it. The gate is
    :func:`test_the_docs_and_the_registry_name_the_same_proven_scripts`; a blank
    reason is separately a `script_binding_gaps` failure.
    """
    for script, cloud, reason in UNPROVEN:
        assert reason.strip(), f"{cloud}: {script} is NOT_PROVEN with no reason"
        assert (ROOT / script).is_file()


def test_the_unprovable_script_really_is_unprovable(harness: DeployScriptHarness) -> None:
    """Show the failure rather than asserting it in prose.

    ``aws_eu_clickhouse_drain_install.sh`` is claimed to be unrunnable under
    stubs. That claim is itself checkable: run it and watch it stop before the
    gate. If somebody later makes it runnable, this fails and the registry entry
    should become PROVEN_BY_EXECUTION — which is the right way round.
    """
    unproven_paths = [script for script, _cloud, _reason in UNPROVEN]
    if "scripts/deploy/aws_eu_clickhouse_drain_install.sh" not in unproven_paths:
        pytest.skip("the drain installer is no longer claimed to be unprovable")
    run = harness.run("scripts/deploy/aws_eu_clickhouse_drain_install.sh", verifier_rc=0)
    # It has to have RUN and stopped, not failed to parse. Those are the same
    # two observations — non-zero, gate never reached — and for a while they
    # were the same outcome here: this file did not parse under bash 3.2 at all
    # (see test_every_deploy_script_parses_in_this_machine_s_shell), so this
    # test was passing on a Mac without the script executing a single line.
    assert run.calls, f"the script never ran a command at all.\n{summarise(run)}"
    assert not run.gate_ran_for("aws"), (
        "the drain installer now reaches the gate under stubs — promote it to "
        "PROVEN_BY_EXECUTION in ROLLOUT_REGISTRY and delete this test's premise"
    )
    assert run.returncode != 0


# --- azure_control_plane.sh: where the observer secrets come from -----------
#
# The order is a file in $SECRETS_DIR, then $KEYS_FILE, then the value the
# RUNNING app already holds. The last is what lets
# .github/workflows/deploy-azure-control-plane.yml deploy with no secret
# files; the first is how an operator rotates a value.

_AZURE = "scripts/deploy/azure_control_plane.sh"
_APP_OBSERVER = "app-held-observer-value"
_APP_MONITOR = "app-held-monitor-value"
_APP_LEGACY = "app-held-legacy-gateway-value"


_APP_SECRET_NAMES = ("observer-token", "monitor-key", "internal-token")


def _azure_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_secret_files: bool,
    app_secrets: dict[str, str],
    name: str,
    extra_responses: tuple[tuple[str, str], ...] = (),
) -> DeployScriptHarness:
    # Each of the three secrets this change reads back from the app
    # (_APP_SECRET_NAMES) is either given a value here or made to fail, which
    # is what `az containerapp secret show` does for a secret the app does not
    # hold, so none of those reads reaches the stub's default output.
    # pg-password, which the script read back before this change, is left to
    # the fixture unless a test passes it in extra_responses.
    fixture = SCRIPT_FIXTURES[_AZURE]
    responses = extra_responses + tuple(
        (rf"containerapp secret show .*--secret-name {secret} --query", app_secrets[secret])
        for secret in _APP_SECRET_NAMES
        if secret in app_secrets
    ) + fixture.responses
    failures = tuple(
        rf"containerapp secret show .*--secret-name {secret} --query"
        for secret in _APP_SECRET_NAMES
        if secret not in app_secrets
    ) + fixture.failures
    home_files = fixture.home_files if with_secret_files else {}
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        _AZURE,
        replace(fixture, responses=responses, failures=failures, home_files=home_files),
    )
    return DeployScriptHarness(tmp_path / name)


def _secret_set_values(run: HarnessRun) -> dict[str, str]:
    (secret_set,) = [c for c in run.calls if c[:4] == ["az", "containerapp", "secret", "set"]]
    values = secret_set[secret_set.index("--secrets") + 1 :]
    return dict(v.split("=", 1) for v in values if "=" in v and not v.startswith("-"))


def _app_secret_reads(run: HarnessRun) -> list[str]:
    return [
        c[c.index("--secret-name") + 1]
        for c in run.calls
        if c[:4] == ["az", "containerapp", "secret", "show"]
    ]


def test_azure_deploy_with_no_secret_files_carries_the_running_apps_values_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The CI shape: no $SECRETS_DIR, no $KEYS_FILE.
    harness = _azure_harness(
        tmp_path,
        monkeypatch,
        with_secret_files=False,
        app_secrets={
            "observer-token": _APP_OBSERVER,
            "monitor-key": _APP_MONITOR,
            "internal-token": _APP_LEGACY,
        },
        name="azure-no-files",
    )

    run = harness.run(_AZURE, verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    written = _secret_set_values(run)
    assert written["observer-token"] == _APP_OBSERVER
    assert written["monitor-key"] == _APP_MONITOR
    assert {"observer-token", "monitor-key", "internal-token"} <= set(_app_secret_reads(run))


def _az_fails(harness: DeployScriptHarness, pattern: str, times: int, after: str = "") -> None:
    """Make the stub az fail its first `times` calls matching `pattern`,
    counting from the image build when `after` is set."""
    stub = harness.bin / "az"
    # The stub answers by its own file name, so it keeps it.
    original = harness.bin / "original" / "az"
    original.parent.mkdir()
    stub.rename(original)
    count = harness.bin / "az-failures"
    built = harness.bin / "az-built"
    stub.write_text(
        "#!/bin/bash\n"
        f'pattern={shlex.quote(pattern)}\n'
        f'[ "$1 $2" = "acr build" ] && touch {shlex.quote(str(built))}\n'
        f'if [[ "$*" =~ $pattern ]] && {{ [ -z "{after}" ] || [ -e {shlex.quote(str(built))} ]; }} && [ "$(cat {shlex.quote(str(count))} 2>/dev/null | wc -l)" -lt {times} ]; then\n'
        f"  echo failed >> {shlex.quote(str(count))}\n"
        '  echo "ERROR: temporary failure" >&2\n'
        "  exit 3\n"
        "fi\n"
        f'exec {shlex.quote(str(original))} "$@"\n'
    )
    stub.chmod(0o755)


@pytest.mark.parametrize(
    "pattern",
    ["^acr.build", "secret.show.*pg-password", "^containerapp.show.-g.[^.]*$", "^acr.show", "^postgres.*show",
     "^acr.repository.show-manifests"],
)
def test_azure_deploy_survives_a_temporary_failure_before_it_changes_the_app(
    tmp_path: Path, pattern: str
) -> None:
    harness = DeployScriptHarness(tmp_path / "azure-temporary-failure")
    _az_fails(harness, pattern, times=2)

    run = harness.run(_AZURE, verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    assert (harness.bin / "az-failures").read_text().splitlines() == ["failed"] * 2
    assert "trying again in 20 s" in run.stderr or "containerapp.show" in pattern
    updates = [c for c in run.calls if c[:3] == ["az", "containerapp", "update"]]
    assert updates
    assert not [c for c in run.calls if c[:3] == ["az", "containerapp", "create"]]


def test_azure_deploy_still_stops_when_the_image_build_keeps_failing(tmp_path: Path) -> None:
    harness = DeployScriptHarness(tmp_path / "azure-build-failure")
    _az_fails(harness, "^acr.build", times=99)

    run = harness.run(_AZURE, verifier_rc=0)

    assert run.returncode == 3, summarise(run)
    assert len((harness.bin / "az-failures").read_text().splitlines()) == 3
    assert not [c for c in run.calls if c[:2] == ["az", "containerapp"] and c[2] in ("update", "create")]


def test_azure_deploy_never_creates_an_app_it_already_saw(tmp_path: Path) -> None:
    harness = DeployScriptHarness(tmp_path / "azure-app-unreadable")
    _az_fails(harness, "^containerapp.show.-g.[^.]*$", times=99, after="acr-build")

    run = harness.run(_AZURE, verifier_rc=0)

    assert run.returncode != 0, summarise(run)
    assert "refusing to create it" in run.stderr
    assert len((harness.bin / "az-failures").read_text().splitlines()) == 3
    assert not [c for c in run.calls if c[:2] == ["az", "containerapp"] and c[2] in ("update", "create")]


def test_azure_deploy_refuses_when_it_cannot_list_the_group_of_a_missing_app(tmp_path: Path) -> None:
    harness = DeployScriptHarness(tmp_path / "azure-group-unreadable")
    _az_fails(harness, "^containerapp.(show.-g.[^.]*$|list)", times=99)

    run = harness.run(_AZURE, verifier_rc=0)

    assert run.returncode != 0, summarise(run)
    assert not [c for c in run.calls if c[:3] == ["az", "acr", "build"]]
    assert not [c for c in run.calls if c[:2] == ["az", "containerapp"] and c[2] in ("update", "create")]


def test_azure_deploy_prefers_the_operators_secret_files_over_the_running_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A rotation: the operator's files hold new values, the app the old ones.
    harness = _azure_harness(
        tmp_path,
        monkeypatch,
        with_secret_files=True,
        app_secrets={"observer-token": _APP_OBSERVER, "monitor-key": _APP_MONITOR},
        name="azure-files-win",
    )

    run = harness.run(_AZURE, verifier_rc=0)

    assert run.returncode == 0, summarise(run)
    written = _secret_set_values(run)
    assert written["observer-token"] == "harness-fake-observer"
    assert written["monitor-key"] == "harness-fake-monitor"
    reads = _app_secret_reads(run)
    assert "observer-token" not in reads
    assert "monitor-key" not in reads


def test_azure_deploy_refuses_when_neither_files_nor_the_app_hold_the_observer_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _azure_harness(
        tmp_path,
        monkeypatch,
        with_secret_files=False,
        app_secrets={"monitor-key": _APP_MONITOR},
        name="azure-no-observer",
    )

    run = harness.run(_AZURE, verifier_rc=0)

    assert run.returncode != 0
    assert "no observer internal token in" in run.stderr
    assert "or the running app" in run.stderr
    assert not any(c[:4] == ["az", "containerapp", "secret", "set"] for c in run.calls)
    assert not any(c[:3] == ["az", "containerapp", "update"] for c in run.calls)


def test_azure_deploy_keeps_the_observer_and_billing_tokens_apart_when_reading_the_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The separation check still runs when both values come from the app.
    # The positive control is the first test above: different values deploy.
    harness = _azure_harness(
        tmp_path,
        monkeypatch,
        with_secret_files=False,
        app_secrets={
            "observer-token": _APP_LEGACY,
            "monitor-key": _APP_MONITOR,
            "internal-token": _APP_LEGACY,
        },
        name="azure-same-token",
    )

    run = harness.run(_AZURE, verifier_rc=0)

    assert run.returncode != 0
    assert "observer internal token must differ from the billing gateway token" in run.stderr
    assert not any(c[:4] == ["az", "containerapp", "secret", "set"] for c in run.calls)


_APP_PG_PASSWORD = "app-held-pg-password"  # noqa: S105 - test value, not a credential


@pytest.mark.parametrize("in_github_actions", [True, False])
def test_azure_deploy_masks_every_value_it_reads_when_running_in_github_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_github_actions: bool
) -> None:
    # Values read at run time are not registered GitHub secrets, so Actions
    # would not mask them, and this repository's run logs are public.
    harness = _azure_harness(
        tmp_path,
        monkeypatch,
        with_secret_files=False,
        app_secrets={
            "observer-token": _APP_OBSERVER,
            "monitor-key": _APP_MONITOR,
            "internal-token": _APP_LEGACY,
        },
        extra_responses=(
            (r"containerapp secret show .*--secret-name pg-password --query", _APP_PG_PASSWORD),
        ),
        name=f"azure-mask-{in_github_actions}",
    )

    run = harness.run(
        _AZURE,
        verifier_rc=0,
        extra_env={"GITHUB_ACTIONS": "true"} if in_github_actions else {},
    )

    assert run.returncode == 0, summarise(run)
    masks = [line for line in run.stdout.splitlines() if line.startswith("::add-mask::")]
    values = (_APP_OBSERVER, _APP_MONITOR, _APP_LEGACY, _APP_PG_PASSWORD)
    if in_github_actions:
        assert masks == [f"::add-mask::{value}" for value in values]
    else:
        # Positive control: an operator's terminal gets no workflow commands.
        assert masks == []
    unmasked_output = "\n".join(
        line for line in (run.stdout + "\n" + run.stderr).splitlines()
        if not line.startswith("::add-mask::")
    )
    for value in values:
        assert value not in unmasked_output


_CLICKHOUSE_READ_ENDPOINTS = (
    "http://10.128.0.250:8123",  # the load balancer
    "http://10.128.0.34:8123",  # tr-clickhouse-3
    "http://10.128.0.28:8123",  # tr-clickhouse-2
    "http://10.128.15.214:8123",  # tr-clickhouse-1, the writer host, last
)


def test_rollout_gives_clickhouse_readers_the_balancer_then_every_replica(
    harness: DeployScriptHarness,
) -> None:
    # G2 in docs/design/clickhouse-high-availability.md: with one URL, a dead
    # replica behind the TCP-checked load balancer failed a third of new reads
    # until the check noticed. The readers now fail over to each replica.
    from trusted_router.clickhouse_endpoints import parse_endpoints

    run = harness.run("scripts/deploy/rollout.sh")
    assert run.returncode == 0, summarise(run)

    listing = [
        call
        for call in run.calls
        if call[3:6] == ["compute", "instances", "list"]
    ]
    assert len(listing) == 1
    assert "--filter=name~^tr-clickhouse-[0-9]+$" in listing[0]
    assert "--sort-by=~name" in listing[0]
    deploy = next(call for call in run.calls if call[3:5] == ["run", "deploy"])
    rendered = _cloud_run_job_env(deploy)
    expected = ",".join(_CLICKHOUSE_READ_ENDPOINTS)
    assert rendered["TR_PROVIDER_ANALYTICS_CLICKHOUSE_URL"] == expected
    assert rendered["TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL"] == expected
    # The read clients parse it into the ordered list they fail over across.
    assert parse_endpoints(expected) == _CLICKHOUSE_READ_ENDPOINTS
    # The direct sink, which posts to one URL, stays off.
    assert rendered["TR_OPERATIONAL_ANALYTICS_SINK"] == "outbox"


@pytest.mark.parametrize(
    ("answer", "failure", "message"),
    [
        (
            None,
            r"compute instances list .*tr-clickhouse"
            "\tERROR: (gcloud.compute.instances.list) PERMISSION_DENIED",
            "cannot list the ClickHouse replicas",
        ),
        ("", None, "cannot list the ClickHouse replicas"),
        ("10.128.0.34\n34.66.1.2", None, "unexpected ClickHouse replica address '34.66.1.2'"),
    ],
    ids=["denied", "empty", "public-address"],
)
def test_rollout_fails_closed_when_the_clickhouse_replicas_cannot_be_listed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: str | None,
    failure: str | None,
    message: str,
) -> None:
    script = "scripts/deploy/rollout.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = tuple(
        (pattern, reply) for pattern, reply in fixture.responses if "instances list" not in pattern
    )
    if answer is not None:
        responses = ((r"compute instances list .*tr-clickhouse", answer), *responses)
    failures = (*fixture.failures, failure) if failure else fixture.failures
    monkeypatch.setitem(
        SCRIPT_FIXTURES, script, replace(fixture, responses=responses, failures=failures)
    )
    isolated = DeployScriptHarness(tmp_path / "rollout-clickhouse-replicas")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0, summarise(run)
    assert message in run.stderr
    assert not _gcloud_calls(run, "run", "deploy")


@pytest.mark.parametrize(
    "failure",
    [
        r"compute addresses describe tr-clickhouse-ilb"
        "\tERROR: (gcloud.compute.addresses.describe) PERMISSION_DENIED",
        None,  # the lookup succeeds but answers nothing
    ],
    ids=["denied", "empty"],
)
def test_rollout_fails_closed_when_the_clickhouse_lb_cannot_be_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    # G2 in docs/design/clickhouse-high-availability.md: the former fallback to
    # node 1's address pinned every reader to one replica on any lookup error.
    script = "scripts/deploy/rollout.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = tuple(
        (pattern, answer) for pattern, answer in fixture.responses if "tr-clickhouse-ilb" not in pattern
    )
    if failure is None:
        responses = ((r"compute addresses describe tr-clickhouse-ilb", ""), *responses)
    failures = (*fixture.failures, failure) if failure else fixture.failures
    monkeypatch.setitem(SCRIPT_FIXTURES, script, replace(fixture, responses=responses, failures=failures))
    isolated = DeployScriptHarness(tmp_path / f"rollout-clickhouse-lb-{failure is None}")

    run = isolated.run(script, verifier_rc=0)

    assert run.returncode != 0, summarise(run)
    assert "cannot resolve the ClickHouse load balancer address" in run.stderr
    assert not _gcloud_calls(run, "run", "deploy")
    assert not any("10.128.15.214" in " ".join(call) for call in run.calls)


def test_rollout_pins_serving_region_per_target_without_inheritance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hostile = {"TR_SERVING_REGION": "caller-region"}
    isolated = _rollout_harness_with_live_primary(
        tmp_path, monkeypatch, {**_LIVE_PRIMARY_ENV, "TR_SERVING_REGION": "old-primary-region"},
    )
    regions = {"us-central1", "us-east4", "europe-west4", "southamerica-east1"}
    run = isolated.run("scripts/deploy/rollout.sh", extra_env={
        **hostile, "TR_DEPLOY_TARGET_REGIONS": ",".join(sorted(regions)),
    })
    assert run.returncode == 0, summarise(run)
    deploys = _gcloud_calls(run, "run", "deploy")
    assert len(deploys) == len(regions)
    assert {call[call.index("--region") + 1] for call in deploys} == regions
    for deploy in deploys:
        rendered = _cloud_run_job_env(deploy)
        assert rendered["TR_SERVING_REGION"] == deploy[deploy.index("--region") + 1]
        assert rendered["TR_PRIMARY_REGION"] == "us-central1"
        assert rendered["TR_WORKSPACE_ORIGIN_PEER_CHECKS_ENABLED"] == "true"
        assert rendered["TR_WORKSPACE_ORIGIN_CONTROLS_ENABLED"] == "true"
        assert deploy[deploy.index("--set-env-vars") + 1].count("TR_SERVING_REGION=") == 1


def _reserved_workspaces() -> str:
    """The enabler's include list less the overlap workspace, in the list's
    order: what rollout.sh pins as the reserved list."""
    from tests.test_fastpath_lists import resolved_lists

    include = resolved_lists()["TR_FASTPATH_ENABLER_INCLUDE"].split(",")
    return ",".join(workspace for workspace in include if workspace != "45819281-0ce9-4811-a0cd-c660ab3a116d")


_RESERVED_WORKSPACES = _reserved_workspaces()


@pytest.mark.parametrize("pin", ["TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION"])
def test_rollout_pins_async_admission_and_protection_without_inheritance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str,
) -> None:
    expected = {
        "TR_ASYNC_SETTLE_ENABLED": "true",
        "TR_ASYNC_SETTLE_PROTECTION": "true",
        "TR_ASYNC_SETTLE_TICKET_PRIVATE_KEY_FILE": "/secrets/async-settle/ticket.pem",
        "TR_ASYNC_SETTLE_TICKET_KID": "tr-async-settle-2026-10a",
        "TR_ASYNC_SETTLE_TICKET_ISSUER": "https://api.trustedrouter.com",
        "TR_ASYNC_SETTLE_TICKET_AUDIENCE": "router-settlement",
        "TR_ASYNC_SETTLE_AUTHORITY_EPOCH": "1",
        "TR_ASYNC_SETTLE_PILOT_WORKSPACES": "",
        "TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES": "45819281-0ce9-4811-a0cd-c660ab3a116d",
        "TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES": _RESERVED_WORKSPACES,
        "TR_ASYNC_SETTLE_PILOT_CAP_MICRO": "5000000",
    }
    hostile = {
        "TR_ASYNC_SETTLE_ENABLED": "true",
        "TR_ASYNC_SETTLE_PROTECTION": "true",
        "TR_ASYNC_SETTLE_TICKET_PRIVATE_KEY_FILE": "/old/ticket.pem",
        "TR_ASYNC_SETTLE_TICKET_KID": "old-kid",
        "TR_ASYNC_SETTLE_TICKET_ISSUER": "https://old.example",
        "TR_ASYNC_SETTLE_TICKET_AUDIENCE": "old-audience",
        "TR_ASYNC_SETTLE_AUTHORITY_EPOCH": "42",
        "TR_ASYNC_SETTLE_PILOT_WORKSPACES": "unapproved",
        "TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES": "unapproved",
        "TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES": "",
        "TR_ASYNC_SETTLE_PILOT_CAP_MICRO": "1",
    }
    # Challenge each boolean independently in both caller and live-primary env.
    hostile.update({name: expected[name] for name in (
        "TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION",
    )})
    hostile[pin] = "false" if expected[pin] == "true" else "true"
    assert hostile[pin] != expected[pin]
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, {**_LIVE_PRIMARY_ENV, **hostile})
    run = isolated.run("scripts/deploy/rollout.sh", extra_env=hostile)
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ["run", "deploy"])
    rendered = _cloud_run_job_env(deploy)
    # Runbook step 2: the purpose signer is provisioned as literals (Secret Manager
    # file mount plus public identity, positive epoch) while admission and
    # protection follow the reviewed stage. No value is inherited from the caller.
    assert {name: rendered[name] for name in hostile} == expected
    secret_flag = next(flag for flag in ("--update-secrets", "--set-secrets") if flag in deploy)
    bindings = deploy[deploy.index(secret_flag) + 1].split(",")
    assert "/secrets/async-settle/ticket.pem=trustedrouter-async-settle-ticket-key:latest" in bindings


_ROUTING_SNAPSHOT_PUBLIC_KEY = "U1I1REk6JqeFqKq5ZGH0P8b1b_OEwbFG0lCOkYL-jjY"


def _routing_snapshot_bindings(deploy: list[str]) -> list[str]:
    secret_flag = next(flag for flag in ("--update-secrets", "--set-secrets") if flag in deploy)
    return [
        binding for binding in deploy[deploy.index(secret_flag) + 1].split(",")
        if "routing-snapshot" in binding
    ]


def test_rollout_pins_routing_snapshot_publishing_from_its_literals_without_inheritance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # E2 publishing: on, from the literals only, whatever the caller or the
    # serving revision carries; version 1 of the key, pinned by number.
    hostile = {
        "TR_ROUTING_SNAPSHOT_PUBLISH_ENABLED": "false",
        "TR_ROUTING_SNAPSHOT_PRIVATE_KEY_FILE": "/old/signing.pem",
        "TR_ROUTING_SNAPSHOT_KID": "old-kid",
        "TR_ROUTING_SNAPSHOT_PUBLIC_KEY": _ROUTING_SNAPSHOT_PUBLIC_KEY,
        "ROUTING_SNAPSHOT_PUBLISH_ENABLED": "false",
        "ROUTING_SNAPSHOT_KEY_VERSION": "7",
    }
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, {**_LIVE_PRIMARY_ENV, **hostile})
    run = isolated.run("scripts/deploy/rollout.sh", extra_env=hostile)
    assert run.returncode == 0, summarise(run)
    deploys = _gcloud_calls(run, "run", "deploy")
    assert deploys
    for deploy in deploys:
        rendered = _cloud_run_job_env(deploy)
        assert {name: rendered[name] for name in hostile if name.startswith("TR_")} == {
            "TR_ROUTING_SNAPSHOT_PUBLISH_ENABLED": "true",
            "TR_ROUTING_SNAPSHOT_PRIVATE_KEY_FILE": "/secrets/routing-snapshot/signing.pem",
            "TR_ROUTING_SNAPSHOT_KID": "tr-routing-snapshot-2026-10a",
            "TR_ROUTING_SNAPSHOT_PUBLIC_KEY": "oTQF4Efsi6G7_38Nca4HjiB7QUoNDkNSzaOw26Kt9IM",
        }
        assert _routing_snapshot_bindings(deploy) == [
            "/secrets/routing-snapshot/signing.pem=trustedrouter-routing-snapshot-signing-key:1"
        ]
        settings = Settings(**{
            "routing_snapshot_publish_enabled": rendered["TR_ROUTING_SNAPSHOT_PUBLISH_ENABLED"],
        })
        assert settings.routing_snapshot_publish_enabled is True
    # The code's own default stays off: only the rollout literal turns it on.
    assert Settings().routing_snapshot_publish_enabled is False


def _edit_routing_snapshot_literals(harness: Any, **literals: str) -> None:
    script = harness.mirror / "scripts" / "deploy" / "rollout.sh"
    text = script.read_text()
    for name, value in literals.items():
        line = re.search(rf"^{name}=.*$", text, re.MULTILINE)
        assert line is not None, name
        text = text.replace(line.group(0), f'{name}="{value}"', 1)
    script.write_text(text)


def test_rollout_mounts_the_routing_snapshot_key_by_its_version_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, dict(_LIVE_PRIMARY_ENV))
    _edit_routing_snapshot_literals(
        isolated, ROUTING_SNAPSHOT_PUBLISH_ENABLED="false", ROUTING_SNAPSHOT_KEY_VERSION="1",
        ROUTING_SNAPSHOT_PUBLIC_KEY=_ROUTING_SNAPSHOT_PUBLIC_KEY,
    )
    run = isolated.run("scripts/deploy/rollout.sh")
    assert run.returncode == 0, summarise(run)
    for deploy in _gcloud_calls(run, "run", "deploy"):
        assert _routing_snapshot_bindings(deploy) == [
            "/secrets/routing-snapshot/signing.pem=trustedrouter-routing-snapshot-signing-key:1",
        ]
        rendered = _cloud_run_job_env(deploy)
        # The key is mounted ahead of the switch; publishing stays off.
        assert rendered["TR_ROUTING_SNAPSHOT_PUBLISH_ENABLED"] == "false"
        assert rendered["TR_ROUTING_SNAPSHOT_PRIVATE_KEY_FILE"] == "/secrets/routing-snapshot/signing.pem"
        assert rendered["TR_ROUTING_SNAPSHOT_PUBLIC_KEY"] == _ROUTING_SNAPSHOT_PUBLIC_KEY


def test_rollout_with_no_key_version_mounts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The way back for a rotation: publishing off and the version empty
    # mounts no key and passes no key file. The edge policy signs with the
    # same key, so it is off too.
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, dict(_LIVE_PRIMARY_ENV))
    _edit_routing_snapshot_literals(
        isolated, ROUTING_SNAPSHOT_PUBLISH_ENABLED="false", ROUTING_SNAPSHOT_KEY_VERSION="",
        ROUTING_SNAPSHOT_PUBLIC_KEY="", EDGE_POLICY_PUBLISH_ENABLED="false",
    )
    run = isolated.run("scripts/deploy/rollout.sh")
    assert run.returncode == 0, summarise(run)
    deploys = _gcloud_calls(run, "run", "deploy")
    assert deploys
    for deploy in deploys:
        assert _routing_snapshot_bindings(deploy) == []
        rendered = _cloud_run_job_env(deploy)
        assert rendered["TR_ROUTING_SNAPSHOT_PUBLISH_ENABLED"] == "false"
        assert rendered["TR_ROUTING_SNAPSHOT_PRIVATE_KEY_FILE"] == ""
        assert rendered["TR_EDGE_POLICY_PUBLISH_ENABLED"] == "false"


@pytest.mark.parametrize("literals", [
    {"ROUTING_SNAPSHOT_PUBLISH_ENABLED": "true", "ROUTING_SNAPSHOT_KEY_VERSION": ""},
    {"ROUTING_SNAPSHOT_PUBLISH_ENABLED": "true", "ROUTING_SNAPSHOT_KEY_VERSION": "1",
     "ROUTING_SNAPSHOT_PUBLIC_KEY": ""},
    {"ROUTING_SNAPSHOT_KEY_VERSION": "latest"},
    {"ROUTING_SNAPSHOT_PUBLISH_ENABLED": "yes"},
], ids=["enabled-without-key", "enabled-without-public-key", "latest", "not-a-boolean"])
def test_rollout_refuses_routing_snapshot_publishing_without_a_pinned_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, literals: dict[str, str],
) -> None:
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, dict(_LIVE_PRIMARY_ENV))
    _edit_routing_snapshot_literals(isolated, **literals)
    run = isolated.run("scripts/deploy/rollout.sh")
    assert run.returncode != 0
    assert "refusing rollout" in run.stderr and "routing snapshot" in run.stderr.lower()
    assert _gcloud_calls(run, "run", "deploy") == []


def test_rollout_publishes_routing_snapshots_with_a_pinned_key_when_turned_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Positive control for the refusals above: the documented switch deploys.
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, dict(_LIVE_PRIMARY_ENV))
    _edit_routing_snapshot_literals(
        isolated, ROUTING_SNAPSHOT_PUBLISH_ENABLED="true", ROUTING_SNAPSHOT_KEY_VERSION="2",
        ROUTING_SNAPSHOT_PUBLIC_KEY=_ROUTING_SNAPSHOT_PUBLIC_KEY,
    )
    run = isolated.run("scripts/deploy/rollout.sh")
    assert run.returncode == 0, summarise(run)
    for deploy in _gcloud_calls(run, "run", "deploy"):
        assert _cloud_run_job_env(deploy)["TR_ROUTING_SNAPSHOT_PUBLISH_ENABLED"] == "true"
        assert _routing_snapshot_bindings(deploy) == [
            "/secrets/routing-snapshot/signing.pem=trustedrouter-routing-snapshot-signing-key:2",
        ]


def test_rollout_pins_edge_policy_publishing_from_its_literal_without_inheritance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # E2 I1: on, from the literal only, whatever the caller or the serving
    # revision carries, beside the routing snapshot key it signs with.
    hostile = {"TR_EDGE_POLICY_PUBLISH_ENABLED": "false", "EDGE_POLICY_PUBLISH_ENABLED": "false"}
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, {**_LIVE_PRIMARY_ENV, **hostile})
    run = isolated.run("scripts/deploy/rollout.sh", extra_env=hostile)
    assert run.returncode == 0, summarise(run)
    deploys = _gcloud_calls(run, "run", "deploy")
    assert deploys
    for deploy in deploys:
        rendered = _cloud_run_job_env(deploy)
        assert rendered["TR_EDGE_POLICY_PUBLISH_ENABLED"] == "true"
        assert rendered["TR_ROUTING_SNAPSHOT_PRIVATE_KEY_FILE"] == "/secrets/routing-snapshot/signing.pem"
        assert _routing_snapshot_bindings(deploy) == [
            "/secrets/routing-snapshot/signing.pem=trustedrouter-routing-snapshot-signing-key:1"
        ]
        settings = Settings(edge_policy_publish_enabled=rendered["TR_EDGE_POLICY_PUBLISH_ENABLED"])
        assert settings.edge_policy_publish_enabled is True
    # The code's own default stays off: only the rollout literal turns it on.
    assert Settings().edge_policy_publish_enabled is False


def test_rollout_turns_edge_policy_publishing_off_with_its_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The way back: false renders false, the key still mounted.
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, dict(_LIVE_PRIMARY_ENV))
    _edit_routing_snapshot_literals(isolated, EDGE_POLICY_PUBLISH_ENABLED="false")
    run = isolated.run("scripts/deploy/rollout.sh")
    assert run.returncode == 0, summarise(run)
    deploys = _gcloud_calls(run, "run", "deploy")
    assert deploys
    for deploy in deploys:
        assert _cloud_run_job_env(deploy)["TR_EDGE_POLICY_PUBLISH_ENABLED"] == "false"


@pytest.mark.parametrize("literals", [
    {"EDGE_POLICY_PUBLISH_ENABLED": "true", "ROUTING_SNAPSHOT_PUBLISH_ENABLED": "false",
     "ROUTING_SNAPSHOT_KEY_VERSION": "", "ROUTING_SNAPSHOT_PUBLIC_KEY": ""},
    {"EDGE_POLICY_PUBLISH_ENABLED": "true", "ROUTING_SNAPSHOT_KID": ""},
    # The key mounted by its version while snapshot publishing is off, its
    # public key not pinned: load_signer refuses that, so the route would
    # answer 503 signer-unavailable for good.
    {"EDGE_POLICY_PUBLISH_ENABLED": "true", "ROUTING_SNAPSHOT_PUBLISH_ENABLED": "false",
     "ROUTING_SNAPSHOT_KEY_VERSION": "1", "ROUTING_SNAPSHOT_PUBLIC_KEY": ""},
    {"EDGE_POLICY_PUBLISH_ENABLED": "true", "ROUTING_SNAPSHOT_PUBLISH_ENABLED": "false",
     "ROUTING_SNAPSHOT_KEY_VERSION": "1", "ROUTING_SNAPSHOT_PUBLIC_KEY": "not-a-key"},
    {"EDGE_POLICY_PUBLISH_ENABLED": "yes"},
], ids=["enabled-without-key", "enabled-without-kid", "enabled-without-public-key", "enabled-with-a-malformed-public-key",
        "not-a-boolean"])
def test_rollout_refuses_edge_policy_publishing_without_the_routing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, literals: dict[str, str],
) -> None:
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, dict(_LIVE_PRIMARY_ENV))
    _edit_routing_snapshot_literals(isolated, **literals)
    run = isolated.run("scripts/deploy/rollout.sh")
    assert run.returncode != 0
    assert "refusing rollout: edge policy publishing" in run.stderr
    assert _gcloud_calls(run, "run", "deploy") == []


def test_rollout_pins_dormant_drain_knobs_without_inheritance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = {
        'TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED': 'false',
        'TR_SETTLE_OUTBOX_POLL_INTERVAL_SECONDS': '300',
        'TR_SETTLE_OUTBOX_HEALTH_PUBLISH_INTERVAL_SECONDS': '2',
        'TR_SETTLE_OUTBOX_CLAIM_BATCH': '500',
        'TR_SETTLE_OUTBOX_WORKER_CONCURRENCY': '1',
        'TR_SETTLE_OUTBOX_LEASE_SECONDS': '300',
        'TR_SETTLE_OUTBOX_PASS_BUDGET_SECONDS': '240',
    }
    hostile = {name: 'true' if name.endswith('ENABLED') else '7' for name in expected}
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, {**_LIVE_PRIMARY_ENV, **hostile})
    run = isolated.run('scripts/deploy/rollout.sh', extra_env=hostile)
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ['run', 'deploy'])
    rendered = _cloud_run_job_env(deploy)
    assert {name: rendered[name] for name in expected} == expected


def test_rollout_negotiation_regions_are_literal_and_configured(tmp_path, monkeypatch):
    hostile = {'TR_ASYNC_SETTLE_NEGOTIATION_REGIONS': 'southamerica-east1'}
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, {**_LIVE_PRIMARY_ENV, **hostile})
    run = isolated.run('scripts/deploy/rollout.sh', extra_env=hostile)
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ['run', 'deploy'])
    rendered = _cloud_run_job_env(deploy)
    assert rendered['TR_ASYNC_SETTLE_NEGOTIATION_REGIONS'] == 'us-central1,us-west1,us-east4,europe-west4'
    assert set(rendered['TR_ASYNC_SETTLE_NEGOTIATION_REGIONS'].split(',')) <= set(rendered['TR_REGIONS'].split(','))


def test_rollout_renders_the_decide_async_pin_whatever_the_caller_exports(tmp_path, monkeypatch):
    # The pin as the deploy command carries it, not as the script spells it.
    contrary = {'TR_ASYNC_SETTLE_DECIDE_ROUTE': 'false'}
    isolated = _rollout_harness_with_live_primary(tmp_path, monkeypatch, {**_LIVE_PRIMARY_ENV, **contrary})
    run = isolated.run('scripts/deploy/rollout.sh', extra_env=contrary)
    assert run.returncode == 0, summarise(run)
    deploy = next(call for call in run.calls if call[3:5] == ['run', 'deploy'])
    assert _cloud_run_job_env(deploy)['TR_ASYNC_SETTLE_DECIDE_ROUTE'] == 'true'
