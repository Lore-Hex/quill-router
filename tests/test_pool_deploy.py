"""Pool (token auction) deploy wiring tests (P1-P8, T1-T19).

Exercises scripts/deploy/pool_database.py, scripts/deploy/pool_settings.sh,
scripts/deploy/pool_preflight.sh, scripts/deploy/pool_jobs.sh,
scripts/deploy/rollout.sh, scripts/deploy-gcp.sh,
.github/workflows/deploy-production.yml, and docs/runbook.md through the
deploy-script harness and the real Settings validator.
"""

from __future__ import annotations

import ast
import base64
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from psycopg.conninfo import conninfo_to_dict

from scripts.deploy import pool_database
from tests.deploy_script_harness import (
    SCRIPT_FIXTURES,
    DeployScriptHarness,
    HarnessRun,
    summarise,
)
from trusted_router.config import Settings, validate_auction_ca_pem

ROOT = Path(__file__).resolve().parents[1]
POOL_JOBS_SCRIPT = "scripts/deploy/pool_jobs.sh"
POOL_PREFLIGHT_SCRIPT = "scripts/deploy/pool_preflight.sh"
POOL_SETTINGS_SCRIPT = "scripts/deploy/pool_settings.sh"
POOL_DATABASE_SCRIPT = ROOT / "scripts" / "deploy" / "pool_database.py"
ROLLOUT_SCRIPT = "scripts/deploy/rollout.sh"
ORCHESTRATOR_SCRIPT = ROOT / "scripts" / "deploy-gcp.sh"
ORCHESTRATOR_SCRIPT_REL = "scripts/deploy-gcp.sh"
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "deploy-production.yml"
RUNBOOK_PATH = ROOT / "docs" / "runbook.md"
TOKEN_AUCTION_DIR = ROOT / "src" / "trusted_router" / "token_auction"

SYNTHETIC_HOST = "10.200.0.7"
SYNTHETIC_PROJECT = "quill-cloud-proxy"
SYNTHETIC_PROJECT_NUMBER = "44325983244"
SYNTHETIC_CONTROL_SA = f"trusted-router-control-run@{SYNTHETIC_PROJECT}.iam.gserviceaccount.com"
SYNTHETIC_CONTROL_LOGIN = f"trusted-router-control-run@{SYNTHETIC_PROJECT}.iam"
SYNTHETIC_SCHEDULER_SA = f"{SYNTHETIC_PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
SYNTHETIC_IMAGE = f"us-central1-docker.pkg.dev/{SYNTHETIC_PROJECT}/trusted-router/trusted-router:pooltest"
SYNTHETIC_DSN = (
    f"host={SYNTHETIC_HOST} port=5432 dbname=exchange "
    f"user={SYNTHETIC_CONTROL_LOGIN} sslmode=verify-ca connect_timeout=10"
)

SCHEMA_JOB = "trusted-router-pool-schema"
ROUND_JOB = "trusted-router-pool-round"
ROUND_SCHEDULE = "trusted-router-pool-round-every-minute"
PLACEHOLDER_CADENCE = "0 0 1 1 *"
REAL_CADENCE = "* * * * *"

# The rollout fixture as the harness defines it. A test patches the table
# more than once, and each patch must start from this one, not from the
# patch before it.
_ROLLOUT_FIXTURE = SCRIPT_FIXTURES[ROLLOUT_SCRIPT]
_ROLLOUT_MUTEX_ENV = ("TR_DEPLOY_MUTEX_OPERATION", "TR_DEPLOY_MUTEX_GENERATION")

# Throwaway self-signed test certificates (no private key exists for either;
# valid for a century). Tests that require an accepted CA PEM use these so
# pool_database.py's ssl loading check exercises real X.509 certificates.
TEST_CA_PEM_1 = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBVjCB/aADAgECAhRhY6Rm8DN6mBJcwi3kX5M9JU7KnzAKBggqhkjOPQQDAjAg\n"
    "MR4wHAYDVQQDDBVwb29sLWRlcGxveS10ZXN0LWNhLTEwIBcNMjYwMTAxMDAwMDAw\n"
    "WhgPMjEyNjAxMDEwMDAwMDBaMCAxHjAcBgNVBAMMFXBvb2wtZGVwbG95LXRlc3Qt\n"
    "Y2EtMTBZMBMGByqGSM49AgEGCCqGSM49AwEHA0IABPxP2FyYewjntfwPKdgCdv0Z\n"
    "CJWaTBPcFX7e2BygKFX1gzofO+z2rR1f5sI+AsXy0VveI/IGAJbJNRs2kw1llKaj\n"
    "EzARMA8GA1UdEwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDSAAwRQIhAJF44E7VVoSd\n"
    "ubMk1xfcWaLEFrF1PHj/XUyFlQnaH1V0AiBp7kw1dWjrkpIrfKl0+YG3OwVgfkQs\n"
    "6fENSDKwUbt/3Q==\n"
    "-----END CERTIFICATE-----"
)

TEST_CA_PEM_2 = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBVTCB/aADAgECAhRofuS1r2Pxyfzt/wFDqK9hhV2mYzAKBggqhkjOPQQDAjAg\n"
    "MR4wHAYDVQQDDBVwb29sLWRlcGxveS10ZXN0LWNhLTIwIBcNMjYwMTAxMDAwMDAw\n"
    "WhgPMjEyNjAxMDEwMDAwMDBaMCAxHjAcBgNVBAMMFXBvb2wtZGVwbG95LXRlc3Qt\n"
    "Y2EtMjBZMBMGByqGSM49AgEGCCqGSM49AwEHA0IABO3erfhyCi+LH7dBZWnK+PCR\n"
    "Cy0crXSBmy9x9jRp5bc/3IQcTEniwcTJPU3KlMVg48U3iTfdiKAQl54940WWeHij\n"
    "EzARMA8GA1UdEwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDRwAwRAIgb9hFGJWkpJrL\n"
    "JRueKCONa0w0ojx07wy7JvcLsbNii6ECICgIICRTWwRSc32eb180CFsLtDnLzZtu\n"
    "hRTzzqdIHbsX\n"
    "-----END CERTIFICATE-----"
)

SYNTHETIC_CA_PEM = TEST_CA_PEM_1


def _make_synthetic_cert(payload: bytes = bytes(range(256))) -> str:
    """Build PEM-shaped base64 from arbitrary bytes for refusal tests."""
    body = base64.encodebytes(payload).decode("ascii").strip()
    return f"-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----"


def _cert_lines(pem: str) -> list[str]:
    return [line for line in pem.splitlines() if line]


def _make_instance_doc(
    *,
    ip_addresses: list[dict[str, Any]] | None = None,
    ca_pem: str | None = SYNTHETIC_CA_PEM,
    include_server_ca: bool = True,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "name": "exchange-pg",
        "ipAddresses": (
            [{"type": "PRIVATE", "ipAddress": SYNTHETIC_HOST}]
            if ip_addresses is None
            else ip_addresses
        ),
    }
    if include_server_ca:
        server_ca: dict[str, Any] = {}
        if ca_pem is not None:
            server_ca["cert"] = ca_pem
        doc["serverCaCert"] = server_ca
    return doc


_STATEFUL_GCLOUD_FAKE = r"""#!/usr/bin/env python3
import fcntl
import os
import sys
from pathlib import Path


def record_argv(argv: list[str]) -> None:
    log_path = os.environ["HARNESS_ARGV_LOG"]
    parts = ["gcloud"] + [
        arg.replace("\n", "\\n").replace("\t", "\\t")
        for arg in argv
    ]
    line = "\t".join(parts) + "\n"
    with open(log_path, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(line)
        handle.flush()


def strip_global_project(argv: list[str]) -> list[str]:
    out: list[str] = []
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--project" and idx + 1 < len(argv):
            idx += 2
            continue
        if arg.startswith("--project="):
            idx += 1
            continue
        out.append(arg)
        idx += 1
    return out


def option_value(argv: list[str], name: str) -> str | None:
    prefix = f"{name}="
    for idx, arg in enumerate(argv):
        if arg.startswith(prefix):
            return arg[len(prefix):]
        if arg == name and idx + 1 < len(argv):
            return argv[idx + 1]
    return None


def main() -> int:
    raw_argv = sys.argv[1:]
    record_argv(raw_argv)
    args = strip_global_project(raw_argv)
    state_dir = Path(os.environ["POOL_FAKE_STATE_DIR"])
    state_dir.mkdir(parents=True, exist_ok=True)

    if len(args) >= 3 and args[:2] == ["projects", "describe"]:
        print("44325983244")
        return 0

    if len(args) >= 5 and args[:4] == ["artifacts", "docker", "images", "describe"]:
        if os.environ.get("POOL_FAKE_IMAGE_MISSING") == "1":
            print("ERROR: image not found", file=sys.stderr)
            return 1
        return 0

    if len(args) >= 4 and args[:3] == ["sql", "instances", "describe"]:
        doc_path = os.environ.get("POOL_FAKE_SQL_DOC_FILE", "")
        doc_text = (
            Path(doc_path).read_text(encoding="utf-8")
            if doc_path and Path(doc_path).is_file()
            else ""
        )
        if os.environ.get("POOL_FAKE_SQL_STDERR_DOC") == "1" and doc_text:
            print(f"DEBUG: HTTP response body: {doc_text}", file=sys.stderr)
        if os.environ.get("POOL_FAKE_SQL_FAIL") == "1":
            print("ERROR: PERMISSION_DENIED: cloudsql.instances.get", file=sys.stderr)
            return 1
        if not doc_text:
            print("ERROR: fake SQL document missing", file=sys.stderr)
            return 1
        sys.stdout.write(doc_text)
        return 0

    if len(args) >= 4 and args[:2] == ["run", "jobs"]:
        action = args[2]
        name = args[3]
        job_marker = state_dir / f"job.{name}"
        if action == "describe":
            if job_marker.is_file():
                return 0
            print(f"ERROR: job {name} not found", file=sys.stderr)
            return 1
        if action in {"create", "update"}:
            if action == "create" and job_marker.is_file():
                print(f"ERROR: job {name} already exists", file=sys.stderr)
                return 1
            if action == "update" and not job_marker.is_file():
                print(f"ERROR: job {name} does not exist", file=sys.stderr)
                return 1
            if os.environ.get("POOL_FAKE_JOB_FAIL") == name:
                env_val = option_value(args, "--set-env-vars") or ""
                if os.environ.get("POOL_FAKE_JOB_FAIL_ESCAPED") == "1":
                    env_val = env_val.replace("\n", "\\n")
                print(f"ERROR: gcloud failed for {name} with env {env_val}", file=sys.stderr)
                return 1
            job_marker.write_text(action + "\n", encoding="utf-8")
            # Emit noise on success to prove pool_jobs.sh suppresses mutation output.
            print(f"Job [{name}] {action}d.")
            return 0
        if action == "add-iam-policy-binding":
            if not job_marker.is_file():
                print(f"ERROR: cannot bind IAM on missing job {name}", file=sys.stderr)
                return 1
            return 0

    if len(args) >= 4 and args[:2] == ["scheduler", "jobs"]:
        action = args[2]
        if action == "describe":
            name = args[3]
            state_file = state_dir / f"scheduler.{name}.state"
            sched_file = state_dir / f"scheduler.{name}.schedule"
            if (
                os.environ.get("POOL_FAKE_DESCRIBE_FAIL_AFTER_UPDATE") == "1"
                and (state_dir / f"scheduler.{name}.updated").is_file()
            ):
                print(f"ERROR: simulated describe failure after update for {name}", file=sys.stderr)
                return 1
            if not state_file.is_file() or not sched_file.is_file():
                print(f"ERROR: NOT_FOUND: scheduler job {name}", file=sys.stderr)
                return 1
            state = state_file.read_text(encoding="utf-8").strip()
            schedule = sched_file.read_text(encoding="utf-8").strip()
            print(f"{state}\t{schedule}")
            return 0
        if action == "create" and len(args) >= 5 and args[3] == "http":
            name = args[4]
            state_file = state_dir / f"scheduler.{name}.state"
            sched_file = state_dir / f"scheduler.{name}.schedule"
            if state_file.is_file():
                print(f"ERROR: ALREADY_EXISTS: scheduler job {name}", file=sys.stderr)
                return 1
            cadence = option_value(args, "--schedule")
            if not cadence:
                print("ERROR: missing --schedule", file=sys.stderr)
                return 1
            state_file.write_text("ENABLED\n", encoding="utf-8")
            sched_file.write_text(cadence + "\n", encoding="utf-8")
            return 0
        if action == "pause":
            name = args[3]
            state_file = state_dir / f"scheduler.{name}.state"
            if not state_file.is_file():
                print(f"ERROR: NOT_FOUND: scheduler job {name}", file=sys.stderr)
                return 1
            current_state = state_file.read_text(encoding="utf-8").strip()
            if current_state != "ENABLED":
                print(
                    f"ERROR: FAILED_PRECONDITION: scheduler job {name} is {current_state}, not ENABLED",
                    file=sys.stderr,
                )
                return 1
            counter_file = state_dir / f"scheduler.{name}.pause_attempts"
            attempts = int(counter_file.read_text(encoding="utf-8").strip()) if counter_file.is_file() else 0
            attempts += 1
            counter_file.write_text(f"{attempts}\n", encoding="utf-8")
            fail_on = {
                token.strip()
                for token in os.environ.get("POOL_FAKE_PAUSE_FAIL_ON", "").split(",")
                if token.strip()
            }
            if "all" in fail_on or str(attempts) in fail_on:
                print(f"ERROR: simulated pause failure #{attempts}", file=sys.stderr)
                return 1
            state_file.write_text("PAUSED\n", encoding="utf-8")
            return 0
        if action == "resume":
            name = args[3]
            state_file = state_dir / f"scheduler.{name}.state"
            if not state_file.is_file():
                print(f"ERROR: NOT_FOUND: scheduler job {name}", file=sys.stderr)
                return 1
            state_file.write_text("ENABLED\n", encoding="utf-8")
            return 0
        if action == "update" and len(args) >= 5 and args[3] == "http":
            name = args[4]
            state_file = state_dir / f"scheduler.{name}.state"
            sched_file = state_dir / f"scheduler.{name}.schedule"
            if not state_file.is_file():
                print(f"ERROR: NOT_FOUND: scheduler job {name}", file=sys.stderr)
                return 1
            cadence = option_value(args, "--schedule")
            if not cadence:
                print("ERROR: missing --schedule", file=sys.stderr)
                return 1
            update_fail = os.environ.get("POOL_FAKE_UPDATE_FAIL", "")
            if update_fail == "before-apply":
                print(f"ERROR: simulated update failure before apply for {name}", file=sys.stderr)
                return 1
            sched_file.write_text(cadence + "\n", encoding="utf-8")
            (state_dir / f"scheduler.{name}.updated").write_text("1\n", encoding="utf-8")
            if os.environ.get("POOL_FAKE_UPDATE_RESUMES") == "1":
                state_file.write_text("ENABLED\n", encoding="utf-8")
            if update_fail == "after-apply":
                print(f"ERROR: simulated update failure after apply for {name}", file=sys.stderr)
                return 1
            return 0

    print(f"FAKE GCLOUD: unexpected command: {' '.join(raw_argv)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
"""


@pytest.fixture(scope="module")
def pool_jobs_harness(tmp_path_factory: pytest.TempPathFactory) -> DeployScriptHarness:
    harness = DeployScriptHarness(tmp_path_factory.mktemp("pool-jobs"))
    fake_gcloud = harness.bin / "gcloud"
    fake_gcloud.write_text(_STATEFUL_GCLOUD_FAKE, encoding="utf-8")
    fake_gcloud.chmod(0o755)
    return harness


@pytest.fixture(scope="module")
def rollout_harness(tmp_path_factory: pytest.TempPathFactory) -> DeployScriptHarness:
    return DeployScriptHarness(tmp_path_factory.mktemp("pool-rollout"))


def _gcloud_calls(run: HarnessRun, *command: str) -> list[list[str]]:
    return [
        call
        for call in run.calls
        if call[0] == "gcloud" and call[3 : 3 + len(command)] == list(command)
    ]


def _unescape_harness_arg(value: str) -> str:
    return value.replace("\\n", "\n").replace("\\t", "\t")


def _parse_set_env_vars(call: list[str]) -> dict[str, str]:
    raw = _unescape_harness_arg(call[call.index("--set-env-vars") + 1])
    assert raw.startswith("^|^"), raw
    return dict(item.split("=", 1) for item in raw.removeprefix("^|^").split("|"))


def _flag_value(call: list[str], flag: str) -> str:
    prefix = f"{flag}="
    for idx, arg in enumerate(call):
        if arg.startswith(prefix):
            return arg[len(prefix) :]
        if arg == flag and idx + 1 < len(call):
            return call[idx + 1]
    raise AssertionError(f"flag {flag} not found in {call}")


def _seed_fake_state(
    state_dir: Path,
    *,
    existing_jobs: tuple[str, ...] = (),
    scheduler_state: str | None = None,
    scheduler_cadence: str | None = None,
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    for job in existing_jobs:
        (state_dir / f"job.{job}").write_text("existing\n", encoding="utf-8")
    if scheduler_state is not None:
        assert scheduler_cadence is not None
        (state_dir / f"scheduler.{ROUND_SCHEDULE}.state").write_text(
            scheduler_state + "\n", encoding="utf-8"
        )
        (state_dir / f"scheduler.{ROUND_SCHEDULE}.schedule").write_text(
            scheduler_cadence + "\n", encoding="utf-8"
        )


def _read_fake_scheduler(state_dir: Path) -> tuple[str | None, str | None]:
    state_file = state_dir / f"scheduler.{ROUND_SCHEDULE}.state"
    sched_file = state_dir / f"scheduler.{ROUND_SCHEDULE}.schedule"
    if not state_file.is_file():
        return None, None
    return (
        state_file.read_text(encoding="utf-8").strip(),
        sched_file.read_text(encoding="utf-8").strip(),
    )


def _write_instance_doc_file(tmp_path: Path, instance_doc: dict[str, Any] | str | None) -> Path:
    doc_file = tmp_path / "instance.json"
    if instance_doc is None:
        doc_file.write_text(json.dumps(_make_instance_doc()), encoding="utf-8")
    elif isinstance(instance_doc, str):
        doc_file.write_text(instance_doc, encoding="utf-8")
    else:
        doc_file.write_text(json.dumps(instance_doc), encoding="utf-8")
    return doc_file


def _run_pool_jobs(
    harness: DeployScriptHarness,
    tmp_path: Path,
    *,
    mode: str | None,
    instance_doc: dict[str, Any] | str | None = None,
    image_missing: bool = False,
    sql_fail: bool = False,
    sql_stderr_doc: bool = False,
    pause_fail_on: str = "",
    update_resumes: bool = False,
    update_fail: str = "",
    describe_fail_after_update: bool = False,
    fail_job: str = "",
    fail_job_escaped: bool = False,
    existing_jobs: tuple[str, ...] = (),
    scheduler_state: str | None = None,
    scheduler_cadence: str | None = None,
    state_dir: Path | None = None,
) -> tuple[HarnessRun, Path]:
    if state_dir is None:
        state_dir = tmp_path / "state"
        _seed_fake_state(
            state_dir,
            existing_jobs=existing_jobs,
            scheduler_state=scheduler_state,
            scheduler_cadence=scheduler_cadence,
        )
    doc_file = _write_instance_doc_file(tmp_path, instance_doc)

    extra_env: dict[str, str] = {
        "IMAGE": SYNTHETIC_IMAGE,
        "POOL_FAKE_STATE_DIR": str(state_dir),
        "POOL_FAKE_SQL_DOC_FILE": str(doc_file),
    }
    if mode is not None:
        extra_env["TR_POOL_DEPLOY"] = mode
    if image_missing:
        extra_env["POOL_FAKE_IMAGE_MISSING"] = "1"
    if sql_fail:
        extra_env["POOL_FAKE_SQL_FAIL"] = "1"
    if sql_stderr_doc:
        extra_env["POOL_FAKE_SQL_STDERR_DOC"] = "1"
    if pause_fail_on:
        extra_env["POOL_FAKE_PAUSE_FAIL_ON"] = pause_fail_on
    if update_resumes:
        extra_env["POOL_FAKE_UPDATE_RESUMES"] = "1"
    if update_fail:
        extra_env["POOL_FAKE_UPDATE_FAIL"] = update_fail
    if describe_fail_after_update:
        extra_env["POOL_FAKE_DESCRIBE_FAIL_AFTER_UPDATE"] = "1"
    if fail_job:
        extra_env["POOL_FAKE_JOB_FAIL"] = fail_job
    if fail_job_escaped:
        extra_env["POOL_FAKE_JOB_FAIL_ESCAPED"] = "1"
    return harness.run(POOL_JOBS_SCRIPT, extra_env=extra_env), state_dir


def _run_pool_preflight(
    harness: DeployScriptHarness,
    tmp_path: Path,
    *,
    mode: str | None,
    allow_list: str | None = None,
    instance_doc: dict[str, Any] | str | None = None,
    sql_fail: bool = False,
    sql_stderr_doc: bool = False,
) -> HarnessRun:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    doc_file = _write_instance_doc_file(tmp_path, instance_doc)
    extra_env: dict[str, str] = {
        "POOL_FAKE_STATE_DIR": str(state_dir),
        "POOL_FAKE_SQL_DOC_FILE": str(doc_file),
    }
    if mode is not None:
        extra_env["TR_POOL_DEPLOY"] = mode
    if allow_list is not None:
        extra_env["TR_AUCTION_ALLOWED_WORKSPACES"] = allow_list
    if sql_fail:
        extra_env["POOL_FAKE_SQL_FAIL"] = "1"
    if sql_stderr_doc:
        extra_env["POOL_FAKE_SQL_STDERR_DOC"] = "1"
    return harness.run(POOL_PREFLIGHT_SCRIPT, extra_env=extra_env)


def _with_rollout_sql_fixture(
    monkeypatch: pytest.MonkeyPatch,
    *,
    instance_doc: dict[str, Any] | str | None = None,
    sql_fail: bool = False,
) -> None:
    fixture = _ROLLOUT_FIXTURE
    if sql_fail:
        monkeypatch.setitem(
            SCRIPT_FIXTURES,
            ROLLOUT_SCRIPT,
            replace(fixture, failures=(r"sql instances describe", *fixture.failures)),
        )
        return
    body = (
        json.dumps(_make_instance_doc())
        if instance_doc is None
        else (instance_doc if isinstance(instance_doc, str) else json.dumps(instance_doc))
    )
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        ROLLOUT_SCRIPT,
        replace(
            fixture,
            responses=(
                (r"sql instances describe exchange-pg --format=json", body),
                *fixture.responses,
            ),
        ),
    )


def _deploys_by_region(run: HarnessRun) -> dict[str, list[str]]:
    deploys = _gcloud_calls(run, "run", "deploy")
    assert deploys, summarise(run)
    by_region: dict[str, list[str]] = {}
    for call in deploys:
        region = _flag_value(call, "--region")
        assert region not in by_region
        by_region[region] = call
    return by_region


# -- T1 & T2: opt-in gating for pool_jobs.sh ---------------------------------------


@pytest.mark.parametrize("mode", [None, "", "0"], ids=["unset", "empty", "zero"])
def test_t1_pool_jobs_off_modes_issue_no_commands(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    mode: str | None,
) -> None:
    run, _ = _run_pool_jobs(pool_jobs_harness, tmp_path, mode=mode)
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    assert run.stdout == ""
    assert "opt-in" in run.stderr.lower() and "skipping" in run.stderr.lower()


@pytest.mark.parametrize(
    "bad_mode",
    ["true", "DARK", "2", " 1", "dark "],
    ids=["true", "DARK", "two", "leading-space", "trailing-space"],
)
def test_t2_pool_jobs_unknown_modes_fail_without_commands(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    bad_mode: str,
) -> None:
    run, _ = _run_pool_jobs(pool_jobs_harness, tmp_path, mode=bad_mode)
    assert run.returncode != 0
    assert run.calls == [], run.calls
    assert run.stdout == ""
    assert "TR_POOL_DEPLOY" in run.stderr
    for accepted in ("0", "dark", "1"):
        assert accepted in run.stderr


# -- T3: first armed release of pool_jobs.sh ---------------------------------------


@pytest.mark.parametrize("mode", ["dark", "1"])
def test_t3_pool_jobs_first_armed_release_creates_jobs_and_paused_schedule(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    run, state_dir = _run_pool_jobs(pool_jobs_harness, tmp_path, mode=mode)
    assert run.returncode == 0, summarise(run)

    # Neither the database address, the connection string, nor any CA line may leak.
    combined_output = run.stdout + run.stderr
    assert SYNTHETIC_HOST not in combined_output
    assert SYNTHETIC_DSN not in combined_output
    assert SYNTHETIC_CA_PEM not in combined_output
    for cert_line in _cert_lines(SYNTHETIC_CA_PEM):
        assert cert_line not in combined_output

    # The image lookup must ask about the exact image handed to the script.
    (image_call,) = _gcloud_calls(run, "artifacts", "docker", "images", "describe")
    assert image_call[7:] == [SYNTHETIC_IMAGE]

    # Both jobs created with exact flags and environments.
    (schema_create,) = _gcloud_calls(run, "run", "jobs", "create", SCHEMA_JOB)
    (round_create,) = _gcloud_calls(run, "run", "jobs", "create", ROUND_JOB)
    assert not _gcloud_calls(run, "run", "jobs", "update")

    expected_common_env = {
        "TR_ENVIRONMENT": "worker",
        "TR_SERVICE_SURFACE": "control",
        "TR_STORAGE_BACKEND": "spanner-clickhouse",
        "TR_GCP_PROJECT_ID": SYNTHETIC_PROJECT,
        "TR_SPANNER_INSTANCE_ID": "trusted-router-nam6",
        "TR_SPANNER_DATABASE_ID": "trusted-router",
        "TR_SPANNER_POOL_SIZE": "2",
        "TR_AUCTION_ENABLED": "true",
        "TR_AUCTION_DATABASE_URL": SYNTHETIC_DSN,
        "TR_AUCTION_DATABASE_AUTH": "gcp-iam",
        "TR_AUCTION_DATABASE_CA_PEM": SYNTHETIC_CA_PEM,
    }
    expected_auction_keys = {
        "TR_AUCTION_ENABLED",
        "TR_AUCTION_DATABASE_URL",
        "TR_AUCTION_DATABASE_AUTH",
        "TR_AUCTION_DATABASE_CA_PEM",
    }

    for call, expected_args, expected_timeout, extra_env in (
        (schema_create, "-m,trusted_router.token_auction.schema_cli", "5m", {}),
        (
            round_create,
            "-m,trusted_router.token_auction.tick_cli,--budget-seconds,40",
            "150s",
            {"TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED": "true"},
        ),
    ):
        assert _flag_value(call, "--region") == "us-central1"
        assert _flag_value(call, "--image") == SYNTHETIC_IMAGE
        assert _flag_value(call, "--command") == "/app/.venv/bin/python"
        assert _flag_value(call, "--args") == expected_args
        assert _flag_value(call, "--service-account") == SYNTHETIC_CONTROL_SA
        assert SYNTHETIC_SCHEDULER_SA not in call
        assert _flag_value(call, "--network") == "default"
        assert _flag_value(call, "--subnet") == "default"
        assert _flag_value(call, "--vpc-egress") == "private-ranges-only"
        assert _flag_value(call, "--set-secrets") == "TR_SENTRY_DSN=trustedrouter-sentry-dsn:latest"
        assert _flag_value(call, "--max-retries") == "0"
        assert _flag_value(call, "--task-timeout") == expected_timeout
        assert _flag_value(call, "--cpu") == "1"
        assert _flag_value(call, "--memory") == "512Mi"
        assert "--quiet" in call

        env = _parse_set_env_vars(call)
        assert env == {**expected_common_env, **extra_env}
        assert {k for k in env if k.startswith("TR_AUCTION_")} == expected_auction_keys

        # Validate the emitted connection string with psycopg and Settings.
        parsed_dsn = conninfo_to_dict(env["TR_AUCTION_DATABASE_URL"])
        assert parsed_dsn == {
            "host": SYNTHETIC_HOST,
            "port": "5432",
            "dbname": "exchange",
            "user": SYNTHETIC_CONTROL_LOGIN,
            "sslmode": "verify-ca",
            "connect_timeout": "10",
        }
        assert env["TR_AUCTION_DATABASE_CA_PEM"] == SYNTHETIC_CA_PEM

        with monkeypatch.context() as isolated:
            for key in list(os.environ):
                if key.startswith("TR_"):
                    isolated.delenv(key)
            for key, value in env.items():
                isolated.setenv(key, value)
            isolated.setenv("TR_SENTRY_DSN", "https://key@example.invalid/1")
            settings = Settings(_env_file=None)  # type: ignore[call-arg]
        assert settings.auction_enabled is True
        assert settings.auction_database_auth == "gcp-iam"

    # Only the round job gets the scheduler invoker IAM binding.
    iam_calls = _gcloud_calls(run, "run", "jobs", "add-iam-policy-binding")
    assert len(iam_calls) == 1
    assert iam_calls[0][6] == ROUND_JOB
    assert _flag_value(iam_calls[0], "--region") == "us-central1"
    assert _flag_value(iam_calls[0], "--member") == f"serviceAccount:{SYNTHETIC_SCHEDULER_SA}"
    assert _flag_value(iam_calls[0], "--role") == "roles/run.invoker"

    # Scheduler creation order: describe -> create(placeholder) -> pause -> describe -> update(real) -> describe.
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    sched_actions = [call[5] for call in sched_calls]
    assert sched_actions == ["describe", "create", "pause", "describe", "update", "describe"]

    expected_scheduler_uri = (
        f"https://us-central1-run.googleapis.com/apis/run.googleapis.com/v1/"
        f"namespaces/{SYNTHETIC_PROJECT}/jobs/{ROUND_JOB}:run"
    )
    for call, expected_cadence in (
        (sched_calls[1], PLACEHOLDER_CADENCE),
        (sched_calls[4], REAL_CADENCE),
    ):
        assert call[6] == "http" and call[7] == ROUND_SCHEDULE
        assert _flag_value(call, "--schedule") == expected_cadence
        assert _flag_value(call, "--location") == "us-central1"
        assert _flag_value(call, "--time-zone") == "UTC"
        assert _flag_value(call, "--uri") == expected_scheduler_uri
        assert _flag_value(call, "--http-method") == "POST"
        assert _flag_value(call, "--oauth-service-account-email") == SYNTHETIC_SCHEDULER_SA
        assert _flag_value(call, "--attempt-deadline") == "30s"
        assert _flag_value(call, "--max-retry-attempts") == "0"
    assert REAL_CADENCE not in sched_calls[1]

    assert _read_fake_scheduler(state_dir) == ("PAUSED", REAL_CADENCE)

    # Forbidden actions must never appear.
    assert not _gcloud_calls(run, "scheduler", "jobs", "resume")
    assert not _gcloud_calls(run, "scheduler", "jobs", "run")
    assert not _gcloud_calls(run, "scheduler", "jobs", "delete")
    assert not _gcloud_calls(run, "run", "jobs", "execute")


def test_t3_job_mutation_failure_redacts_database_values(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    for subdir, escaped in (("verbatim", False), ("escaped", True)):
        case_dir = tmp_path / subdir
        case_dir.mkdir()
        run, _ = _run_pool_jobs(
            pool_jobs_harness,
            case_dir,
            mode="dark",
            fail_job=SCHEMA_JOB,
            fail_job_escaped=escaped,
        )
        assert run.returncode != 0
        combined = run.stdout + run.stderr
        assert "[redacted]" in run.stderr
        assert SYNTHETIC_HOST not in combined
        assert SYNTHETIC_DSN not in combined
        assert SYNTHETIC_CA_PEM not in combined
        for cert_line in _cert_lines(SYNTHETIC_CA_PEM):
            assert cert_line not in combined


# -- T4-T8: scheduler state machine ------------------------------------------------


@pytest.mark.parametrize("initial_state", ["ENABLED", "PAUSED"])
def test_t4_existing_real_cadence_schedule_is_left_untouched(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    initial_state: str,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="1",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB),
        scheduler_state=initial_state,
        scheduler_cadence=REAL_CADENCE,
    )
    assert run.returncode == 0, summarise(run)
    assert [call[6] for call in _gcloud_calls(run, "run", "jobs", "update")] == [
        SCHEMA_JOB,
        ROUND_JOB,
    ]
    assert not _gcloud_calls(run, "run", "jobs", "create")

    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == ["describe"]
    assert _read_fake_scheduler(state_dir) == (initial_state, REAL_CADENCE)
    assert "left as it is" in run.stderr


@pytest.mark.parametrize("initial_state", ["ENABLED", "PAUSED"])
def test_t5_existing_other_cadence_schedule_warns_and_is_left_untouched(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    initial_state: str,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB),
        scheduler_state=initial_state,
        scheduler_cadence="*/5 * * * *",
    )
    assert run.returncode == 0, summarise(run)
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == ["describe"]
    assert _read_fake_scheduler(state_dir) == (initial_state, "*/5 * * * *")
    assert any(line.startswith("WARNING:") for line in run.stderr.splitlines()), run.stderr


@pytest.mark.parametrize("initial_state", ["ENABLED", "PAUSED"])
def test_t6_unfinished_placeholder_schedule_is_finished_paused(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    initial_state: str,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB),
        scheduler_state=initial_state,
        scheduler_cadence=PLACEHOLDER_CADENCE,
    )
    assert run.returncode == 0, summarise(run)
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    actions = [call[5] for call in sched_calls]
    assert "create" not in actions
    if initial_state == "ENABLED":
        assert actions == ["describe", "pause", "describe", "update", "describe"]
    else:
        assert actions == ["describe", "describe", "update", "describe"]
    assert _read_fake_scheduler(state_dir) == ("PAUSED", REAL_CADENCE)


def test_t7_first_pause_failure_stops_before_update_leaving_placeholder(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        pause_fail_on="1",
    )
    assert run.returncode != 0
    assert not _gcloud_calls(run, "scheduler", "jobs", "update")
    assert _read_fake_scheduler(state_dir) == ("ENABLED", PLACEHOLDER_CADENCE)
    assert "next release will finish the creation" in run.stderr


def test_t8_update_resuming_schedule_repauses_with_warning(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        update_resumes=True,
    )
    assert run.returncode == 0, summarise(run)
    sched_actions = [call[5] for call in _gcloud_calls(run, "scheduler", "jobs")]
    assert sched_actions == [
        "describe",
        "create",
        "pause",
        "describe",
        "update",
        "describe",
        "pause",
        "describe",
    ]
    assert _read_fake_scheduler(state_dir) == ("PAUSED", REAL_CADENCE)
    assert any(line.startswith("WARNING:") for line in run.stderr.splitlines()), run.stderr


def test_t8_update_resuming_and_second_pause_failing_emits_critical(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        update_resumes=True,
        pause_fail_on="2",
    )
    assert run.returncode != 0
    assert _read_fake_scheduler(state_dir) == ("ENABLED", REAL_CADENCE)
    critical_lines = [line for line in run.stderr.splitlines() if line.startswith("CRITICAL:")]
    assert critical_lines, run.stderr
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs pause "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in critical_lines[0]


def _assert_no_forbidden_scheduler_actions(run: HarnessRun) -> None:
    assert not _gcloud_calls(run, "scheduler", "jobs", "resume")
    assert not _gcloud_calls(run, "scheduler", "jobs", "delete")
    assert not _gcloud_calls(run, "scheduler", "jobs", "run")


def test_t8_update_applying_resuming_and_exiting_nonzero_repauses_with_error(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        update_resumes=True,
        update_fail="after-apply",
    )
    assert run.returncode == 1
    assert _read_fake_scheduler(state_dir) == ("PAUSED", REAL_CADENCE)
    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert error_lines, run.stderr
    assert not any(line.startswith("CRITICAL:") for line in run.stderr.splitlines()), run.stderr
    assert "PAUSED" in error_lines[-1], run.stderr
    assert "leaves the schedule alone" in error_lines[-1], run.stderr
    assert "next release will finish" not in run.stderr
    _assert_no_forbidden_scheduler_actions(run)


def test_t8_update_resuming_with_failing_readback_attempts_pause_and_emits_critical(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        update_resumes=True,
        describe_fail_after_update=True,
    )
    assert run.returncode == 1
    # The blind pause ran after the failing read-back and left the schedule PAUSED.
    sched_actions = [call[5] for call in _gcloud_calls(run, "scheduler", "jobs")]
    update_idx = sched_actions.index("update")
    assert "pause" in sched_actions[update_idx + 1 :], sched_actions
    assert _read_fake_scheduler(state_dir) == ("PAUSED", REAL_CADENCE)
    critical_lines = [line for line in run.stderr.splitlines() if line.startswith("CRITICAL:")]
    assert critical_lines, run.stderr
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs describe "
        f"{ROUND_SCHEDULE} --location=us-central1 --format='value(state,schedule)'"
    ) in critical_lines[0]
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs pause "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in critical_lines[0]
    _assert_no_forbidden_scheduler_actions(run)


def test_t8_update_failing_before_apply_leaves_placeholder_and_next_run_finishes(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    first_run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        update_fail="before-apply",
    )
    assert first_run.returncode == 1
    # Even when the schedule stayed PAUSED, the blind pause was attempted and its
    # FAILED_PRECONDITION refusal was tolerated before reading PAUSED back.
    sched_actions = [call[5] for call in _gcloud_calls(first_run, "scheduler", "jobs")]
    update_idx = sched_actions.index("update")
    assert "pause" in sched_actions[update_idx + 1 :], sched_actions
    assert _read_fake_scheduler(state_dir) == ("PAUSED", PLACEHOLDER_CADENCE)
    error_lines = [line for line in first_run.stderr.splitlines() if line.startswith("ERROR:")]
    assert error_lines, first_run.stderr
    assert not any(line.startswith("CRITICAL:") for line in first_run.stderr.splitlines()), first_run.stderr
    assert "PAUSED" in error_lines[-1], first_run.stderr
    assert "leaves the schedule alone" in error_lines[-1], first_run.stderr
    assert "next release will finish" not in first_run.stderr
    _assert_no_forbidden_scheduler_actions(first_run)

    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second_run, _ = _run_pool_jobs(
        pool_jobs_harness,
        second_dir,
        mode="dark",
        state_dir=state_dir,
    )
    assert second_run.returncode == 0, summarise(second_run)
    assert _read_fake_scheduler(state_dir) == ("PAUSED", REAL_CADENCE)
    _assert_no_forbidden_scheduler_actions(second_run)


# -- T9 & T10: fail-closed before any mutation -------------------------------------


_POOL_DB_FAILURE_CASES: tuple[tuple[str, dict[str, Any], str, str], ...] = (
    ("sql-read-fails", {"sql_fail": True}, SYNTHETIC_HOST, "cannot read the Cloud SQL instance"),
    ("not-json", {"instance_doc": "not json at all"}, SYNTHETIC_HOST, "private address cannot be used"),
    (
        "no-private-address",
        {"instance_doc": _make_instance_doc(ip_addresses=[{"type": "PRIMARY", "ipAddress": "34.120.0.1"}])},
        "34.120.0.1",
        "private address cannot be used",
    ),
    (
        "two-private-addresses",
        {
            "instance_doc": _make_instance_doc(
                ip_addresses=[
                    {"type": "PRIVATE", "ipAddress": SYNTHETIC_HOST},
                    {"type": "PRIVATE", "ipAddress": "10.200.0.8"},
                ]
            )
        },
        SYNTHETIC_HOST,
        "private address cannot be used",
    ),
    (
        "public-in-private",
        {"instance_doc": _make_instance_doc(ip_addresses=[{"type": "PRIVATE", "ipAddress": "8.8.8.8"}])},
        "8.8.8.8",
        "private address cannot be used",
    ),
    (
        "no-certificate",
        {"instance_doc": _make_instance_doc(include_server_ca=False)},
        SYNTHETIC_HOST,
        "certificate authority cannot be used",
    ),
    (
        "trailing-text-cert",
        {"instance_doc": _make_instance_doc(ca_pem=SYNTHETIC_CA_PEM + "\nextra-text")},
        SYNTHETIC_HOST,
        "certificate authority cannot be used",
    ),
    (
        "private-key-block",
        {
            "instance_doc": _make_instance_doc(
                ca_pem="-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
            )
        },
        SYNTHETIC_HOST,
        "certificate authority cannot be used",
    ),
    (
        "non-cert-aaaa",
        {
            "instance_doc": _make_instance_doc(
                ca_pem="-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"
            )
        },
        SYNTHETIC_HOST,
        "certificate authority cannot be used",
    ),
    (
        "non-cert-arbitrary-bytes",
        {"instance_doc": _make_instance_doc(ca_pem=_make_synthetic_cert())},
        SYNTHETIC_HOST,
        "certificate authority cannot be used",
    ),
    (
        "real-cert-then-non-cert",
        {"instance_doc": _make_instance_doc(ca_pem=f"{TEST_CA_PEM_1}\n{_make_synthetic_cert()}")},
        SYNTHETIC_HOST,
        "certificate authority cannot be used",
    ),
)


@pytest.mark.parametrize(
    ("case_id", "kwargs", "leaked_host", "expected_reason"),
    _POOL_DB_FAILURE_CASES,
    ids=[case[0] for case in _POOL_DB_FAILURE_CASES],
)
def test_t9_pool_jobs_fails_closed_before_any_mutation(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    case_id: str,
    kwargs: dict[str, Any],
    leaked_host: str,
    expected_reason: str,
) -> None:
    run, _ = _run_pool_jobs(pool_jobs_harness, tmp_path, mode="dark", **kwargs)
    assert run.returncode != 0
    _assert_only_reads_before_refusal(
        run,
        image_checks=1,
        sql_reads=3 if case_id == "sql-read-fails" else 1,
    )
    assert any(
        line.startswith("ERROR: Pool is switched on (TR_POOL_DEPLOY) but ")
        for line in run.stderr.splitlines()
    ), run.stderr
    assert expected_reason in run.stderr, run.stderr
    combined = run.stdout + run.stderr
    assert leaked_host not in combined
    assert SYNTHETIC_HOST not in combined
    for cert_line in _cert_lines(TEST_CA_PEM_1):
        assert cert_line not in combined
    assert "AAECAwQFBgc" not in combined


def test_t9_sql_describe_stderr_is_discarded_and_refusal_names_command(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    ok_run = _run_pool_preflight(
        pool_jobs_harness,
        ok_dir,
        mode="dark",
        sql_stderr_doc=True,
    )
    assert ok_run.returncode == 0, summarise(ok_run)
    _assert_only_reads_before_refusal(ok_run, sql_reads=1)
    ok_combined = ok_run.stdout + ok_run.stderr
    assert "HTTP response" not in ok_combined
    assert SYNTHETIC_HOST not in ok_combined
    assert SYNTHETIC_DSN not in ok_combined
    for cert_line in _cert_lines(SYNTHETIC_CA_PEM):
        assert cert_line not in ok_combined

    fail_dir = tmp_path / "fail"
    fail_dir.mkdir()
    fail_run = _run_pool_preflight(
        pool_jobs_harness,
        fail_dir,
        mode="dark",
        sql_fail=True,
        sql_stderr_doc=True,
    )
    assert fail_run.returncode == 1
    _assert_only_reads_before_refusal(fail_run, sql_reads=3)
    fail_combined = fail_run.stdout + fail_run.stderr
    assert "HTTP response" not in fail_combined
    assert "PERMISSION_DENIED" not in fail_combined
    assert SYNTHETIC_HOST not in fail_combined
    assert SYNTHETIC_DSN not in fail_combined
    for cert_line in _cert_lines(SYNTHETIC_CA_PEM):
        assert cert_line not in fail_combined
    assert (
        f"gcloud sql instances describe exchange-pg --project {SYNTHETIC_PROJECT}"
        in fail_run.stderr
    )


def test_t10_pool_jobs_missing_image_stops_before_mutation(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, _ = _run_pool_jobs(pool_jobs_harness, tmp_path, mode="dark", image_missing=True)
    assert run.returncode != 0
    _assert_only_reads_before_refusal(run, image_checks=1, sql_reads=0)
    (image_call,) = _gcloud_calls(run, "artifacts", "docker", "images", "describe")
    assert image_call[7:] == [SYNTHETIC_IMAGE]
    assert SYNTHETIC_IMAGE in run.stderr


# -- T11: sourcing pool_settings.sh runs nothing -----------------------------------


@pytest.mark.parametrize("mode", [None, "dark", "1"], ids=["unset", "dark", "live"])
def test_t11_sourcing_pool_settings_runs_nothing(
    rollout_harness: DeployScriptHarness,
    mode: str | None,
) -> None:
    script = rollout_harness.write_script(
        "scripts/deploy/_test_source_pool_settings.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pool_settings.sh"\n',
    )
    extra_env = {"TR_POOL_DEPLOY": mode} if mode is not None else None
    run = rollout_harness.run(script, extra_env=extra_env)
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    assert run.stdout == ""
    assert run.stderr == ""


# -- T12-T15: rollout.sh behavior --------------------------------------------------


def _assert_only_reads_before_refusal(
    run: HarnessRun,
    *,
    sql_reads: int,
    image_checks: int = 0,
) -> None:
    """A refused release ran nothing but the reads that precede the refusal.

    The only calls on record may be: one project lookup from sourcing _lib.sh,
    then the image lookup when the script got that far, then the Cloud SQL
    instance reads (with sleep pauses ignored), in that exact order and
    nothing else at all.
    """
    kinds: list[tuple[str, ...]] = []
    for call in run.calls:
        if call[0] == "sleep":
            continue
        assert call[0] == "gcloud", call
        if call[3:5] == ["projects", "describe"]:
            kinds.append(("projects", "describe"))
        elif call[3:7] == ["artifacts", "docker", "images", "describe"]:
            kinds.append(("artifacts", "docker", "images", "describe"))
        elif call[3:6] == ["sql", "instances", "describe"]:
            kinds.append(("sql", "instances", "describe"))
        else:
            raise AssertionError(f"unexpected command before refusal: {call}")
    expected: list[tuple[str, ...]] = [("projects", "describe")]
    expected += [("artifacts", "docker", "images", "describe")] * image_checks
    expected += [("sql", "instances", "describe")] * sql_reads
    assert kinds == expected, run.calls


def _normalize_rollout_calls(calls: list[list[str]]) -> list[list[str]]:
    """Strip per-run temp directory names from mutex state-file downloads."""
    return sorted(
        [
            re.sub(r"/run-\d+/tmp/tr-[^/]+/", "/run-N/tmp/tr-TMP/", arg)
            for arg in call
        ]
        for call in calls
    )


def test_t12_rollout_off_modes_are_identical_and_ignore_allow_list(
    rollout_harness: DeployScriptHarness,
) -> None:
    """Prove what an in-tree test can hold about Pool's off path, and name its limit.

    This proves that every off spelling (unset, empty, `0`) and a stray or
    malformed TR_AUCTION_ALLOWED_WORKSPACES produce identical cloud calls, with
    no `sql instances` call and no `TR_AUCTION_` argument anywhere. It does NOT
    prove equality with the commit before Pool: once that commit is gone a test
    cannot run it, so byte-for-byte equality with the pre-Pool release is shown
    once in the pull request by running both commits.
    """
    base_env = {"TR_DEPLOY_TARGET_REGIONS": "us-central1,us-east4"}
    run_unset = rollout_harness.run(ROLLOUT_SCRIPT, extra_env=base_env)
    run_empty = rollout_harness.run(
        ROLLOUT_SCRIPT, extra_env={**base_env, "TR_POOL_DEPLOY": ""}
    )
    run_zero = rollout_harness.run(
        ROLLOUT_SCRIPT, extra_env={**base_env, "TR_POOL_DEPLOY": "0"}
    )
    run_with_list = rollout_harness.run(
        ROLLOUT_SCRIPT,
        extra_env={**base_env, "TR_AUCTION_ALLOWED_WORKSPACES": "ws-alpha,ws-beta"},
    )
    run_with_garbage = rollout_harness.run(
        ROLLOUT_SCRIPT,
        extra_env={**base_env, "TR_AUCTION_ALLOWED_WORKSPACES": "bad value|with spaces,"},
    )

    runs = (run_unset, run_empty, run_zero, run_with_list, run_with_garbage)
    for run in runs:
        assert run.returncode == 0, summarise(run)
        assert not _gcloud_calls(run, "sql", "instances"), run.calls
        assert not any("sql" in call and "instances" in call for call in run.calls), run.calls
        assert not any("TR_AUCTION_" in arg for call in run.calls for arg in call)
        assert "Pool deploy" not in run.stderr

    baseline = _normalize_rollout_calls(run_unset.calls)
    for other in runs[1:]:
        assert _normalize_rollout_calls(other.calls) == baseline


def test_t13_rollout_dark_adds_only_auction_env_and_validates(
    rollout_harness: DeployScriptHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_rollout_sql_fixture(monkeypatch)
    base_env = {"TR_DEPLOY_TARGET_REGIONS": "us-central1,us-east4"}

    off_run = rollout_harness.run(ROLLOUT_SCRIPT, extra_env=base_env)
    assert off_run.returncode == 0, summarise(off_run)
    off_envs = {
        region: _parse_set_env_vars(call)
        for region, call in _deploys_by_region(off_run).items()
    }

    dark_run = rollout_harness.run(
        ROLLOUT_SCRIPT, extra_env={**base_env, "TR_POOL_DEPLOY": "dark"}
    )
    assert dark_run.returncode == 0, summarise(dark_run)
    assert not any("TR_AUCTION_ENABLED=true" in arg for call in dark_run.calls for arg in call)
    combined = dark_run.stdout + dark_run.stderr
    assert SYNTHETIC_HOST not in combined
    assert SYNTHETIC_DSN not in combined
    assert SYNTHETIC_CA_PEM not in combined
    assert "dark" in dark_run.stderr

    dark_deploys = _deploys_by_region(dark_run)
    assert set(dark_deploys) == set(off_envs)
    for region, call in dark_deploys.items():
        env = _parse_set_env_vars(call)
        assert env["TR_AUCTION_ENABLED"] == "false"
        assert env["TR_AUCTION_DATABASE_URL"] == SYNTHETIC_DSN
        assert env["TR_AUCTION_DATABASE_AUTH"] == "gcp-iam"
        assert env["TR_AUCTION_DATABASE_CA_PEM"] == SYNTHETIC_CA_PEM
        assert "TR_AUCTION_ALLOWED_WORKSPACES" not in env
        other = {k: v for k, v in env.items() if not k.startswith("TR_AUCTION_")}
        assert other == off_envs[region]

        validated = Settings(
            _env_file=None,  # type: ignore[call-arg]
            environment="worker",
            service_surface="control",
            auction_enabled=False,
            auction_database_url=env["TR_AUCTION_DATABASE_URL"],
            auction_database_auth=env["TR_AUCTION_DATABASE_AUTH"],  # type: ignore[arg-type]
            auction_database_ca_pem=env["TR_AUCTION_DATABASE_CA_PEM"],
        )
        assert validated.auction_enabled is False

    # With an explicit allow-list in dark mode, the list is passed.
    dark_list_run = rollout_harness.run(
        ROLLOUT_SCRIPT,
        extra_env={
            **base_env,
            "TR_POOL_DEPLOY": "dark",
            "TR_AUCTION_ALLOWED_WORKSPACES": "ws-one,ws_two",
        },
    )
    assert dark_list_run.returncode == 0, summarise(dark_list_run)
    for call in _deploys_by_region(dark_list_run).values():
        env = _parse_set_env_vars(call)
        assert env["TR_AUCTION_ENABLED"] == "false"
        assert env["TR_AUCTION_ALLOWED_WORKSPACES"] == "ws-one,ws_two"
    assert "ws-one" not in dark_list_run.stdout + dark_list_run.stderr
    assert "ws_two" not in dark_list_run.stdout + dark_list_run.stderr

    # With `*` in dark mode, no allow-list env var is passed.
    dark_star_run = rollout_harness.run(
        ROLLOUT_SCRIPT,
        extra_env={
            **base_env,
            "TR_POOL_DEPLOY": "dark",
            "TR_AUCTION_ALLOWED_WORKSPACES": "*",
        },
    )
    assert dark_star_run.returncode == 0, summarise(dark_star_run)
    for call in _deploys_by_region(dark_star_run).values():
        assert "TR_AUCTION_ALLOWED_WORKSPACES" not in _parse_set_env_vars(call)


def test_t14_rollout_live_allow_list_enforcement(
    rollout_harness: DeployScriptHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_rollout_sql_fixture(monkeypatch)
    base_env = {"TR_DEPLOY_TARGET_REGIONS": "us-central1,us-east4", "TR_POOL_DEPLOY": "1"}

    # Explicit workspace list: enabled + list passed, ids not logged, count logged.
    list_run = rollout_harness.run(
        ROLLOUT_SCRIPT,
        extra_env={**base_env, "TR_AUCTION_ALLOWED_WORKSPACES": "ws-alpha,ws-beta"},
    )
    assert list_run.returncode == 0, summarise(list_run)
    for call in _deploys_by_region(list_run).values():
        env = _parse_set_env_vars(call)
        assert env["TR_AUCTION_ENABLED"] == "true"
        assert env["TR_AUCTION_ALLOWED_WORKSPACES"] == "ws-alpha,ws-beta"
    combined = list_run.stdout + list_run.stderr
    assert "ws-alpha" not in combined and "ws-beta" not in combined
    assert "2 listed workspaces" in list_run.stderr

    # Wildcard `*`: enabled + no allow-list var passed.
    star_run = rollout_harness.run(
        ROLLOUT_SCRIPT,
        extra_env={**base_env, "TR_AUCTION_ALLOWED_WORKSPACES": "*"},
    )
    assert star_run.returncode == 0, summarise(star_run)
    for call in _deploys_by_region(star_run).values():
        env = _parse_set_env_vars(call)
        assert env["TR_AUCTION_ENABLED"] == "true"
        assert "TR_AUCTION_ALLOWED_WORKSPACES" not in env
    assert "EVERY workspace" in star_run.stderr

    # Unset or empty in live mode: refused before the deploy mutex and before
    # any run deploy, both when inheriting the workflow's lease and on a direct
    # run where rollout.sh would otherwise acquire the lease itself.
    for omit_env in ((), _ROLLOUT_MUTEX_ENV):
        for extra in ({}, {"TR_AUCTION_ALLOWED_WORKSPACES": ""}):
            missing_run = rollout_harness.run(
                ROLLOUT_SCRIPT,
                extra_env={**base_env, **extra},
                omit_env=omit_env,
            )
            assert missing_run.returncode != 0
            assert not _gcloud_calls(missing_run, "run", "deploy")
            _assert_only_reads_before_refusal(missing_run, sql_reads=0)
            assert (
                "ERROR: Pool is being switched on for customers (TR_POOL_DEPLOY=1) "
                "but TR_AUCTION_ALLOWED_WORKSPACES is not set."
            ) in missing_run.stderr

        # Malformed lists: refused before any run deploy, value never repeated.
        for bad_list in ("ws-1 ws-2", "ws-1|ws-2", "ws-1,", ",ws-1", "ws-1,,ws-2"):
            bad_run = rollout_harness.run(
                ROLLOUT_SCRIPT,
                extra_env={**base_env, "TR_AUCTION_ALLOWED_WORKSPACES": bad_list},
                omit_env=omit_env,
            )
            assert bad_run.returncode != 0
            assert not _gcloud_calls(bad_run, "run", "deploy")
            _assert_only_reads_before_refusal(bad_run, sql_reads=0)
            assert bad_list not in bad_run.stdout + bad_run.stderr


def test_t15_rollout_refuses_unknown_mode_and_database_errors(
    rollout_harness: DeployScriptHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for omit_env in ((), _ROLLOUT_MUTEX_ENV):
        bad_mode_run = rollout_harness.run(
            ROLLOUT_SCRIPT,
            extra_env={"TR_POOL_DEPLOY": "true"},
            omit_env=omit_env,
        )
        assert bad_mode_run.returncode != 0
        assert not _gcloud_calls(bad_mode_run, "run", "deploy")
        _assert_only_reads_before_refusal(bad_mode_run, sql_reads=0)

    _with_rollout_sql_fixture(monkeypatch, sql_fail=True)
    for omit_env in ((), _ROLLOUT_MUTEX_ENV):
        sql_fail_run = rollout_harness.run(
            ROLLOUT_SCRIPT,
            extra_env={"TR_POOL_DEPLOY": "dark"},
            omit_env=omit_env,
        )
        assert sql_fail_run.returncode != 0
        assert not _gcloud_calls(sql_fail_run, "run", "deploy")
        assert len(_gcloud_calls(sql_fail_run, "sql", "instances", "describe")) == 3
        _assert_only_reads_before_refusal(sql_fail_run, sql_reads=3)
        assert "cannot read the Cloud SQL instance" in sql_fail_run.stderr

    _with_rollout_sql_fixture(
        monkeypatch,
        instance_doc=_make_instance_doc(
            ip_addresses=[{"type": "PRIMARY", "ipAddress": "34.120.0.1"}]
        ),
    )
    for omit_env in ((), _ROLLOUT_MUTEX_ENV):
        no_private_run = rollout_harness.run(
            ROLLOUT_SCRIPT,
            extra_env={"TR_POOL_DEPLOY": "dark"},
            omit_env=omit_env,
        )
        assert no_private_run.returncode != 0
        assert not _gcloud_calls(no_private_run, "run", "deploy")
        _assert_only_reads_before_refusal(no_private_run, sql_reads=1)
        assert "private address cannot be used" in no_private_run.stderr
        assert "34.120.0.1" not in no_private_run.stdout + no_private_run.stderr


# -- T16: pool_database.py direct subprocess and function tests --------------------


def _run_parser(args: list[str], stdin_text: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - repository parser under current Python interpreter
        [sys.executable, str(POOL_DATABASE_SCRIPT), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "address",
    ["10.200.0.7", "172.16.4.9", "192.168.10.20", "100.64.5.6"],
)
def test_t16_parser_accepts_each_private_network_and_ignores_primary(address: str) -> None:
    doc = _make_instance_doc(
        ip_addresses=[
            {"type": "PRIMARY", "ipAddress": "34.120.0.1"},
            {"type": "PRIVATE", "ipAddress": address},
        ]
    )
    expected = (
        f"host={address} port=5432 dbname=exchange "
        f"user={SYNTHETIC_CONTROL_LOGIN} sslmode=verify-ca connect_timeout=10"
    )
    assert pool_database.resolve_private_address(doc) == address
    assert (
        pool_database.build_dsn(doc, login=SYNTHETIC_CONTROL_LOGIN, database="exchange")
        == expected
    )
    proc = _run_parser(
        ["dsn", "--login", SYNTHETIC_CONTROL_LOGIN, "--database", "exchange"],
        json.dumps(doc),
    )
    assert proc.returncode == 0
    assert proc.stdout == expected + "\n"
    assert proc.stderr == ""


@pytest.mark.parametrize(
    ("ip_addresses", "leaked"),
    [
        ([{"type": "PRIVATE", "ipAddress": "8.8.8.8"}], "8.8.8.8"),
        ([{"type": "PRIVATE", "ipAddress": "172.32.0.1"}], "172.32.0.1"),
        ([{"type": "PRIVATE", "ipAddress": "100.128.0.1"}], "100.128.0.1"),
        ([{"type": "PRIVATE", "ipAddress": "fd00::1"}], "fd00::1"),
        ([{"type": "PRIVATE", "ipAddress": "exchange.internal"}], "exchange.internal"),
        ([{"type": "PRIVATE", "ipAddress": 167772161}], "167772161"),
        ([{"type": "PRIMARY", "ipAddress": "34.120.0.1"}], "34.120.0.1"),
        (
            [
                {"type": "PRIVATE", "ipAddress": "10.0.0.1"},
                {"type": "PRIVATE", "ipAddress": "10.0.0.2"},
            ],
            "10.0.0.1",
        ),
    ],
)
def test_t16_parser_refuses_bad_addresses_without_echoing(
    ip_addresses: list[dict[str, Any]],
    leaked: str,
) -> None:
    doc = _make_instance_doc(ip_addresses=ip_addresses)
    with pytest.raises(ValueError):
        pool_database.resolve_private_address(doc)

    proc = _run_parser(
        ["dsn", "--login", SYNTHETIC_CONTROL_LOGIN, "--database", "exchange"],
        json.dumps(doc),
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr.startswith("pool_database: ")
    assert len(proc.stderr.splitlines()) == 1
    assert leaked not in proc.stderr


def test_t16_parser_accepts_valid_certificates_and_matches_app_validator() -> None:
    cert_one = TEST_CA_PEM_1
    cert_two = TEST_CA_PEM_2
    cert_crlf = cert_one.replace("\n", "\r\n")
    two_blocks_spaced = f"  \r\n{cert_one}\r\n\r\n  {cert_two}\n  "

    for raw, expected in (
        (cert_one, cert_one),
        (cert_two, cert_two),
        (cert_crlf, cert_one),
        (two_blocks_spaced, f"{cert_one}\n{cert_two}"),
    ):
        doc = _make_instance_doc(ca_pem=raw)
        parsed = pool_database.resolve_ca_pem(doc)
        assert parsed == expected
        # Every accepted certificate must also pass the application's validator.
        assert validate_auction_ca_pem(parsed) == expected + "\n"

        proc = _run_parser(["ca"], json.dumps(doc))
        assert proc.returncode == 0
        assert proc.stdout == expected + "\n"
        assert proc.stderr == ""


@pytest.mark.parametrize(
    "bad_cert",
    [
        "",
        "   \n  ",
        "-----BEGIN CERTIFICATE-----\nAAA\n-----END CERTIFICATE-----",
        "-----BEGIN CERTIFICATE-----\nAA=A\n-----END CERTIFICATE-----",
        "-----BEGIN CERTIFICATE-----\n====\n-----END CERTIFICATE-----",
        "SENTINEL_PREFIX\n" + SYNTHETIC_CA_PEM,
        SYNTHETIC_CA_PEM + "\nSENTINEL_BETWEEN\n" + SYNTHETIC_CA_PEM,
        SYNTHETIC_CA_PEM + "\nSENTINEL_TRAILING",
        "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----",
        "-----BEGIN CERTIFICATE-----\nAAAA",
        "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----",
        _make_synthetic_cert(),
        f"{TEST_CA_PEM_1}\n-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----",
        f"{TEST_CA_PEM_1}\n{_make_synthetic_cert()}",
    ],
)
def test_t16_parser_refuses_bad_certificates_without_echoing(bad_cert: str) -> None:
    doc = _make_instance_doc(ca_pem=bad_cert)
    with pytest.raises(ValueError):
        pool_database.resolve_ca_pem(doc)

    proc = _run_parser(["ca"], json.dumps(doc))
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr.startswith("pool_database: ")
    assert len(proc.stderr.splitlines()) == 1
    for secret in (
        "BEGIN PRIVATE KEY",
        "SENTINEL_PREFIX",
        "SENTINEL_BETWEEN",
        "SENTINEL_TRAILING",
        "AAECAwQFBgc",
        "MIIBVjCB",
        "AAAA",
    ):
        assert secret not in proc.stderr


@pytest.mark.parametrize(
    "bad_login",
    [
        "",
        "user@project.gserviceaccount.com",
        "user@project.iam ",
        "user with space@project.iam",
        "user|pipe@project.iam",
        "user'quote@project.iam",
        "user\\slash@project.iam",
    ],
)
def test_t16_parser_refuses_bad_login(bad_login: str) -> None:
    doc = _make_instance_doc()
    with pytest.raises(ValueError):
        pool_database.build_dsn(doc, login=bad_login, database="exchange")

    proc = _run_parser(
        ["dsn", "--login", bad_login, "--database", "exchange"],
        json.dumps(doc),
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr.startswith("pool_database: ")


@pytest.mark.parametrize(
    "bad_database",
    ["", "ex change", "ex|change", "ex'change", "ex\\change", "ex.change"],
)
def test_t16_parser_refuses_bad_database(bad_database: str) -> None:
    doc = _make_instance_doc()
    with pytest.raises(ValueError):
        pool_database.build_dsn(doc, login=SYNTHETIC_CONTROL_LOGIN, database=bad_database)

    proc = _run_parser(
        ["dsn", "--login", SYNTHETIC_CONTROL_LOGIN, "--database", bad_database],
        json.dumps(doc),
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr.startswith("pool_database: ")


@pytest.mark.parametrize("raw_stdin", ["", "not json", "[]", '"just-a-string"', "42"])
def test_t16_parser_refuses_non_object_json_without_traceback(raw_stdin: str) -> None:
    proc = _run_parser(["ca"], raw_stdin)
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr.startswith("pool_database: ")
    assert "Traceback" not in proc.stderr


# -- T17: workflow and orchestrator wiring -----------------------------------------


def test_t17_workflow_and_orchestrator_wire_pool_opt_in_and_jobs() -> None:
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    invocations: list[str] = []
    for step in workflow.split("\n      - ")[1:]:
        metadata, separator, run = step.partition("\n        run:")
        if not separator:
            continue
        commands = "\n".join(
            line for line in run.splitlines() if not line.lstrip().startswith("#")
        )
        if not re.search(r"scripts/(?:deploy/rollout|deploy-gcp)\.sh", commands):
            continue
        invocations.append(metadata.splitlines()[0])
        assert "\n        env:\n" in metadata
        assert "\n          TR_POOL_DEPLOY: ${{ vars.TR_POOL_DEPLOY || '0' }}" in metadata
        assert (
            "\n          TR_AUCTION_ALLOWED_WORKSPACES: "
            "${{ secrets.TR_AUCTION_ALLOWED_WORKSPACES || '' }}"
        ) in metadata
    assert invocations == ["name: Warm all four regions in parallel (no traffic)"]

    pool_step_header = "- name: Deploy the Pool jobs (opt-in)"
    assert workflow.count(pool_step_header) == 1
    data_manager_pos = workflow.index("run: bash scripts/deploy/google_data_manager.sh")
    pool_step_pos = workflow.index(pool_step_header)
    smoke_pos = workflow.index("- name: Smoke test prod")
    assert data_manager_pos < pool_step_pos < smoke_pos

    pool_step_block = workflow[pool_step_pos:smoke_pos]
    assert "TR_POOL_DEPLOY: ${{ vars.TR_POOL_DEPLOY || '0' }}" in pool_step_block
    assert "TR_AUCTION_ALLOWED_WORKSPACES" not in pool_step_block
    assert "run: bash scripts/deploy/pool_jobs.sh" in pool_step_block

    orchestrator = ORCHESTRATOR_SCRIPT.read_text(encoding="utf-8")
    rollout_pos = orchestrator.index('bash "${SCRIPT_DIR}/deploy/rollout.sh"')
    trust_pos = orchestrator.index('bash "${SCRIPT_DIR}/deploy/trust_jobs.sh"')
    pool_pos = orchestrator.index('bash "${SCRIPT_DIR}/deploy/pool_jobs.sh"')
    assert rollout_pos < trust_pos < pool_pos


def test_t17_pool_jobs_step_sits_after_the_unconditional_enforcement() -> None:
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    pool = "Deploy the Pool jobs (opt-in)"
    names = re.findall(r"^      - name: (.+)$", workflow, flags=re.MULTILINE)
    assert names.count(pool) == 1
    at = names.index(pool)
    # A failing opt-in step skips every later step of its job, so it must not
    # sit before the enforcement that runs on every release.
    assert names[at - 1] == "Enforce Google Data Manager sharing disabled"
    assert names[at + 1] == "Smoke test prod"
    step = workflow.split(f"\n      - name: {pool}\n", 1)[1].split("\n      - ", 1)[0]
    lines = [line.strip() for line in step.splitlines()]
    assert [line for line in lines if line and not line.startswith("#")] == [
        "env:",
        "TR_POOL_DEPLOY: ${{ vars.TR_POOL_DEPLOY || '0' }}",
        "run: bash scripts/deploy/pool_jobs.sh",
    ]
    assert workflow.count("scripts/deploy/pool_jobs.sh") == 1

    orchestrator = ORCHESTRATOR_SCRIPT.read_text(encoding="utf-8")
    commands = [line.strip() for line in orchestrator.splitlines() if line.startswith("bash ")]
    at = commands.index('bash "${SCRIPT_DIR}/deploy/pool_jobs.sh"')
    assert commands[at - 1] == 'bash "${SCRIPT_DIR}/deploy/trust_jobs.sh"'
    assert commands[at + 1] == 'bash "${SCRIPT_DIR}/deploy/synthetic.sh"'


def test_t17_orchestrator_executes_pool_preflight_and_jobs_in_order(
    tmp_path: Path,
) -> None:
    """Execute scripts/deploy-gcp.sh with stubbed phase scripts to verify order and failure propagation."""
    harness = DeployScriptHarness(tmp_path / "orchestrator-harness")
    orchestrator_text = ORCHESTRATOR_SCRIPT.read_text(encoding="utf-8")
    non_comment = "\n".join(
        line for line in orchestrator_text.splitlines() if not line.lstrip().startswith("#")
    )
    phase_scripts = sorted(
        {
            name
            for name in re.findall(r"deploy/([A-Za-z0-9_.-]+\.sh)", non_comment)
            if name != "_lib.sh"
        }
    )
    assert {"pool_preflight.sh", "infra.sh", "trust_jobs.sh", "pool_jobs.sh", "synthetic.sh"} <= set(
        phase_scripts
    )

    for phase in phase_scripts:
        harness.write_script(
            f"scripts/deploy/{phase}",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"printf '%s\\n' '{phase}' >> \"$ORCHESTRATOR_PHASE_LOG\"\n"
            f"if [ \"${{ORCHESTRATOR_FAIL_PHASE:-}}\" = '{phase}' ]; then\n"
            "  exit 1\n"
            "fi\n",
        )

    happy_log = tmp_path / "happy.log"
    happy_run = harness.run(
        ORCHESTRATOR_SCRIPT_REL,
        extra_env={"ORCHESTRATOR_PHASE_LOG": str(happy_log)},
    )
    assert happy_run.returncode == 0, summarise(happy_run)
    happy_phases = happy_log.read_text(encoding="utf-8").splitlines()
    assert happy_phases.index("pool_preflight.sh") < happy_phases.index("infra.sh"), happy_phases
    assert (
        happy_phases.index("trust_jobs.sh")
        < happy_phases.index("pool_jobs.sh")
        < happy_phases.index("synthetic.sh")
    ), happy_phases

    preflight_fail_log = tmp_path / "preflight-fail.log"
    preflight_fail_run = harness.run(
        ORCHESTRATOR_SCRIPT_REL,
        extra_env={
            "ORCHESTRATOR_PHASE_LOG": str(preflight_fail_log),
            "ORCHESTRATOR_FAIL_PHASE": "pool_preflight.sh",
        },
    )
    assert preflight_fail_run.returncode != 0
    assert preflight_fail_log.read_text(encoding="utf-8").splitlines() == ["pool_preflight.sh"]

    jobs_fail_log = tmp_path / "jobs-fail.log"
    jobs_fail_run = harness.run(
        ORCHESTRATOR_SCRIPT_REL,
        extra_env={
            "ORCHESTRATOR_PHASE_LOG": str(jobs_fail_log),
            "ORCHESTRATOR_FAIL_PHASE": "pool_jobs.sh",
        },
    )
    assert jobs_fail_run.returncode != 0
    jobs_fail_phases = jobs_fail_log.read_text(encoding="utf-8").splitlines()
    assert jobs_fail_phases[-1] == "pool_jobs.sh", jobs_fail_phases
    assert "synthetic.sh" not in jobs_fail_phases


def test_t9_parser_reason_repeats_only_the_single_refusal_line(
    rollout_harness: DeployScriptHarness,
) -> None:
    script = rollout_harness.write_script(
        "scripts/deploy/_test_pool_parser_reason.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pool_settings.sh"\n'
        "printf '[%s]\\n' \"$(pool_parser_reason 'pool_database: the instance lists 2 PRIVATE addresses')\"\n"
        "printf '[%s]\\n' \"$(pool_parser_reason $'Traceback (most recent call last):\\n  host 10.200.0.7')\"\n"
        "printf '[%s]\\n' \"$(pool_parser_reason $'pool_database: first line\\nhost 10.200.0.7')\"\n"
        "printf '[%s]\\n' \"$(pool_parser_reason '')\"\n",
    )
    run = rollout_harness.run(script)
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    assert run.stdout.splitlines() == [
        "[the instance lists 2 PRIVATE addresses]",
        "[the instance document could not be read]",
        "[the instance document could not be read]",
        "[the instance document could not be read]",
    ]


def test_t4_redaction_replaces_every_pool_value(rollout_harness: DeployScriptHarness) -> None:
    script = rollout_harness.write_script(
        "scripts/deploy/_test_pool_redact.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pool_settings.sh"\n'
        'POOL_DATABASE_URL="host=10.200.0.7 port=5432 dbname=exchange"\n'
        "POOL_DATABASE_CA_PEM=$'-----BEGIN CERTIFICATE-----\\nAAAA+/==\\n-----END CERTIFICATE-----'\n"
        'POOL_DATABASE_HOST="10.200.0.7"\n'
        'POOL_ALLOWED_WORKSPACES="ws-one,ws-two"\n'
        'whole="^|^A=1|TR_AUCTION_DATABASE_URL=${POOL_DATABASE_URL}'
        '|TR_AUCTION_DATABASE_CA_PEM=${POOL_DATABASE_CA_PEM}"\n'
        'pool_redact_text "x ${whole}|R=us y ${POOL_DATABASE_URL} z ${POOL_DATABASE_CA_PEM}'
        ' w 10.200.0.7:5432 v ${POOL_ALLOWED_WORKSPACES} *?[a]" "$whole"\n',
    )
    run = rollout_harness.run(script)
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    assert run.stdout == (
        "x [redacted]|R=us y [redacted] z [redacted] w [redacted]:5432 v [redacted] *?[a]"
    )


def test_t4_redaction_replaces_escaped_newlines_cert_lines_and_single_ids(
    rollout_harness: DeployScriptHarness,
) -> None:
    cert_body_line = _cert_lines(TEST_CA_PEM_1)[2]
    script = rollout_harness.write_script(
        "scripts/deploy/_test_pool_redact_escaped.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pool_settings.sh"\n'
        f'POOL_DATABASE_URL="{SYNTHETIC_DSN}"\n'
        f"POOL_DATABASE_CA_PEM='{TEST_CA_PEM_1}'\n"
        f'POOL_DATABASE_HOST="{SYNTHETIC_HOST}"\n'
        'POOL_ALLOWED_WORKSPACES="ws-one,ws-two"\n'
        'whole="^|^TR_AUCTION_DATABASE_URL=${POOL_DATABASE_URL}'
        '|TR_AUCTION_DATABASE_CA_PEM=${POOL_DATABASE_CA_PEM}'
        '|TR_AUCTION_ALLOWED_WORKSPACES=${POOL_ALLOWED_WORKSPACES}"\n'
        "nl=$'\\n'\n"
        'whole_escaped="${whole//"$nl"/\\\\n}"\n'
        f'mixed="arg=${{whole_escaped}} line={cert_body_line} id=ws-two ip={SYNTHETIC_HOST}"\n'
        'printf "MIXED=%s\\n" "$(pool_redact_text "$mixed" "$whole")"\n'
        'printf "PLAIN=%s\\n" "$(pool_redact_text "unchanged text *?[a] \\\\n" "$whole")"\n'
        'POOL_ALLOWED_WORKSPACES="*"\n'
        'printf "STAR=%s\\n" "$(pool_redact_text "keep * star" "$whole")"\n'
        'POOL_ALLOWED_WORKSPACES=""\n'
        'printf "EMPTY=%s\\n" "$(pool_redact_text "keep plain text" "$whole")"\n',
    )
    run = rollout_harness.run(script)
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    lines = dict(line.split("=", 1) for line in run.stdout.splitlines())
    mixed = lines["MIXED"]
    assert "[redacted]" in mixed
    assert SYNTHETIC_DSN not in mixed
    assert SYNTHETIC_HOST not in mixed
    assert TEST_CA_PEM_1 not in mixed
    for cert_line in _cert_lines(TEST_CA_PEM_1):
        assert cert_line not in mixed
    assert "ws-one" not in mixed
    assert "ws-two" not in mixed
    assert lines["PLAIN"] == "unchanged text *?[a] \\n"
    assert lines["STAR"] == "keep * star"
    assert lines["EMPTY"] == "keep plain text"


_ECHOING_GCLOUD = r"""#!/usr/bin/env bash
# Fails `run deploy` across a log longer than rollout.sh's 20-line tail, with
# the raw echoed certificate straddling the last-20-lines cut, plus an
# escaped-newline echo and one workspace id on its own inside the tail.
generic="$(dirname "$0")/generic/gcloud"
if [[ " $* " == *" run deploy "* ]]; then
  "$generic" "$@" >/dev/null 2>&1 || true
  previous=""
  env_arg=""
  for argument in "$@"; do
    if [ "$previous" = "--set-env-vars" ]; then
      env_arg="$argument"
    fi
    previous="$argument"
  done
  for i in 1 2 3 4 5; do
    echo "deploy preamble line ${i}" >&2
  done
  echo "ERROR: (gcloud.run.deploy) argument --set-env-vars: refused: ${env_arg}" >&2
  nl=$'\n'
  escaped="${env_arg//"$nl"/\\n}"
  echo "ERROR: (gcloud.run.deploy) escaped --set-env-vars: ${escaped}" >&2
  echo "ERROR: workspace ws-beta rejected during deploy" >&2
  for i in 1 2 3 4 5 6 7 8 9 10 11 12 13; do
    echo "deploy trailing line ${i}" >&2
  done
  exit 1
fi
exec "$generic" "$@"
"""


def test_t13_rollout_failed_deploy_log_is_redacted(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = DeployScriptHarness(tmp_path_factory.mktemp("pool-rollout-redact"))
    generic_dir = harness.bin / "generic"
    generic_dir.mkdir()
    (harness.bin / "gcloud").rename(generic_dir / "gcloud")
    wrapper = harness.bin / "gcloud"
    wrapper.write_text(_ECHOING_GCLOUD, encoding="utf-8")
    wrapper.chmod(0o755)
    _with_rollout_sql_fixture(monkeypatch)

    live_run = harness.run(
        ROLLOUT_SCRIPT,
        extra_env={"TR_POOL_DEPLOY": "1", "TR_AUCTION_ALLOWED_WORKSPACES": "ws-alpha,ws-beta"},
    )
    assert live_run.returncode != 0
    assert _gcloud_calls(live_run, "run", "deploy"), summarise(live_run)
    combined = live_run.stdout + live_run.stderr
    assert "argument --set-env-vars: refused: [redacted]" in live_run.stderr, live_run.stderr
    assert "escaped --set-env-vars:" in live_run.stderr, live_run.stderr
    assert "workspace [redacted] rejected during deploy" in live_run.stderr, live_run.stderr
    assert SYNTHETIC_HOST not in combined
    assert SYNTHETIC_DSN not in combined
    assert SYNTHETIC_CA_PEM not in combined
    for cert_line in _cert_lines(SYNTHETIC_CA_PEM):
        assert cert_line not in combined
    assert "ws-alpha" not in combined and "ws-beta" not in combined

    # The same failure with Pool off prints the failed region's log as it
    # always has: the fake does repeat the argument, and nothing is replaced.
    off_run = harness.run(ROLLOUT_SCRIPT)
    assert off_run.returncode != 0
    assert "argument --set-env-vars: refused: ^|^" in off_run.stderr, off_run.stderr
    assert "[redacted]" not in off_run.stderr


# -- T18: pool_preflight.sh and admit-cloud wiring ---------------------------------


@pytest.mark.parametrize("mode", [None, "", "0"], ids=["unset", "empty", "zero"])
def test_t18_pool_preflight_off_modes_issue_no_commands(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    mode: str | None,
) -> None:
    run = _run_pool_preflight(
        pool_jobs_harness,
        tmp_path,
        mode=mode,
        allow_list="bad list|ignored when off",
    )
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    assert run.stdout == ""
    assert run.stderr.strip() == "Pool preflight: TR_POOL_DEPLOY is unset or 0; nothing to check."


@pytest.mark.parametrize(
    "bad_mode",
    ["true", "DARK", "2", " 1", "dark "],
    ids=["true", "DARK", "two", "leading-space", "trailing-space"],
)
def test_t18_pool_preflight_unknown_modes_fail_without_commands(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    bad_mode: str,
) -> None:
    run = _run_pool_preflight(pool_jobs_harness, tmp_path, mode=bad_mode)
    assert run.returncode == 1
    assert run.calls == [], run.calls
    assert run.stdout == ""
    assert "TR_POOL_DEPLOY" in run.stderr
    for accepted in ("0", "dark", "1"):
        assert accepted in run.stderr


@pytest.mark.parametrize(
    ("allow_list", "forbidden_tokens"),
    [
        (None, ()),
        ("", ()),
        ("ws-1 ws-2", ("ws-1", "ws-2")),
        ("ws-1|ws-2", ("ws-1", "ws-2")),
        ("ws-1,", ("ws-1",)),
        (",ws-1", ("ws-1",)),
        ("ws-1,,ws-2", ("ws-1", "ws-2")),
    ],
    ids=["unset", "empty", "space", "pipe", "trailing-comma", "leading-comma", "double-comma"],
)
def test_t18_pool_preflight_live_refuses_missing_or_malformed_allow_list_without_commands(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    allow_list: str | None,
    forbidden_tokens: tuple[str, ...],
) -> None:
    run = _run_pool_preflight(pool_jobs_harness, tmp_path, mode="1", allow_list=allow_list)
    assert run.returncode == 1
    assert run.calls == [], run.calls
    assert run.stdout == ""
    assert "TR_AUCTION_ALLOWED_WORKSPACES" in run.stderr
    combined = run.stdout + run.stderr
    for token in forbidden_tokens:
        assert token not in combined


@pytest.mark.parametrize(
    ("mode", "allow_list", "expected_phrases", "forbidden_ids"),
    [
        ("dark", None, ("dark",), ()),
        ("dark", "ws-alpha,ws-beta", ("dark",), ("ws-alpha", "ws-beta")),
        ("1", "ws-alpha", ("live", "1 listed workspace"), ("ws-alpha",)),
        ("1", "ws-alpha,ws-beta", ("live", "2 listed workspaces"), ("ws-alpha", "ws-beta")),
        ("1", "*", ("live", "EVERY workspace"), ()),
    ],
    ids=["dark", "dark-with-list", "live-one", "live-two", "live-star"],
)
def test_t18_pool_preflight_armed_succeeds_with_only_reads_and_no_leaked_values(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    mode: str,
    allow_list: str | None,
    expected_phrases: tuple[str, ...],
    forbidden_ids: tuple[str, ...],
) -> None:
    run = _run_pool_preflight(pool_jobs_harness, tmp_path, mode=mode, allow_list=allow_list)
    assert run.returncode == 0, summarise(run)
    _assert_only_reads_before_refusal(run, sql_reads=1)
    assert run.stdout == ""
    combined = run.stdout + run.stderr
    assert SYNTHETIC_HOST not in combined
    assert SYNTHETIC_DSN not in combined
    assert SYNTHETIC_CA_PEM not in combined
    for cert_line in _cert_lines(SYNTHETIC_CA_PEM):
        assert cert_line not in combined
    for workspace_id in forbidden_ids:
        assert workspace_id not in combined
    for phrase in expected_phrases:
        assert phrase in run.stderr, run.stderr


@pytest.mark.parametrize(
    ("case_id", "kwargs", "leaked_host", "expected_reason"),
    _POOL_DB_FAILURE_CASES,
    ids=[case[0] for case in _POOL_DB_FAILURE_CASES],
)
def test_t18_pool_preflight_refuses_database_failures_with_only_reads(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    case_id: str,
    kwargs: dict[str, Any],
    leaked_host: str,
    expected_reason: str,
) -> None:
    run = _run_pool_preflight(pool_jobs_harness, tmp_path, mode="dark", **kwargs)
    assert run.returncode == 1
    _assert_only_reads_before_refusal(
        run,
        sql_reads=3 if case_id == "sql-read-fails" else 1,
    )
    assert expected_reason in run.stderr, run.stderr
    combined = run.stdout + run.stderr
    assert leaked_host not in combined
    assert SYNTHETIC_HOST not in combined
    for cert_line in _cert_lines(TEST_CA_PEM_1):
        assert cert_line not in combined
    assert "AAECAwQFBgc" not in combined


def test_t18_workflow_wires_pool_preflight_in_admit_cloud_before_mutex() -> None:
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    step_header = "- name: Pool preflight (opt-in)"
    assert workflow.count(step_header) == 1
    assert workflow.count("scripts/deploy/pool_preflight.sh") == 1

    admit_start = workflow.index("\n  admit-cloud:\n")
    next_job_match = re.search(r"\n  [a-z][a-z0-9_-]*:\n", workflow[admit_start + len("\n  admit-cloud:\n") :])
    assert next_job_match is not None
    admit_block = workflow[admit_start : admit_start + len("\n  admit-cloud:\n") + next_job_match.start()]

    setup_gcloud_pos = admit_block.index("/.github/actions/setup-gcloud@")
    preflight_pos = admit_block.index(step_header)
    mutex_pos = admit_block.index("- name: Acquire production deployment mutex")
    assert setup_gcloud_pos < preflight_pos < mutex_pos

    preflight_block = admit_block[preflight_pos + len(step_header) : mutex_pos]
    non_comment = [
        line.strip()
        for line in preflight_block.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert non_comment == [
        "env:",
        "TR_POOL_DEPLOY: ${{ vars.TR_POOL_DEPLOY || '0' }}",
        "TR_AUCTION_ALLOWED_WORKSPACES: ${{ secrets.TR_AUCTION_ALLOWED_WORKSPACES || '' }}",
        "run: bash scripts/deploy/pool_preflight.sh",
    ]


# -- T19: runbook Pool section stays aligned with code and deploy scripts ----------


def _string_keys(node: ast.Dict) -> dict[str, ast.expr]:
    return {
        key.value: value
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def _minute_report_keys() -> tuple[set[str], set[str]]:
    """Every key of the minute's report, and the keys of its `ledger` part, from the serializer."""
    tree = ast.parse((TOKEN_AUCTION_DIR / "service.py").read_text(encoding="utf-8"))
    found = [
        keys
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        and "error_count" in (keys := _string_keys(node))
        and isinstance(keys.get("ledger"), ast.Dict)
    ]
    assert len(found) == 1, "the minute report's serializer was not found in service.py"
    top = found[0]
    every = set(top)
    for value in top.values():
        for inner in ast.walk(value):
            if isinstance(inner, ast.Dict):
                every |= set(_string_keys(inner))
    ledger = top["ledger"]
    assert isinstance(ledger, ast.Dict)
    return every, set(_string_keys(ledger))


def _schema_line_keys() -> set[str]:
    """The keys of the JSON the schema job logs, from schema_cli.py."""
    tree = ast.parse((TOKEN_AUCTION_DIR / "schema_cli.py").read_text(encoding="utf-8"))
    found = [
        keys
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict) and "schema_created" in (keys := _string_keys(node))
    ]
    assert len(found) == 1, "the schema job's JSON line was not found in schema_cli.py"
    return set(found[0])


def test_t19_runbook_pool_section_matches_code_and_deploy_scripts() -> None:
    """Keep the runbook's Pool section honest as the token-auction branch moves.

    Because the exchange's log names, JSON report fields, job/schedule names,
    and deploy script paths can change while this branch is still moving, this
    test checks that every one cited in the Pool section still matches the
    source tree and scripts/deploy/pool_settings.sh.
    """
    runbook_lines = RUNBOOK_PATH.read_text(encoding="utf-8").splitlines()
    start_idx = next(i for i, line in enumerate(runbook_lines) if '<a id="pool"></a>' in line)
    end_idx = next(
        (
            i
            for i, line in enumerate(runbook_lines)
            if i > start_idx and line.startswith("## ")
        ),
        len(runbook_lines),
    )
    section = "\n".join(runbook_lines[start_idx:end_idx])

    auction_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(TOKEN_AUCTION_DIR.iterdir())
        if path.is_file()
    )
    inline_tokens = re.findall(r"(?<!`)`([^`\n]+)`(?!`)", section)

    log_tokens = sorted(
        {
            token
            for token in inline_tokens
            if re.fullmatch(r"auction_[a-z]+\.[a-z]+(?:_[a-z]+)*", token)
        }
    )
    assert log_tokens
    missing_log_tokens = [token for token in log_tokens if token not in auction_text]
    assert missing_log_tokens == [], f"runbook log tokens absent from token_auction/: {missing_log_tokens}"

    quoted_names = sorted(
        {
            match.group(1)
            for token in inline_tokens
            if (match := re.match(r'^"([A-Za-z_][A-Za-z0-9_]*)"', token)) is not None
        }
    )
    assert quoted_names
    # A quoted name is a field of a JSON line a job logs, so it is held to
    # the serializers themselves: a word that merely occurs somewhere in the
    # source (an enum value, a column) does not make it a field.
    report_keys, ledger_keys = _minute_report_keys()
    schema_keys = _schema_line_keys()
    unknown_quoted_names = [
        name for name in quoted_names if name not in report_keys | schema_keys
    ]
    assert unknown_quoted_names == [], (
        f"runbook quoted names that no job's JSON line carries: {unknown_quoted_names}"
    )
    # The section says these are in the report's `ledger` part.
    said_to_be_ledger_fields = {"applied", "refused", "failed", "reached_end"}
    assert said_to_be_ledger_fields <= set(quoted_names), sorted(said_to_be_ledger_fields - set(quoted_names))
    assert said_to_be_ledger_fields <= ledger_keys, sorted(said_to_be_ledger_fields - ledger_keys)

    settings_text = (ROOT / POOL_SETTINGS_SCRIPT).read_text(encoding="utf-8")
    defined_pool_names = set(
        re.findall(r'^POOL_[A-Z_]+="(trusted-router-pool-[a-z0-9-]+)"', settings_text, flags=re.M)
    )
    assert len(defined_pool_names) == 3, defined_pool_names
    runbook_pool_names = set(re.findall(r"trusted-router-pool-[a-z0-9-]+", section))
    assert runbook_pool_names
    assert runbook_pool_names <= defined_pool_names, (
        f"unknown trusted-router-pool-* names in runbook: {sorted(runbook_pool_names - defined_pool_names)}"
    )

    script_paths = sorted(
        set(re.findall(r"scripts/deploy(?:-gcp\.sh|/[A-Za-z0-9_./-]+)", section))
    )
    assert script_paths
    missing_paths = [rel for rel in script_paths if not (ROOT / rel).exists()]
    assert missing_paths == [], f"runbook deploy paths do not exist: {missing_paths}"


# -- T20: the alert on the ledger worker's unforeseen exceptions ---------------------


def test_t20_pool_ledger_order_error_alert_reads_the_round_job_and_the_line_the_worker_logs() -> None:
    """The one Pool alert reads the round job's log for the line that order_errors counts.

    The tick's report folds the drain's order_errors into "failed", so the log
    line is the only signal that names them. This holds the policy to the job
    name the release creates and to a line the worker really logs, in both
    forms: with an instruction in hand and without one.
    """
    policy_path = ROOT / "scripts" / "deploy" / "gateway-alerts" / "pool-ledger-order-error.yaml"
    policy_text = policy_path.read_text(encoding="utf-8")
    assert re.search(r'^displayName: "TR Pool: ledger order error"$', policy_text, flags=re.M)
    filters = re.findall(r"^\s*filter: '([^']+)'$", policy_text, flags=re.M)
    assert len(filters) == 1, filters
    settings_text = (ROOT / POOL_SETTINGS_SCRIPT).read_text(encoding="utf-8")
    round_job = re.search(r'^POOL_ROUND_JOB_NAME="([a-z0-9-]+)"$', settings_text, flags=re.M)
    assert round_job is not None
    assert round_job.group(1) == ROUND_JOB
    assert filters[0] == (
        'resource.type = "cloud_run_job" AND '
        f'resource.labels.job_name = "{round_job.group(1)}" AND '
        'textPayload =~ "^ERROR[: ]trusted_router\\.token_auction\\.ledger[: ]auction_ledger\\.order_error "'
    )
    # The pattern names the module that logs the line.
    assert (TOKEN_AUCTION_DIR / "ledger.py").is_file()
    assert 'logger = logging.getLogger(__name__)' in (TOKEN_AUCTION_DIR / "ledger.py").read_text(encoding="utf-8")
    assert re.search(
        r"^alertStrategy:\n  notificationRateLimit:\n    period: 1800s\n  autoClose: 1800s$",
        policy_text,
        flags=re.M,
    )

    ledger_text = (TOKEN_AUCTION_DIR / "ledger.py").read_text(encoding="utf-8")
    logged = re.findall(r'"(auction_ledger\.order_error [^"]*)"', ledger_text)
    assert len(logged) == 2, logged
    assert sum("kind=%s" in line for line in logged) == 1, logged
    assert "counts.add_order_error()" in ledger_text
    assert "order_errors" in ledger_text
