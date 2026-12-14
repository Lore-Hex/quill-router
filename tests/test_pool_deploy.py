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
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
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
AUCTION_ROUTES = ROOT / "src" / "trusted_router" / "routes" / "internal" / "auction.py"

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

SCHEMA_SECRETS = "TR_SENTRY_DSN=trustedrouter-sentry-dsn:latest"
AWS_ACCESS_KEY_SECRET = "trustedrouter-aws-access-key-id"  # noqa: S105 - Secret Manager resource name
AWS_SECRET_KEY_SECRET = "trustedrouter-aws-secret-access-key"  # noqa: S105 - Secret Manager resource name
ROUND_ALL_SECRETS = (
    f"{SCHEMA_SECRETS},"
    f"TR_AWS_ACCESS_KEY_ID={AWS_ACCESS_KEY_SECRET}:latest,"
    f"TR_AWS_SECRET_ACCESS_KEY={AWS_SECRET_KEY_SECRET}:latest"
)
EXPECTED_ROUND_EMAIL_ENV: dict[str, str] = {
    "TR_AWS_REGION": "us-east-1",
    "TR_SES_FROM_EMAIL": "hello@account.trustedrouter.com",
    "TR_SES_FROM_NAME": "TrustedRouter",
    "TR_SES_CONFIGURATION_SET": "trustedrouter-account",
    "TR_SES_AUTH_FROM_EMAIL": "verify@auth.trustedrouter.com",
    "TR_SES_AUTH_FROM_NAME": "TrustedRouter",
    "TR_SES_AUTH_CONFIGURATION_SET": "trustedrouter-auth",
    "TR_SES_ALERT_FROM_EMAIL": "alerts@alerts.trustedrouter.com",
    "TR_SES_ALERT_FROM_NAME": "TrustedRouter Alerts",
    "TR_SES_ALERT_CONFIGURATION_SET": "trustedrouter-alerts",
    "TR_SES_NOTICES_FROM_EMAIL": "notices@notices.trustedrouter.com",
    "TR_SES_NOTICES_FROM_NAME": "TrustedRouter",
    "TR_SES_NOTICES_CONFIGURATION_SET": "trustedrouter-notices",
}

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


def http_logging_enabled() -> bool:
    return os.environ.get("CLOUDSDK_CORE_LOG_HTTP", "").lower() in {"true", "1"}


def record_env_log(args: list[str]) -> None:
    env_log = os.environ.get("POOL_FAKE_ENV_LOG")
    if not env_log:
        return
    raw_http = os.environ.get("CLOUDSDK_CORE_LOG_HTTP")
    parts = [
        "UNSET" if raw_http is None else raw_http,
        "gcloud",
        *[arg.replace("\n", "\\n").replace("\t", "\\t") for arg in args],
    ]
    with open(env_log, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write("\t".join(parts) + "\n")
        handle.flush()


def main() -> int:
    raw_argv = sys.argv[1:]
    record_argv(raw_argv)
    args = strip_global_project(raw_argv)
    record_env_log(args)
    http_log = http_logging_enabled()
    if http_log:
        print(f"HTTP-LOGGING-ON: gcloud {' '.join(args[:4])}", file=sys.stderr)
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
        if (http_log or os.environ.get("POOL_FAKE_SQL_STDERR_DOC") == "1") and doc_text:
            print(f"DEBUG: HTTP response body: {doc_text}", file=sys.stderr)
        if os.environ.get("POOL_FAKE_SQL_FAIL") == "1":
            print("ERROR: PERMISSION_DENIED: cloudsql.instances.get", file=sys.stderr)
            return 1
        if not doc_text:
            print("ERROR: fake SQL document missing", file=sys.stderr)
            return 1
        sys.stdout.write(doc_text)
        return 0

    if len(args) >= 2 and args[:2] == ["secrets", "list"]:
        if os.environ.get("POOL_FAKE_SECRETS_LIST_FAIL") == "1":
            print("FAKE-SECRETS-LIST-STDOUT-SENTINEL")
            print(
                "ERROR: PERMISSION_DENIED: secretmanager.secrets.list FAKE-SECRETS-LIST-STDERR-SENTINEL",
                file=sys.stderr,
            )
            return 1
        raw_secrets = os.environ.get("POOL_FAKE_SECRETS_LIST")
        if raw_secrets is None:
            names = [
                "trustedrouter-sentry-dsn",
                "trustedrouter-aws-access-key-id",
                "trustedrouter-aws-secret-access-key",
            ]
        else:
            names = [line for line in raw_secrets.splitlines() if line]
        for secret_name in names:
            print(secret_name)
        return 0

    if len(args) >= 4 and args[:3] == ["run", "services", "describe"]:
        if http_log and os.environ.get("POOL_FAKE_SERVICE_POOL_ENV"):
            print(f"HTTP-LOGGING-ON body: {os.environ['POOL_FAKE_SERVICE_POOL_ENV']}", file=sys.stderr)
        print("{}")
        return 0

    if len(args) >= 3 and args[:2] == ["run", "deploy"]:
        env_val = option_value(args, "--set-env-vars") or ""
        if http_log and env_val:
            print(f"HTTP-LOGGING-ON body: {env_val}", file=sys.stderr)
        return 0

    if len(args) >= 4 and args[:2] == ["run", "jobs"]:
        action = args[2]
        name = args[3]
        job_marker = state_dir / f"job.{name}"
        job_env_file = state_dir / f"job.{name}.env"
        if action == "describe":
            if job_marker.is_file():
                if http_log:
                    job_env = (
                        job_env_file.read_text(encoding="utf-8")
                        if job_env_file.is_file()
                        else os.environ.get("POOL_FAKE_JOB_ENV", "")
                    )
                    if job_env:
                        print(f"HTTP-LOGGING-ON body: {job_env}", file=sys.stderr)
                return 0
            print(f"ERROR: job {name} not found", file=sys.stderr)
            return 1
        if action in {"create", "update", "deploy"}:
            env_val = option_value(args, "--set-env-vars") or ""
            if http_log and env_val:
                print(f"HTTP-LOGGING-ON body: {env_val}", file=sys.stderr)
            if action == "create" and job_marker.is_file():
                print(f"ERROR: job {name} already exists", file=sys.stderr)
                return 1
            if action == "update" and not job_marker.is_file():
                print(f"ERROR: job {name} does not exist", file=sys.stderr)
                return 1
            if os.environ.get("POOL_FAKE_JOB_FAIL") == name:
                fail_env = env_val
                if os.environ.get("POOL_FAKE_JOB_FAIL_ESCAPED") == "1":
                    fail_env = fail_env.replace("\n", "\\n")
                print(f"ERROR: gcloud failed for {name} with env {fail_env}", file=sys.stderr)
                return 1
            job_marker.write_text(action + "\n", encoding="utf-8")
            if env_val:
                job_env_file.write_text(env_val, encoding="utf-8")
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
            describe_counter_file = state_dir / f"scheduler.{name}.describe_attempts"
            describe_attempts = (
                int(describe_counter_file.read_text(encoding="utf-8").strip())
                if describe_counter_file.is_file()
                else 0
            )
            describe_attempts += 1
            describe_counter_file.write_text(f"{describe_attempts}\n", encoding="utf-8")
            first_describe_error = os.environ.get("POOL_FAKE_FIRST_DESCRIBE_ERROR")
            if first_describe_error is not None and describe_attempts == 1:
                print(first_describe_error, file=sys.stderr)
                return 1
            if (
                os.environ.get("POOL_FAKE_DESCRIBE_FAIL_AFTER_UPDATE") == "1"
                and (state_dir / f"scheduler.{name}.updated").is_file()
            ):
                print(f"ERROR: simulated describe failure after update for {name}", file=sys.stderr)
                return 1
            if "POOL_FAKE_SCHEDULER_DESCRIBE_RAW" in os.environ:
                print(os.environ["POOL_FAKE_SCHEDULER_DESCRIBE_RAW"])
                return 0
            if not state_file.is_file() or not sched_file.is_file():
                print(
                    "ERROR: (gcloud.scheduler.jobs.describe) NOT_FOUND: Job not found.",
                    file=sys.stderr,
                )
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
            create_fail = os.environ.get("POOL_FAKE_CREATE_FAIL", "")
            create_failure_text = (
                "ERROR: (gcloud.scheduler.jobs.create.http) DEADLINE_EXCEEDED: "
                "FAKE-CREATE-STDERR-SENTINEL"
            )
            if create_fail == "before-apply":
                print(create_failure_text, file=sys.stderr)
                return 1
            state_file.write_text("ENABLED\n", encoding="utf-8")
            sched_file.write_text(cadence + "\n", encoding="utf-8")
            if create_fail == "after-apply":
                print(create_failure_text, file=sys.stderr)
                return 1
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
            current_state = state_file.read_text(encoding="utf-8").strip()
            sched_file.write_text(cadence + "\n", encoding="utf-8")
            (state_dir / f"scheduler.{name}.updated").write_text("1\n", encoding="utf-8")
            if os.environ.get("POOL_FAKE_UPDATE_RESUMES") == "1":
                state_file.write_text("ENABLED\n", encoding="utf-8")
            elif (
                current_state == "UPDATE_FAILED"
                and os.environ.get("POOL_FAKE_UPDATE_KEEPS_UPDATE_FAILED") != "1"
                and update_fail != "after-apply"
            ):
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


def _read_env_log(path: Path) -> list[tuple[str, list[str]]]:
    if not path.is_file():
        return []
    entries: list[tuple[str, list[str]]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        parts = line.split("\t")
        entries.append((parts[0], parts[1:]))
    return entries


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
    update_keeps_update_failed: bool = False,
    describe_fail_after_update: bool = False,
    first_describe_error: str | None = None,
    create_fail: str = "",
    scheduler_describe_raw: str | None = None,
    fail_job: str = "",
    fail_job_escaped: bool = False,
    existing_jobs: tuple[str, ...] = (),
    scheduler_state: str | None = None,
    scheduler_cadence: str | None = None,
    state_dir: Path | None = None,
    log_http: str | None = None,
    env_log_file: Path | None = None,
    seeded_job_env: str | None = None,
    secrets_list: tuple[str, ...] | None = None,
    secrets_list_fail: bool = False,
    tmpdir: Path | None = None,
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
    if update_keeps_update_failed:
        extra_env["POOL_FAKE_UPDATE_KEEPS_UPDATE_FAILED"] = "1"
    if describe_fail_after_update:
        extra_env["POOL_FAKE_DESCRIBE_FAIL_AFTER_UPDATE"] = "1"
    if first_describe_error is not None:
        extra_env["POOL_FAKE_FIRST_DESCRIBE_ERROR"] = first_describe_error
    if create_fail:
        extra_env["POOL_FAKE_CREATE_FAIL"] = create_fail
    if scheduler_describe_raw is not None:
        extra_env["POOL_FAKE_SCHEDULER_DESCRIBE_RAW"] = scheduler_describe_raw
    if fail_job:
        extra_env["POOL_FAKE_JOB_FAIL"] = fail_job
    if fail_job_escaped:
        extra_env["POOL_FAKE_JOB_FAIL_ESCAPED"] = "1"
    if log_http is not None:
        extra_env["CLOUDSDK_CORE_LOG_HTTP"] = log_http
    if env_log_file is not None:
        extra_env["POOL_FAKE_ENV_LOG"] = str(env_log_file)
    if seeded_job_env is not None:
        extra_env["POOL_FAKE_JOB_ENV"] = seeded_job_env
    if secrets_list is not None:
        extra_env["POOL_FAKE_SECRETS_LIST"] = "\n".join(secrets_list)
    if secrets_list_fail:
        extra_env["POOL_FAKE_SECRETS_LIST_FAIL"] = "1"
    if tmpdir is not None:
        extra_env["TMPDIR"] = str(tmpdir)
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
    log_http: str | None = None,
    env_log_file: Path | None = None,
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
    if log_http is not None:
        extra_env["CLOUDSDK_CORE_LOG_HTTP"] = log_http
    if env_log_file is not None:
        extra_env["POOL_FAKE_ENV_LOG"] = str(env_log_file)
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

    # One Secret Manager inventory list happens after the Cloud SQL read and before any run jobs call.
    (secrets_call,) = _gcloud_calls(run, "secrets", "list")
    assert _flag_value(secrets_call, "--format") == "value(name)"
    (sql_call,) = _gcloud_calls(run, "sql", "instances", "describe")
    first_job_call = _gcloud_calls(run, "run", "jobs")[0]
    assert run.calls.index(sql_call) < run.calls.index(secrets_call) < run.calls.index(first_job_call)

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

    for call, expected_args, expected_timeout, expected_secrets, extra_env in (
        (schema_create, "-m,trusted_router.token_auction.schema_cli", "5m", SCHEMA_SECRETS, {}),
        (
            round_create,
            "-m,trusted_router.token_auction.tick_cli,--budget-seconds,40",
            "150s",
            ROUND_ALL_SECRETS,
            {"TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED": "true", **EXPECTED_ROUND_EMAIL_ENV},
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
        assert _flag_value(call, "--set-secrets") == expected_secrets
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
            if call is round_create:
                isolated.setenv("TR_AWS_ACCESS_KEY_ID", "test-access-key")
                isolated.setenv("TR_AWS_SECRET_ACCESS_KEY", "test-secret-key")
            settings = Settings(_env_file=None)  # type: ignore[call-arg]
        assert settings.auction_enabled is True
        assert settings.auction_database_auth == "gcp-iam"
        if call is round_create:
            assert settings.ses_enabled is True
            assert settings.ses_alert_from_name == "TrustedRouter Alerts"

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
    sched_actions = [call[5] for call in _gcloud_calls(run, "scheduler", "jobs")]
    assert sched_actions == ["describe", "create", "pause"]
    assert not _gcloud_calls(run, "scheduler", "jobs", "update")
    assert _read_fake_scheduler(state_dir) == ("ENABLED", PLACEHOLDER_CADENCE)
    assert "next release will finish the creation" in run.stderr
    (pause_error,) = [
        line
        for line in run.stderr.splitlines()
        if line.startswith("ERROR: failed to pause Cloud Scheduler job ")
    ]
    assert (
        f"it is, or may be, ENABLED at the placeholder cadence ({PLACEHOLDER_CADENCE})" in pause_error
    )
    assert (
        f"Read it with: gcloud --project {SYNTHETIC_PROJECT} scheduler jobs describe "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in pause_error
    assert (
        f"pause it with: gcloud --project {SYNTHETIC_PROJECT} scheduler jobs pause "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in pause_error
    _assert_no_forbidden_scheduler_actions(run)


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
    sched_actions = [call[5] for call in _gcloud_calls(run, "scheduler", "jobs")]
    assert sched_actions == [
        "describe",
        "create",
        "pause",
        "describe",
        "update",
        "describe",
        "pause",
    ]
    assert _read_fake_scheduler(state_dir) == ("ENABLED", REAL_CADENCE)
    critical_lines = [line for line in run.stderr.splitlines() if line.startswith("CRITICAL:")]
    assert critical_lines, run.stderr
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs pause "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in critical_lines[0]
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs delete "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in critical_lines[0]
    assert "pause is refused" in critical_lines[0]
    assert "next release creates it again, paused" in critical_lines[0]
    _assert_no_forbidden_scheduler_actions(run)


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
    sched_actions = [call[5] for call in _gcloud_calls(run, "scheduler", "jobs")]
    assert sched_actions == [
        "describe",
        "create",
        "pause",
        "describe",
        "update",
        "pause",
        "describe",
    ]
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
    assert sched_actions == [
        "describe",
        "create",
        "pause",
        "describe",
        "update",
        "describe",
        "describe",
        "describe",
        "pause",
        "describe",
        "describe",
        "describe",
    ]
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
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs delete "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in critical_lines[0]
    assert "pause is refused" in critical_lines[0]
    assert "next release creates it again, paused" in critical_lines[0]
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
    first_sched_actions = [call[5] for call in _gcloud_calls(first_run, "scheduler", "jobs")]
    assert first_sched_actions == [
        "describe",
        "create",
        "pause",
        "describe",
        "update",
        "pause",
        "describe",
    ]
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
    second_sched_actions = [call[5] for call in _gcloud_calls(second_run, "scheduler", "jobs")]
    assert second_sched_actions == [
        "describe",
        "describe",
        "update",
        "describe",
    ]
    assert _read_fake_scheduler(state_dir) == ("PAUSED", REAL_CADENCE)
    _assert_no_forbidden_scheduler_actions(second_run)


# -- F-A (A6): UPDATE_FAILED / non-ENABLED-non-PAUSED scheduler recovery -----------


def test_a6a_placeholder_update_failed_repair_succeeds_and_finishes_paused(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB),
        scheduler_state="UPDATE_FAILED",
        scheduler_cadence=PLACEHOLDER_CADENCE,
    )
    assert run.returncode == 0, summarise(run)
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    sched_actions = [call[5] for call in sched_calls]
    assert sched_actions == [
        "describe",
        "update",
        "describe",
        "pause",
        "describe",
        "update",
        "describe",
    ]

    expected_scheduler_uri = (
        f"https://us-central1-run.googleapis.com/apis/run.googleapis.com/v1/"
        f"namespaces/{SYNTHETIC_PROJECT}/jobs/{ROUND_JOB}:run"
    )
    repair_call = sched_calls[1]
    real_update_call = sched_calls[5]
    for call, expected_cadence in (
        (repair_call, PLACEHOLDER_CADENCE),
        (real_update_call, REAL_CADENCE),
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
        assert "--quiet" in call
    assert REAL_CADENCE not in repair_call

    assert _read_fake_scheduler(state_dir) == ("PAUSED", REAL_CADENCE)
    assert "UPDATE_FAILED" in run.stderr
    assert "retrying update at placeholder cadence" in run.stderr
    _assert_no_forbidden_scheduler_actions(run)


def test_a6b_placeholder_update_failed_repair_leaves_update_failed_exits_with_delete(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    expected_delete = (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs delete "
        f"{ROUND_SCHEDULE} --location=us-central1"
    )

    first_dir = tmp_path / "first"
    first_dir.mkdir()
    first_run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        first_dir,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB),
        scheduler_state="UPDATE_FAILED",
        scheduler_cadence=PLACEHOLDER_CADENCE,
        update_keeps_update_failed=True,
    )

    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second_run, _ = _run_pool_jobs(
        pool_jobs_harness,
        second_dir,
        mode="dark",
        state_dir=state_dir,
        update_keeps_update_failed=True,
    )

    for run in (first_run, second_run):
        assert run.returncode == 1
        sched_calls = _gcloud_calls(run, "scheduler", "jobs")
        assert [call[5] for call in sched_calls] == [
            "describe",
            "update",
            "describe",
            "describe",
            "describe",
            "pause",
        ]
        assert _flag_value(sched_calls[1], "--schedule") == PLACEHOLDER_CADENCE
        assert not any(REAL_CADENCE in arg for call in run.calls for arg in call)
        assert _read_fake_scheduler(state_dir) == ("UPDATE_FAILED", PLACEHOLDER_CADENCE)
        error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
        assert len(error_lines) == 1, run.stderr
        assert "UPDATE_FAILED" in error_lines[0]
        assert expected_delete in error_lines[0]
        assert "next release will finish" not in run.stdout + run.stderr
        _assert_no_forbidden_scheduler_actions(run)


def test_a6c_placeholder_update_failed_repair_update_call_fails_exits_with_delete(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB),
        scheduler_state="UPDATE_FAILED",
        scheduler_cadence=PLACEHOLDER_CADENCE,
        update_fail="before-apply",
    )
    assert run.returncode == 1
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == ["describe", "update", "pause"]
    assert _flag_value(sched_calls[1], "--schedule") == PLACEHOLDER_CADENCE
    assert not any(REAL_CADENCE in arg for call in run.calls for arg in call)
    assert _read_fake_scheduler(state_dir) == ("UPDATE_FAILED", PLACEHOLDER_CADENCE)
    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert len(error_lines) == 1, run.stderr
    assert "UPDATE_FAILED" in error_lines[0]
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs delete "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in error_lines[0]
    assert "next release will finish" not in run.stdout + run.stderr
    _assert_no_forbidden_scheduler_actions(run)


def test_r1b_repair_placeholder_readbacks_fail_after_enabling_pauses_and_exits(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    expected_delete = (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs delete "
        f"{ROUND_SCHEDULE} --location=us-central1"
    )
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB),
        scheduler_state="UPDATE_FAILED",
        scheduler_cadence=PLACEHOLDER_CADENCE,
        describe_fail_after_update=True,
    )
    assert run.returncode == 1
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == [
        "describe",
        "update",
        "describe",
        "describe",
        "describe",
        "pause",
    ]
    assert _flag_value(sched_calls[1], "--schedule") == PLACEHOLDER_CADENCE
    assert not any(REAL_CADENCE in arg for call in run.calls for arg in call)
    assert _read_fake_scheduler(state_dir) == ("PAUSED", PLACEHOLDER_CADENCE)
    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert len(error_lines) == 1, run.stderr
    assert "UPDATE_FAILED" in error_lines[0]
    assert expected_delete in error_lines[0]
    assert (
        f"The schedule may be ENABLED, at the placeholder cadence ({PLACEHOLDER_CADENCE})"
        in error_lines[0]
    )
    assert "A pause was attempted and not confirmed" in error_lines[0]
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs describe "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in error_lines[0]
    assert (
        f"pause it with: gcloud --project {SYNTHETIC_PROJECT} scheduler jobs pause "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in error_lines[0]
    assert "next release will finish" not in run.stdout + run.stderr
    _assert_no_forbidden_scheduler_actions(run)


def test_r1b_repair_placeholder_update_fails_after_apply_leaving_enabled_pauses_and_exits(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    expected_delete = (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs delete "
        f"{ROUND_SCHEDULE} --location=us-central1"
    )
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB),
        scheduler_state="UPDATE_FAILED",
        scheduler_cadence=PLACEHOLDER_CADENCE,
        update_resumes=True,
        update_fail="after-apply",
    )
    assert run.returncode == 1
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == ["describe", "update", "pause"]
    assert _flag_value(sched_calls[1], "--schedule") == PLACEHOLDER_CADENCE
    assert not any(REAL_CADENCE in arg for call in run.calls for arg in call)
    assert _read_fake_scheduler(state_dir) == ("PAUSED", PLACEHOLDER_CADENCE)
    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert len(error_lines) == 1, run.stderr
    assert "UPDATE_FAILED" in error_lines[0]
    assert expected_delete in error_lines[0]
    assert (
        f"The schedule may be ENABLED, at the placeholder cadence ({PLACEHOLDER_CADENCE})"
        in error_lines[0]
    )
    assert "A pause was attempted and not confirmed" in error_lines[0]
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs describe "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in error_lines[0]
    assert (
        f"pause it with: gcloud --project {SYNTHETIC_PROJECT} scheduler jobs pause "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in error_lines[0]
    assert "next release will finish" not in run.stdout + run.stderr
    _assert_no_forbidden_scheduler_actions(run)


@pytest.mark.parametrize("initial_state", ["UPDATE_FAILED", "DISABLED"])
def test_a6d_real_cadence_non_enabled_non_paused_warns_and_leaves_untouched(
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
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == ["describe"]
    assert _read_fake_scheduler(state_dir) == (initial_state, REAL_CADENCE)
    warning_lines = [line for line in run.stderr.splitlines() if line.startswith("WARNING:")]
    assert len(warning_lines) == 1, run.stderr
    assert initial_state in warning_lines[0]
    assert "left it as it is" in warning_lines[0]
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs delete "
        f"{ROUND_SCHEDULE} --location=us-central1"
    ) in warning_lines[0]
    assert "recreates it paused" in warning_lines[0]
    assert not any(line.startswith(("ERROR:", "CRITICAL:")) for line in run.stderr.splitlines())
    _assert_no_forbidden_scheduler_actions(run)


@pytest.mark.parametrize(
    "raw_describe",
    ["ENABLED", "garbled-no-tab", "", "\t* * * * *", "ENABLED\t"],
    ids=["state-only", "garbled", "empty", "missing-state", "missing-schedule"],
)
def test_a6e_unparseable_scheduler_describe_fails_with_describe_command_and_no_promise(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    raw_describe: str,
) -> None:
    run, _ = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB),
        scheduler_describe_raw=raw_describe,
    )
    assert run.returncode == 1
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == ["describe"]
    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert len(error_lines) == 1, run.stderr
    assert "cannot tell the schedule's state" in error_lines[0]
    assert (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs describe "
        f"{ROUND_SCHEDULE} --location=us-central1 --format='value(state,schedule)'"
    ) in error_lines[0]
    assert "next release will finish" not in run.stdout + run.stderr
    _assert_no_forbidden_scheduler_actions(run)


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
    secret_lists: int = 0,
) -> None:
    """A refused release ran nothing but the reads that precede the refusal.

    The only calls on record may be: one project lookup from sourcing _lib.sh,
    then the image lookup when the script got that far, then the Cloud SQL
    instance reads (with sleep pauses ignored), then the Secret Manager list
    read when the script got that far, in that exact order and nothing else
    at all.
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
        elif call[3:5] == ["secrets", "list"]:
            kinds.append(("secrets", "list"))
        else:
            raise AssertionError(f"unexpected command before refusal: {call}")
    expected: list[tuple[str, ...]] = [("projects", "describe")]
    expected += [("artifacts", "docker", "images", "describe")] * image_checks
    expected += [("sql", "instances", "describe")] * sql_reads
    expected += [("secrets", "list")] * secret_lists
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


def test_rollout_passes_only_the_listed_selling_providers(
    rollout_harness: DeployScriptHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_rollout_sql_fixture(monkeypatch)
    base_env = {
        "TR_DEPLOY_TARGET_REGIONS": "us-central1,us-east4",
        "TR_POOL_DEPLOY": "1",
        "TR_AUCTION_ALLOWED_WORKSPACES": "*",
    }

    for unset in ({}, {"TR_AUCTION_SELLING_PROVIDERS": ""}):
        none_run = rollout_harness.run(ROLLOUT_SCRIPT, extra_env={**base_env, **unset})
        assert none_run.returncode == 0, summarise(none_run)
        for call in _deploys_by_region(none_run).values():
            assert "TR_AUCTION_SELLING_PROVIDERS" not in _parse_set_env_vars(call)
        assert "Pool deploy: selling on for no provider" in none_run.stderr

    # The slugs reach every region and no log: the workflow's logs are public.
    for raw, summary in (("prov-a", "1 listed provider"), ("prov-a,prov.b", "2 listed providers")):
        run = rollout_harness.run(
            ROLLOUT_SCRIPT, extra_env={**base_env, "TR_AUCTION_SELLING_PROVIDERS": raw}
        )
        assert run.returncode == 0, summarise(run)
        deploys = _deploys_by_region(run)
        assert set(deploys) == {"us-central1", "us-east4"}
        for call in deploys.values():
            assert _parse_set_env_vars(call)["TR_AUCTION_SELLING_PROVIDERS"] == raw
        assert f"Pool deploy: selling on for {summary}" in run.stderr
        assert "prov-a" not in run.stdout + run.stderr

    for script in (ROLLOUT_SCRIPT, POOL_PREFLIGHT_SCRIPT):
        for bad in ("*", "prov a", "Prov", ",prov", "prov,", "prov,,b", "prov|X=1", "prov\nb"):
            run = rollout_harness.run(
                script, extra_env={**base_env, "TR_AUCTION_SELLING_PROVIDERS": bad}
            )
            assert run.returncode == 1, (script, bad, summarise(run))
            assert "invalid TR_AUCTION_SELLING_PROVIDERS value" in run.stderr
            assert not _gcloud_calls(run, "run", "deploy")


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
        # Every accepted certificate must also pass the application's validator,
        # and what the validator returns must validate to itself: the release
        # passes `parsed` as a setting and the application keeps the validated value.
        validated = validate_auction_ca_pem(parsed)
        assert validated == expected + "\n"
        assert validate_auction_ca_pem(validated) == validated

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
        assert (
            "\n          TR_AUCTION_SELLING_PROVIDERS: "
            "${{ secrets.TR_AUCTION_SELLING_PROVIDERS || '' }}"
        ) in metadata
    assert invocations == ["name: Warm all four regions in parallel (no traffic)"]

    pool_step_header = "- name: Deploy the Pool jobs (opt-in)"
    worker_step_header = "- name: Deploy the Pool rounds worker (opt-in)"
    report_step_header = "- name: Report a Pool rounds worker that was not deployed"
    assert workflow.count(pool_step_header) == 1
    assert workflow.count(worker_step_header) == 1
    assert workflow.count(report_step_header) == 1
    data_manager_pos = workflow.index("run: bash scripts/deploy/google_data_manager.sh")
    pool_step_pos = workflow.index(pool_step_header)
    worker_step_pos = workflow.index(worker_step_header)
    report_step_pos = workflow.index(report_step_header)
    smoke_pos = workflow.index("- name: Smoke test prod")
    assert data_manager_pos < pool_step_pos < worker_step_pos < report_step_pos < smoke_pos

    pool_step_block = workflow[pool_step_pos:worker_step_pos]
    assert "TR_POOL_DEPLOY: ${{ vars.TR_POOL_DEPLOY || '0' }}" in pool_step_block
    assert "TR_AUCTION_ALLOWED_WORKSPACES" not in pool_step_block
    assert "TR_AUCTION_SELLING_PROVIDERS" not in pool_step_block
    assert "run: bash scripts/deploy/pool_jobs.sh" in pool_step_block

    parsed_workflow = yaml.safe_load(workflow)
    rollout_steps = parsed_workflow["jobs"]["rollout-secondaries"]["steps"]
    (worker_step,) = [
        step
        for step in rollout_steps
        if isinstance(step, dict) and step.get("name") == "Deploy the Pool rounds worker (opt-in)"
    ]
    assert worker_step["id"] == "pool-rounds-worker"
    assert worker_step["continue-on-error"] is True
    assert worker_step["timeout-minutes"] == 8
    assert worker_step["env"] == {"TR_POOL_DEPLOY": "${{ vars.TR_POOL_DEPLOY || '0' }}"}
    assert worker_step["run"] == "bash scripts/deploy/pool_rounds_worker.sh"

    report_step = rollout_steps[rollout_steps.index(worker_step) + 1]
    assert report_step["name"] == "Report a Pool rounds worker that was not deployed"
    assert report_step["if"] == "${{ success() && steps.pool-rounds-worker.outcome != 'success' }}"
    assert report_step["continue-on-error"] is True
    assert "::warning::" in report_step["run"]
    assert "GITHUB_STEP_SUMMARY" in report_step["run"]

    orchestrator = ORCHESTRATOR_SCRIPT.read_text(encoding="utf-8")
    rollout_pos = orchestrator.index('bash "${SCRIPT_DIR}/deploy/rollout.sh"')
    trust_pos = orchestrator.index('bash "${SCRIPT_DIR}/deploy/trust_jobs.sh"')
    pool_pos = orchestrator.index('bash "${SCRIPT_DIR}/deploy/pool_jobs.sh"')
    worker_pos = orchestrator.index('bash "${SCRIPT_DIR}/deploy/pool_rounds_worker.sh"')
    synthetic_pos = orchestrator.index('bash "${SCRIPT_DIR}/deploy/synthetic.sh"')
    assert rollout_pos < trust_pos < pool_pos < worker_pos < synthetic_pos


def test_t17_pool_jobs_step_sits_after_the_unconditional_enforcement() -> None:
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    pool = "Deploy the Pool jobs (opt-in)"
    worker = "Deploy the Pool rounds worker (opt-in)"
    report = "Report a Pool rounds worker that was not deployed"
    names = re.findall(r"^      - name: (.+)$", workflow, flags=re.MULTILINE)
    assert names.count(pool) == 1
    assert names.count(worker) == 1
    assert names.count(report) == 1
    at = names.index(pool)
    # A failing opt-in step skips every later step of its job, so it must not
    # sit before the enforcement that runs on every release.
    assert names[at - 1] == "Enforce Google Data Manager sharing disabled"
    assert names[at + 1] == worker
    assert names[at + 2] == report
    assert names[at + 3] == "Smoke test prod"
    step = workflow.split(f"\n      - name: {pool}\n", 1)[1].split("\n      - ", 1)[0]
    lines = [line.strip() for line in step.splitlines()]
    assert [line for line in lines if line and not line.startswith("#")] == [
        "env:",
        "TR_POOL_DEPLOY: ${{ vars.TR_POOL_DEPLOY || '0' }}",
        "run: bash scripts/deploy/pool_jobs.sh",
    ]
    assert workflow.count("scripts/deploy/pool_jobs.sh") == 1

    worker_step = workflow.split(f"\n      - name: {worker}\n", 1)[1].split("\n      - ", 1)[0]
    worker_lines = [line.strip() for line in worker_step.splitlines()]
    assert [line for line in worker_lines if line and not line.startswith("#")] == [
        "id: pool-rounds-worker",
        "continue-on-error: true",
        "timeout-minutes: 8",
        "env:",
        "TR_POOL_DEPLOY: ${{ vars.TR_POOL_DEPLOY || '0' }}",
        "run: bash scripts/deploy/pool_rounds_worker.sh",
    ]
    assert workflow.count("scripts/deploy/pool_rounds_worker.sh") == 1
    comment_above_worker = " ".join(
        line.lstrip().removeprefix("#").strip()
        for line in workflow.split("run: bash scripts/deploy/pool_jobs.sh\n", 1)[1]
        .split(f"\n      - name: {worker}\n", 1)[0]
        .splitlines()
        if line.lstrip().startswith("#")
    )
    assert "cannot complete a run does not replace one that can" in comment_above_worker
    assert "after a new revision has already taken over" in comment_above_worker
    assert "earlier revision" not in comment_above_worker
    assert "next release tries again" in comment_above_worker

    orchestrator = ORCHESTRATOR_SCRIPT.read_text(encoding="utf-8")
    non_comment_orchestrator = "\n".join(
        line for line in orchestrator.splitlines() if not line.lstrip().startswith("#")
    )
    phase_order = re.findall(r"deploy/([A-Za-z0-9_.-]+\.sh)", non_comment_orchestrator)
    at = phase_order.index("pool_jobs.sh")
    assert phase_order[at - 1] == "trust_jobs.sh"
    assert phase_order[at + 1] == "pool_rounds_worker.sh"
    assert phase_order[at + 2] == "synthetic.sh"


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
    assert {
        "pool_preflight.sh",
        "infra.sh",
        "trust_jobs.sh",
        "pool_jobs.sh",
        "pool_rounds_worker.sh",
        "synthetic.sh",
    } <= set(phase_scripts)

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
        < happy_phases.index("pool_rounds_worker.sh")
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
    assert "pool_rounds_worker.sh" not in jobs_fail_phases
    assert "synthetic.sh" not in jobs_fail_phases

    worker_fail_log = tmp_path / "worker-fail.log"
    worker_fail_run = harness.run(
        ORCHESTRATOR_SCRIPT_REL,
        extra_env={
            "ORCHESTRATOR_PHASE_LOG": str(worker_fail_log),
            "ORCHESTRATOR_FAIL_PHASE": "pool_rounds_worker.sh",
        },
    )
    assert worker_fail_run.returncode == 0, summarise(worker_fail_run)
    worker_fail_phases = worker_fail_log.read_text(encoding="utf-8").splitlines()
    assert (
        worker_fail_phases.index("pool_jobs.sh")
        < worker_fail_phases.index("pool_rounds_worker.sh")
        < worker_fail_phases.index("synthetic.sh")
    ), worker_fail_phases
    assert any(
        line.startswith("WARNING:") for line in worker_fail_run.stderr.splitlines()
    ), worker_fail_run.stderr


def test_t17_pool_rounds_worker_failure_report_writes_warning_and_summary(
    tmp_path: Path,
) -> None:
    """Execute the worker failure reporting step and check both the warning and summary."""
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    rollout_steps = workflow["jobs"]["rollout-secondaries"]["steps"]
    (worker_index,) = [
        idx
        for idx, step in enumerate(rollout_steps)
        if isinstance(step, dict) and step.get("name") == "Deploy the Pool rounds worker (opt-in)"
    ]
    worker_step = rollout_steps[worker_index]
    report_step = rollout_steps[worker_index + 1]
    assert worker_step["id"] == "pool-rounds-worker"
    assert report_step["name"] == "Report a Pool rounds worker that was not deployed"
    assert report_step["if"] == "${{ success() && steps.pool-rounds-worker.outcome != 'success' }}"
    assert report_step["continue-on-error"] is True

    summary_file = tmp_path / "step-summary.md"
    summary_file.write_text("earlier summary line\n", encoding="utf-8")
    bash = shutil.which("bash") or "/bin/bash"
    result = subprocess.run(  # noqa: S603 - execute the workflow step script against a temp summary file
        [bash, "-c", report_step["run"]],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GITHUB_STEP_SUMMARY": str(summary_file),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""

    stdout_lines = result.stdout.splitlines()
    assert len(stdout_lines) == 1, stdout_lines
    assert stdout_lines[0].startswith("::warning::"), stdout_lines
    sentence = stdout_lines[0].removeprefix("::warning::")
    assert sentence == (
        "The Pool rounds worker was not deployed, or its deployment could not be checked; "
        "the release goes on. Read the step for which. If this release changes TR_POOL_DEPLOY, "
        "the change may not have reached the worker."
    )

    summary_text = summary_file.read_text(encoding="utf-8")
    assert summary_text.startswith("earlier summary line\n"), summary_text
    assert sentence in summary_text.splitlines(), summary_text


def test_t17_worker_failure_texts_never_claim_earlier_revision_continues() -> None:
    """Worker deploy comments and failure warnings avoid claiming that the earlier revision goes on."""
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    worker_section = workflow_text.split("run: bash scripts/deploy/pool_jobs.sh\n", 1)[1].split(
        "- name: Smoke test prod", 1
    )[0]
    worker_script_text = (ROOT / "scripts" / "deploy" / "pool_rounds_worker.sh").read_text(
        encoding="utf-8"
    )
    orchestrator_text = ORCHESTRATOR_SCRIPT.read_text(encoding="utf-8")
    orchestrator_worker = orchestrator_text.split('bash "${SCRIPT_DIR}/deploy/pool_jobs.sh"', 1)[
        1
    ].split('bash "${SCRIPT_DIR}/deploy/synthetic.sh"', 1)[0]

    for label, text in (
        ("deploy-production.yml", worker_section),
        ("pool_rounds_worker.sh", worker_script_text),
        ("deploy-gcp.sh", orchestrator_worker),
    ):
        lower = text.lower()
        assert "earlier revision" not in lower, label
        assert "keeps the traffic" not in lower, label
        assert "goes on running rounds" not in lower, label

    assert "cannot complete a run does not replace one that can" in " ".join(
        worker_section.split()
    )
    assert "cannot complete a run does not replace one that can" in " ".join(
        line.lstrip("#").strip() for line in worker_script_text.splitlines() if line.startswith("#")
    )
    assert "could not be checked" in orchestrator_worker


_WARM_STEP_GCLOUD_STUB = r"""#!/usr/bin/env python3
import sys


def option_value(argv: list[str], name: str) -> str | None:
    prefix = f"{name}="
    for idx, arg in enumerate(argv):
        if arg.startswith(prefix):
            return arg[len(prefix):]
        if arg == name and idx + 1 < len(argv):
            return argv[idx + 1]
    return None


def main() -> int:
    args = sys.argv[1:]
    if len(args) >= 4 and args[:3] == ["run", "services", "describe"]:
        service = args[3]
        region = option_value(args, "--region")
        if not region:
            print("ERROR: missing --region", file=sys.stderr)
            return 1
        print(f"{service}-rev-{region}")
        return 0
    print(f"ERROR: unexpected gcloud command: {' '.join(args)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
"""


_WARM_STEP_ROLLOUT_STUB = r"""#!/usr/bin/env bash
set -euo pipefail
python3 - "$WARM_ROLLOUT_RECORD" <<'PY'
import fcntl
import json
import os
import sys

record = {
    "TR_DEPLOY_TARGET_REGIONS": os.environ.get("TR_DEPLOY_TARGET_REGIONS"),
    "TR_DEPLOY_NO_TRAFFIC": os.environ.get("TR_DEPLOY_NO_TRAFFIC"),
    "TR_DEPLOY_RECONCILE_LB": os.environ.get("TR_DEPLOY_RECONCILE_LB"),
    "TR_POOL_DEPLOY": os.environ.get("TR_POOL_DEPLOY"),
    "TR_AUCTION_ALLOWED_WORKSPACES": os.environ.get("TR_AUCTION_ALLOWED_WORKSPACES"),
    "TR_AUCTION_SELLING_PROVIDERS": os.environ.get("TR_AUCTION_SELLING_PROVIDERS"),
    "IMAGE_TAG": os.environ.get("IMAGE_TAG"),
}
with open(sys.argv[1], "a", encoding="utf-8") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    handle.write(json.dumps(record, sort_keys=True) + "\n")
    handle.flush()
PY
exit "${WARM_ROLLOUT_RC:-0}"
"""


def _wait_for_warm_status_files(
    runner_temp: Path,
    regions: list[str],
    *,
    timeout: float = 30.0,
) -> dict[str, str]:
    status_paths = {region: runner_temp / f"warmup-status-{region}" for region in regions}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(path.is_file() for path in status_paths.values()):
            break
        time.sleep(0.05)
    missing = [region for region, path in status_paths.items() if not path.is_file()]
    assert not missing, f"timed out waiting for warm status files: {missing}"
    return {region: path.read_text(encoding="utf-8").strip() for region, path in status_paths.items()}


def test_r4_workflow_warm_all_step_executes_rollout_with_pool_env(
    tmp_path: Path,
) -> None:
    """Execute the workflow's parallel-warm run block to prove rollout.sh runs with Pool env."""
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    step_name = "Warm all four regions in parallel (no traffic)"
    matches = [
        (job_name, job, step)
        for job_name, job in workflow["jobs"].items()
        for step in job.get("steps", [])
        if isinstance(step, dict) and step.get("name") == step_name
    ]
    assert len(matches) == 1, [job_name for job_name, _, _ in matches]
    job_name, job, step = matches[0]
    assert job_name == "deploy"

    step_env = step["env"]
    assert step_env["TR_POOL_DEPLOY"] == "${{ vars.TR_POOL_DEPLOY || '0' }}"
    assert (
        step_env["TR_AUCTION_ALLOWED_WORKSPACES"]
        == "${{ secrets.TR_AUCTION_ALLOWED_WORKSPACES || '' }}"
    )
    assert (
        step_env["TR_AUCTION_SELLING_PROVIDERS"]
        == "${{ secrets.TR_AUCTION_SELLING_PROVIDERS || '' }}"
    )
    assert "IMAGE_TAG" in step_env

    step_run = step["run"]
    regions_match = re.search(r"^\s*regions=\(([^)]+)\)\s*$", step_run, flags=re.M)
    assert regions_match is not None, step_run
    regions = regions_match.group(1).split()
    assert len(regions) == 4, regions
    primary_region = regions[0]
    assert primary_region == "us-central1"

    harness = DeployScriptHarness(tmp_path / "warm-step-harness")
    harness.write_script("scripts/deploy/rollout.sh", _WARM_STEP_ROLLOUT_STUB)
    fake_gcloud = harness.bin / "gcloud"
    fake_gcloud.write_text(_WARM_STEP_GCLOUD_STUB, encoding="utf-8")
    fake_gcloud.chmod(0o755)
    step_script = harness.write_script(
        "scripts/deploy/_test_warm_all_step.sh",
        "#!/usr/bin/env bash\n" + step_run,
    )

    test_allow_list = "ws-alpha,ws-beta"
    supplied_step_env = {
        "IMAGE_TAG": "abc1234",
        "TR_TRUST_STRIPE_ACCOUNT_ID": "",
        "TR_POOL_DEPLOY": "dark",
        "TR_AUCTION_ALLOWED_WORKSPACES": test_allow_list,
        "TR_AUCTION_SELLING_PROVIDERS": "prov-a,prov-b",
    }
    service = str(job["env"]["SERVICE"])
    project_id = str(job["env"]["PROJECT_ID"])
    base_env = {
        **{key: supplied_step_env[key] for key in step_env if key in supplied_step_env},
        "SERVICE": service,
        "PROJECT_ID": project_id,
    }

    happy_dir = tmp_path / "happy"
    happy_runner_temp = happy_dir / "runner-temp"
    happy_runner_temp.mkdir(parents=True)
    happy_github_output = happy_dir / "github-output"
    happy_github_output.write_text("", encoding="utf-8")
    happy_record = happy_dir / "rollout-record.jsonl"

    happy_run = harness.run(
        step_script,
        extra_env={
            **base_env,
            "RUNNER_TEMP": str(happy_runner_temp),
            "GITHUB_OUTPUT": str(happy_github_output),
            "WARM_ROLLOUT_RECORD": str(happy_record),
            "WARM_ROLLOUT_RC": "0",
        },
    )
    assert happy_run.returncode == 0, summarise(happy_run)
    happy_statuses = _wait_for_warm_status_files(happy_runner_temp, regions)
    assert happy_statuses == {region: "0" for region in regions}

    records = [
        json.loads(line)
        for line in happy_record.read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert len(records) == len(regions), records
    by_region = {rec["TR_DEPLOY_TARGET_REGIONS"]: rec for rec in records}
    assert set(by_region) == set(regions), records
    for region in regions:
        rec = by_region[region]
        assert rec["TR_POOL_DEPLOY"] == "dark"
        assert rec["TR_AUCTION_ALLOWED_WORKSPACES"] == test_allow_list
        assert rec["TR_AUCTION_SELLING_PROVIDERS"] == "prov-a,prov-b"
        assert rec["TR_DEPLOY_NO_TRAFFIC"] == "1"
        assert rec["TR_DEPLOY_RECONCILE_LB"] == ("1" if region == primary_region else "0")
        assert rec["IMAGE_TAG"] == "abc1234"

    outputs = dict(
        line.split("=", 1)
        for line in happy_github_output.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert outputs["us_central1_revision"] == f"{service}-rev-{primary_region}"

    fail_dir = tmp_path / "fail"
    fail_runner_temp = fail_dir / "runner-temp"
    fail_runner_temp.mkdir(parents=True)
    fail_github_output = fail_dir / "github-output"
    fail_github_output.write_text("", encoding="utf-8")
    fail_record = fail_dir / "rollout-record.jsonl"

    fail_run = harness.run(
        step_script,
        extra_env={
            **base_env,
            "RUNNER_TEMP": str(fail_runner_temp),
            "GITHUB_OUTPUT": str(fail_github_output),
            "WARM_ROLLOUT_RECORD": str(fail_record),
            "WARM_ROLLOUT_RC": "1",
        },
    )
    assert fail_run.returncode != 0
    fail_statuses = _wait_for_warm_status_files(fail_runner_temp, regions)
    assert fail_statuses == {region: "1" for region in regions}
    assert "us_central1_revision=" not in fail_github_output.read_text(encoding="utf-8")
    fail_records = [
        json.loads(line)
        for line in fail_record.read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert len(fail_records) == len(regions), fail_records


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


@pytest.mark.parametrize(
    "allowed",
    ["ws-prod,ws-prod-acme,ws", "ws-prod-acme,ws,ws-prod", "ws,ws-prod,ws-prod-acme"],
    ids=["short-between", "longest-first", "shortest-first"],
)
def test_t4_redaction_replaces_the_longer_of_two_ids_before_the_one_it_starts_with(
    rollout_harness: DeployScriptHarness,
    allowed: str,
) -> None:
    """An id that is the start of another must not leave the rest of the longer one."""
    script = rollout_harness.write_script(
        "scripts/deploy/_test_pool_redact_prefix.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pool_settings.sh"\n'
        f'POOL_ALLOWED_WORKSPACES="{allowed}"\n'
        'pool_redact_text "workspace ws-prod-acme rejected; ws-prod refused; ws next"\n',
    )
    run = rollout_harness.run(script)
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    assert run.stdout == "workspace [redacted] rejected; [redacted] refused; [redacted] next"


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
        "TR_AUCTION_SELLING_PROVIDERS: ${{ secrets.TR_AUCTION_SELLING_PROVIDERS || '' }}",
        "run: bash scripts/deploy/pool_preflight.sh",
    ]


# -- T19: runbook Pool section stays aligned with code and deploy scripts ----------


def _string_keys(node: ast.Dict) -> dict[str, ast.expr]:
    return {
        key.value: value
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def _nested_dict_keys(node: ast.AST, label: str) -> set[str]:
    """Extract the string keys of the single dict literal inside an AST subtree."""
    found = [_string_keys(inner) for inner in ast.walk(node) if isinstance(inner, ast.Dict)]
    assert len(found) == 1, f"{label} serializer dict was not found"
    return set(found[0])


def _minute_report_keys() -> tuple[set[str], set[str], set[str], set[str]]:
    """Every key of the minute's report, plus its `ledger`, `fence`, and `resting` parts."""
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
    fence_keys = _nested_dict_keys(top["fence"], "fence report")
    resting_keys = _nested_dict_keys(top["resting"], "minute report resting")
    return every, set(_string_keys(ledger)), fence_keys, resting_keys


def _logged_markers() -> set[str]:
    """The first word of every message the exchange's code or its routes log."""
    return {marker for marker, _level in _logged_lines()}


def _logged_lines() -> set[tuple[str, str]]:
    """The first word and the level of every message under token_auction/ and its routes.

    Read from the calls themselves: a name that survives only in a comment,
    a docstring or some other string is not a line a process can log.
    """
    levels = {"debug", "info", "warning", "error", "exception", "critical", "log"}
    markers: set[tuple[str, str]] = set()
    for source in (*sorted(TOKEN_AUCTION_DIR.glob("*.py")), AUCTION_ROUTES):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in levels:
                continue
            # The message is the first argument, or the second of `log(level,
            # message)`. A string further along is a value the message formats,
            # not what the line starts with.
            message_index = 1 if node.func.attr == "log" else 0
            if len(node.args) <= message_index:
                continue
            message = node.args[message_index]
            if isinstance(message, ast.Constant) and isinstance(message.value, str) and message.value.split():
                markers.add((message.value.split()[0], node.func.attr))
    return markers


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


def _fence_status_line_keys() -> tuple[set[str], set[str]]:
    """The top-level and `resting` entry keys of `auction_fence.status`, from fence_cli.py."""
    tree = ast.parse((TOKEN_AUCTION_DIR / "fence_cli.py").read_text(encoding="utf-8"))
    found = [
        keys
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict) and "stop_ledger_mark" in (keys := _string_keys(node))
    ]
    assert len(found) == 1, "the fence status JSON serializer was not found in fence_cli.py"
    top = found[0]
    resting_keys = _nested_dict_keys(top["resting"], "fence status resting")
    return set(top), resting_keys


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

    inline_tokens = re.findall(r"(?<!`)`([^`\n]+)`(?!`)", section)

    log_tokens = sorted(
        {
            token
            for token in inline_tokens
            if re.fullmatch(r"auction(?:_[a-z]+)?\.[a-z]+(?:_[a-z]+)*", token)
        }
    )
    assert log_tokens
    logged_markers = _logged_markers()
    assert len(logged_markers) > len(log_tokens)
    missing_log_tokens = [token for token in log_tokens if token not in logged_markers]
    assert missing_log_tokens == [], f"runbook log lines that no call logs: {missing_log_tokens}"

    # The watch list says that one search for ".announce" shows every line
    # about the pause emails, names them all, and says which are not errors.
    announce_lines = {(marker, level) for marker, level in _logged_lines() if "announce" in marker}
    assert announce_lines
    assert all(".announce" in marker for marker, _level in announce_lines), sorted(announce_lines)
    assert {marker for marker, _level in announce_lines} == {
        token for token in log_tokens if "announce" in token
    }
    assert {marker for marker, level in announce_lines if level != "error"} == {
        "auction_tick.announced",
        "auction_overload.announce_stopped",
        "auction_overload.announce_claim_lost",
        "auction.announce_sweep_retry",
    }
    assert "provisional" not in section
    assert "not on this branch" not in section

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
    report_keys, ledger_keys, fence_keys, report_resting_keys = _minute_report_keys()
    schema_keys = _schema_line_keys()
    fence_status_keys, fence_resting_keys = _fence_status_line_keys()
    # The first run's last proof compares the book's identity across two runs
    # of the schema job, and the round's report repeats it.
    assert "`book_id`" in section
    assert "book_id" in schema_keys, sorted(schema_keys)
    assert "book_id" in report_keys, sorted(report_keys)
    assert "fence" in report_keys, sorted(report_keys)
    assert "outcome" in fence_keys, sorted(fence_keys)
    unknown_quoted_names = [
        name for name in quoted_names if name not in report_keys | schema_keys | fence_status_keys
    ]
    assert unknown_quoted_names == [], (
        f"runbook quoted names that no job's JSON line carries: {unknown_quoted_names}"
    )
    # The section says these are in the report's `ledger` part.
    said_to_be_ledger_fields = {"applied", "refused", "failed", "reached_end"}
    assert said_to_be_ledger_fields <= set(quoted_names), sorted(said_to_be_ledger_fields - set(quoted_names))
    assert said_to_be_ledger_fields <= ledger_keys, sorted(said_to_be_ledger_fields - ledger_keys)

    # A release's own log lines that the section quotes as proofs are lines
    # the scripts write, and the secrets it names are the ones the round job
    # is given.
    rollout_text = (ROOT / ROLLOUT_SCRIPT).read_text(encoding="utf-8")
    quoted_release_lines = [token for token in inline_tokens if token.startswith("Pool deploy:")]
    assert "Pool deploy: dark (settings passed, Pool closed)" in quoted_release_lines
    assert "Pool deploy: live for" in quoted_release_lines
    assert "Pool deploy: selling on for" in quoted_release_lines
    release_line_prefixes = {"Pool deploy: live for", "Pool deploy: selling on for"}
    for quoted_line in quoted_release_lines:
        # A whole line ends where the script's string ends; the two prefixes the
        # section quotes are followed by what the release deployed.
        ending = " " if quoted_line in release_line_prefixes else '"'
        assert f'log "{quoted_line}{ending}' in rollout_text, quoted_line
    settings_text = (ROOT / POOL_SETTINGS_SCRIPT).read_text(encoding="utf-8")
    named_secrets = sorted({token for token in inline_tokens if token.startswith("trustedrouter-aws-")})
    assert named_secrets == sorted([AWS_ACCESS_KEY_SECRET, AWS_SECRET_KEY_SECRET])
    for secret_name, setting_name in (
        (AWS_ACCESS_KEY_SECRET, "TR_AWS_ACCESS_KEY_ID"),
        (AWS_SECRET_KEY_SECRET, "TR_AWS_SECRET_ACCESS_KEY"),
    ):
        assert f"`{setting_name}` from `{secret_name}`" in section
        assert f'"{setting_name}={secret_name}:latest"' in settings_text

    # Resting counts come from the minute report's `resting` part and the fence
    # command's `auction_fence.status` line, held to the real serializers.
    resting_after_code = section.split("in its `resting` part:", 1)[1].split("```\n\n", 1)[1]
    resting_bullets_block = resting_after_code.split("\n\n", 1)[0]
    explained_resting_fields = set(
        re.findall(r"^- `([a-z_]+)`:", resting_bullets_block, flags=re.M)
    )
    assert explained_resting_fields
    assert {"grade"} | explained_resting_fields == report_resting_keys, (
        f"runbook resting fields do not match service.py serializer: "
        f"{sorted(explained_resting_fields)} vs {sorted(report_resting_keys)}"
    )
    assert fence_resting_keys == report_resting_keys, (
        f"fence_cli.py resting fields do not match service.py: "
        f"{sorted(fence_resting_keys)} vs {sorted(report_resting_keys)}"
    )

    status_sentence = section.split("The line is `auction_fence.status` with ", 1)[1].split(
        ".", 1
    )[0]
    status_sentence_without_notes = re.sub(r"\([^)]*\)", "", status_sentence)
    listed_status_fields = set(re.findall(r"`([a-z_]+)`", status_sentence_without_notes))
    assert listed_status_fields
    assert listed_status_fields == fence_status_keys, (
        f"runbook auction_fence.status fields do not match fence_cli.py serializer: "
        f"{sorted(listed_status_fields)} vs {sorted(fence_status_keys)}"
    )

    defined_pool_names = set(
        re.findall(r'^POOL_[A-Z_]+="(trusted-router-pool-[a-z0-9-]+)"', settings_text, flags=re.M)
    )
    assert len(defined_pool_names) == 4, defined_pool_names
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
    line is the only signal that names them. This holds the policy, parsed as
    the YAML it is, to the job name the release creates, and holds its pattern
    to the line the worker really writes: both calls that log it, at the level
    they log it, under the logger's name and in the format the job configures.
    """
    policy_path = ROOT / "scripts" / "deploy" / "gateway-alerts" / "pool-ledger-order-error.yaml"
    policy = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    assert policy["displayName"] == "TR Pool: ledger order error"
    assert policy["enabled"] is True
    assert policy["combiner"] == "OR"
    assert policy["alertStrategy"] == {
        "notificationRateLimit": {"period": "1800s"},
        "autoClose": "1800s",
    }
    conditions = policy["conditions"]
    assert len(conditions) == 1, conditions
    assert set(conditions[0]) == {"displayName", "conditionMatchedLog"}, conditions[0]
    assert set(conditions[0]["conditionMatchedLog"]) == {"filter"}, conditions[0]
    log_filter = conditions[0]["conditionMatchedLog"]["filter"]

    settings_text = (ROOT / POOL_SETTINGS_SCRIPT).read_text(encoding="utf-8")
    round_job = re.search(r'^POOL_ROUND_JOB_NAME="([a-z0-9-]+)"$', settings_text, flags=re.M)
    assert round_job is not None
    assert round_job.group(1) == ROUND_JOB
    rounds_service = re.search(
        r'^POOL_ROUNDS_SERVICE_NAME="([a-z0-9-]+)"$', settings_text, flags=re.M
    )
    assert rounds_service is not None
    assert rounds_service.group(1) == "trusted-router-pool-rounds"
    assert "Pool's rounds" in policy["documentation"]["content"]
    assert "round job" not in policy["documentation"]["content"]
    assert "Pool's rounds" in conditions[0]["displayName"]
    assert "round job" not in conditions[0]["displayName"]
    before_pattern = (
        '((resource.type = "cloud_run_job" AND '
        f'resource.labels.job_name = "{round_job.group(1)}") OR '
        '(resource.type = "cloud_run_revision" AND '
        f'resource.labels.service_name = "{rounds_service.group(1)}")) AND '
        'textPayload =~ "'
    )
    assert log_filter.startswith(before_pattern), log_filter
    assert log_filter.endswith('"'), log_filter
    pattern = log_filter[len(before_pattern) : -1]
    assert pattern == "^ERROR[: ]trusted_router\\.token_auction\\.ledger[: ]auction_ledger\\.order_error "

    # The calls that write the line, read from the source as calls: a string
    # that merely sits in the file (a comment, a docstring) is not one, and a
    # call at another level writes another line.
    ledger_path = TOKEN_AUCTION_DIR / "ledger.py"
    ledger_text = ledger_path.read_text(encoding="utf-8")
    assert "logger = logging.getLogger(__name__)" in ledger_text
    logger_name = ".".join(ledger_path.relative_to(ROOT / "src").with_suffix("").parts)
    logged: list[tuple[str, str]] = []
    for node in ast.walk(ast.parse(ledger_text)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args):
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        if not first.value.startswith("auction_ledger.order_error"):
            continue
        assert ast.unparse(node.func.value) == "logger", ast.unparse(node.func)
        logged.append((node.func.attr, first.value))
    assert [level for level, _ in logged] == ["error", "error"], logged
    assert sum("kind=%s" in message for _, message in logged) == 1, logged
    assert "counts.add_order_error()" in ledger_text
    assert "order_errors" in ledger_text

    # The round job configures the standard library's default line (level,
    # logger, message) at INFO. Another format, such as JSON, would move the
    # line out of textPayload, and the pattern would read nothing.
    tick_text = (TOKEN_AUCTION_DIR / "tick_cli.py").read_text(encoding="utf-8")
    configured = [
        ast.unparse(node)
        for node in ast.walk(ast.parse(tick_text))
        if isinstance(node, ast.Call) and ast.unparse(node.func).startswith("logging.")
        and ast.unparse(node.func) != "logging.getLogger"
    ]
    assert configured == ["logging.basicConfig(level=logging.INFO)"], configured

    formatter = logging.Formatter(logging.BASIC_FORMAT)
    for level, message in logged:
        arguments = tuple(7 if spec == "%d" else "x" for spec in re.findall(r"%[sd]", message))
        written = formatter.format(
            logging.LogRecord(logger_name, getattr(logging, level.upper()), __file__, 0, message, arguments, None)
        )
        assert re.search(pattern, written), written
        quieter = formatter.format(
            logging.LogRecord(logger_name, logging.WARNING, __file__, 0, message, arguments, None)
        )
        assert not re.search(pattern, quieter), quieter


# -- F-B (B4): gcloud HTTP logging (CLOUDSDK_CORE_LOG_HTTP) ------------------------


_HTTP_LOGGING_GCLOUD_WRAPPER = r"""#!/usr/bin/env python3
import fcntl
import os
import subprocess
import sys
from pathlib import Path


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
    args = strip_global_project(raw_argv)
    log_http_raw = os.environ.get("CLOUDSDK_CORE_LOG_HTTP")
    http_log = (log_http_raw or "").lower() in {"true", "1"}

    env_log = os.environ.get("POOL_FAKE_ENV_LOG")
    if env_log:
        parts = [
            "UNSET" if log_http_raw is None else log_http_raw,
            "gcloud",
            *[arg.replace("\n", "\\n").replace("\t", "\\t") for arg in args],
        ]
        with open(env_log, "a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.write("\t".join(parts) + "\n")
            handle.flush()

    state_dir_raw = os.environ.get("POOL_FAKE_STATE_DIR")
    state_dir = Path(state_dir_raw) if state_dir_raw else None
    if state_dir is not None:
        state_dir.mkdir(parents=True, exist_ok=True)

    generic = Path(__file__).resolve().parent / "generic" / "gcloud"
    proc = subprocess.run(
        [str(generic), *raw_argv],
        stdin=sys.stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )

    if args[:2] == ["run", "deploy"] and state_dir is not None:
        env_arg = option_value(args, "--set-env-vars")
        region = option_value(args, "--region") or "default"
        if env_arg:
            (state_dir / f"service.{region}.env").write_text(env_arg, encoding="utf-8")
    elif (
        args[:3] in (["run", "jobs", "create"], ["run", "jobs", "update"], ["run", "jobs", "deploy"])
        and state_dir is not None
        and len(args) >= 4
    ):
        env_arg = option_value(args, "--set-env-vars")
        if env_arg:
            (state_dir / f"job.{args[3]}.env").write_text(env_arg, encoding="utf-8")

    if http_log:
        print(f"HTTP-LOGGING-ON: gcloud {' '.join(args[:4])}", file=sys.stderr)
        if args[:3] == ["sql", "instances", "describe"] and proc.stdout:
            print(f"HTTP-LOGGING-ON body: {proc.stdout}", file=sys.stderr)
        elif args[:3] == ["run", "services", "describe"]:
            region = option_value(args, "--region") or "default"
            service_env = ""
            if state_dir is not None and (state_dir / f"service.{region}.env").is_file():
                service_env = (state_dir / f"service.{region}.env").read_text(encoding="utf-8")
            elif os.environ.get("POOL_FAKE_SERVICE_POOL_ENV"):
                service_env = os.environ["POOL_FAKE_SERVICE_POOL_ENV"]
            body = proc.stdout.strip()
            if service_env:
                body = f"{body} {service_env}".strip()
            if body:
                print(f"HTTP-LOGGING-ON body: {body}", file=sys.stderr)
        elif args[:3] == ["run", "jobs", "describe"]:
            job_env = ""
            if state_dir is not None and len(args) >= 4 and (state_dir / f"job.{args[3]}.env").is_file():
                job_env = (state_dir / f"job.{args[3]}.env").read_text(encoding="utf-8")
            elif os.environ.get("POOL_FAKE_JOB_ENV"):
                job_env = os.environ["POOL_FAKE_JOB_ENV"]
            if job_env:
                print(f"HTTP-LOGGING-ON body: {job_env}", file=sys.stderr)
        elif args[:2] == ["run", "deploy"] or args[:3] in (
            ["run", "jobs", "deploy"],
            ["run", "jobs", "create"],
            ["run", "jobs", "update"],
        ):
            env_arg = option_value(args, "--set-env-vars") or ""
            if env_arg:
                print(f"HTTP-LOGGING-ON body: {env_arg}", file=sys.stderr)

    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
"""


@pytest.fixture(scope="module")
def rollout_http_logging_harness(
    tmp_path_factory: pytest.TempPathFactory,
) -> DeployScriptHarness:
    harness = DeployScriptHarness(tmp_path_factory.mktemp("pool-rollout-http-log"))
    generic_dir = harness.bin / "generic"
    generic_dir.mkdir()
    (harness.bin / "gcloud").rename(generic_dir / "gcloud")
    wrapper = harness.bin / "gcloud"
    wrapper.write_text(_HTTP_LOGGING_GCLOUD_WRAPPER, encoding="utf-8")
    wrapper.chmod(0o755)
    return harness


def _assert_no_pool_values_leaked(text: str, workspace_ids: tuple[str, ...] = ()) -> None:
    assert SYNTHETIC_HOST not in text
    assert SYNTHETIC_DSN not in text
    assert SYNTHETIC_CA_PEM not in text
    for cert_line in _cert_lines(SYNTHETIC_CA_PEM):
        assert cert_line not in text
    for workspace_id in workspace_ids:
        assert workspace_id not in text


@pytest.mark.parametrize("log_http", ["true", "TRUE", "True", "1"])
def test_b4_fakes_emit_marker_and_pool_values_when_http_logging_is_on(
    pool_jobs_harness: DeployScriptHarness,
    rollout_http_logging_harness: DeployScriptHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_http: str,
) -> None:
    """Prove both fakes really emit the marker and response bodies when CLOUDSDK_CORE_LOG_HTTP is on."""
    state_dir = tmp_path / "state"
    _seed_fake_state(state_dir, existing_jobs=(SCHEMA_JOB,))
    doc_file = _write_instance_doc_file(tmp_path, None)
    pool_env = f"^|^TR_AUCTION_DATABASE_URL={SYNTHETIC_DSN}|TR_AUCTION_ALLOWED_WORKSPACES=ws-alpha"

    probe = pool_jobs_harness.write_script(
        "scripts/deploy/_test_http_log_probe.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "gcloud --project quill-cloud-proxy sql instances describe exchange-pg --format=json >/dev/null\n"
        f"gcloud --project quill-cloud-proxy run jobs describe {SCHEMA_JOB} --region us-central1 >/dev/null\n"
        f"gcloud --project quill-cloud-proxy run jobs update {SCHEMA_JOB} --region us-central1 --set-env-vars \"$TEST_POOL_ENV\" >/dev/null\n"
        "gcloud --project quill-cloud-proxy run deploy trusted-router --region us-central1 --set-env-vars \"$TEST_POOL_ENV\" >/dev/null\n",
    )
    run = pool_jobs_harness.run(
        probe,
        extra_env={
            "CLOUDSDK_CORE_LOG_HTTP": log_http,
            "POOL_FAKE_STATE_DIR": str(state_dir),
            "POOL_FAKE_SQL_DOC_FILE": str(doc_file),
            "POOL_FAKE_JOB_ENV": pool_env,
            "TEST_POOL_ENV": pool_env,
        },
    )
    assert run.returncode == 0, summarise(run)
    assert "HTTP-LOGGING-ON" in run.stderr
    assert SYNTHETIC_HOST in run.stderr
    assert SYNTHETIC_DSN in run.stderr
    assert "ws-alpha" in run.stderr

    _with_rollout_sql_fixture(monkeypatch)
    rollout_probe = rollout_http_logging_harness.write_script(
        "scripts/deploy/_test_rollout_http_log_probe.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "gcloud --project quill-cloud-proxy run services describe trusted-router --region us-central1 --format=json >/dev/null\n"
        "gcloud --project quill-cloud-proxy run deploy trusted-router --region us-central1 --set-env-vars \"$TEST_POOL_ENV\" >/dev/null\n",
    )
    rollout_run = rollout_http_logging_harness.run(
        rollout_probe,
        extra_env={
            "CLOUDSDK_CORE_LOG_HTTP": log_http,
            "POOL_FAKE_STATE_DIR": str(tmp_path / "rollout-state"),
            "POOL_FAKE_SERVICE_POOL_ENV": pool_env,
            "TEST_POOL_ENV": pool_env,
        },
    )
    assert rollout_run.returncode == 0, summarise(rollout_run)
    assert "HTTP-LOGGING-ON" in rollout_run.stderr
    assert SYNTHETIC_DSN in rollout_run.stderr
    assert "ws-alpha" in rollout_run.stderr


@pytest.mark.parametrize("log_http", ["true", "TRUE", "1"])
def test_b4a_preflight_and_jobs_armed_disable_gcloud_http_logging(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    log_http: str,
) -> None:
    for label, mode, allow_list in (
        ("preflight-dark", "dark", None),
        ("preflight-live", "1", "ws-alpha,ws-beta"),
    ):
        case_dir = tmp_path / label
        case_dir.mkdir()
        env_log = case_dir / "env.log"
        run = _run_pool_preflight(
            pool_jobs_harness,
            case_dir,
            mode=mode,
            allow_list=allow_list,
            log_http=log_http,
            env_log_file=env_log,
        )
        assert run.returncode == 0, summarise(run)
        combined = run.stdout + run.stderr
        assert "HTTP-LOGGING-ON" not in combined, combined
        _assert_no_pool_values_leaked(combined, ("ws-alpha", "ws-beta"))
        entries = _read_env_log(env_log)
        assert len(entries) == 2, entries
        assert all(value == "false" for value, _ in entries), entries

    seeded_job_env = (
        f"^|^TR_AUCTION_DATABASE_URL={SYNTHETIC_DSN}"
        f"|TR_AUCTION_DATABASE_CA_PEM={SYNTHETIC_CA_PEM}"
    )
    for label, mode, existing in (
        ("jobs-dark-create", "dark", ()),
        ("jobs-live-update", "1", (SCHEMA_JOB, ROUND_JOB)),
    ):
        case_dir = tmp_path / label
        case_dir.mkdir()
        env_log = case_dir / "env.log"
        run, _ = _run_pool_jobs(
            pool_jobs_harness,
            case_dir,
            mode=mode,
            existing_jobs=existing,
            scheduler_state="PAUSED" if existing else None,
            scheduler_cadence=REAL_CADENCE if existing else None,
            log_http=log_http,
            env_log_file=env_log,
            seeded_job_env=seeded_job_env,
        )
        assert run.returncode == 0, summarise(run)
        combined = run.stdout + run.stderr
        assert "HTTP-LOGGING-ON" not in combined, combined
        _assert_no_pool_values_leaked(combined)
        entries = _read_env_log(env_log)
        assert entries, summarise(run)
        assert sum(1 for _, cmd in entries if cmd[:3] == ["gcloud", "secrets", "list"]) == 1, entries
        assert all(value == "false" for value, _ in entries), entries


@pytest.mark.parametrize(
    ("mode", "allow_list"),
    [("dark", None), ("1", "ws-alpha,ws-beta")],
    ids=["dark", "live-list"],
)
def test_b4a_rollout_armed_disables_gcloud_http_logging_after_pool_block(
    rollout_http_logging_harness: DeployScriptHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    allow_list: str | None,
) -> None:
    """In rollout.sh, exactly one gcloud call precedes the Pool block: projects describe from _lib.sh."""
    _with_rollout_sql_fixture(monkeypatch)
    env_log = tmp_path / "env.log"
    state_dir = tmp_path / "state"
    seeded_service_env = (
        f"^|^TR_AUCTION_DATABASE_URL={SYNTHETIC_DSN}"
        f"|TR_AUCTION_DATABASE_CA_PEM={SYNTHETIC_CA_PEM}"
        "|TR_AUCTION_ALLOWED_WORKSPACES=ws-alpha,ws-beta"
    )
    extra_env = {
        "TR_DEPLOY_TARGET_REGIONS": "us-central1,us-east4",
        "TR_POOL_DEPLOY": mode,
        "CLOUDSDK_CORE_LOG_HTTP": "true",
        "POOL_FAKE_ENV_LOG": str(env_log),
        "POOL_FAKE_STATE_DIR": str(state_dir),
        "POOL_FAKE_SERVICE_POOL_ENV": seeded_service_env,
    }
    if allow_list is not None:
        extra_env["TR_AUCTION_ALLOWED_WORKSPACES"] = allow_list

    run = rollout_http_logging_harness.run(ROLLOUT_SCRIPT, extra_env=extra_env)
    assert run.returncode == 0, summarise(run)

    entries = _read_env_log(env_log)
    assert len(entries) >= 2, entries
    # The sole gcloud call before rollout.sh's Pool block is `projects describe`
    # executed when rollout.sh sources scripts/deploy/_lib.sh.
    pre_pool_value, pre_pool_cmd = entries[0]
    assert pre_pool_cmd[:3] == ["gcloud", "projects", "describe"], entries[0]
    assert pre_pool_value == "true"

    # The Pool block begins with `sql instances describe` and every call from
    # that point through deploy, ingress read-back, and warm runs with
    # CLOUDSDK_CORE_LOG_HTTP=false.
    post_pool_entries = entries[1:]
    assert post_pool_entries[0][1][:4] == ["gcloud", "sql", "instances", "describe"], post_pool_entries[0]
    assert all(value == "false" for value, _ in post_pool_entries), post_pool_entries

    combined = run.stdout + run.stderr
    marker_lines = [line for line in combined.splitlines() if "HTTP-LOGGING-ON" in line]
    assert len(marker_lines) == 1, marker_lines
    assert "projects describe" in marker_lines[0], marker_lines
    _assert_no_pool_values_leaked(combined, ("ws-alpha", "ws-beta"))


def test_b4b_off_scripts_leave_gcloud_http_logging_untouched(
    pool_jobs_harness: DeployScriptHarness,
    rollout_http_logging_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    # pool_preflight.sh and pool_jobs.sh make zero cloud calls when Pool is off.
    for label, mode in (("unset", None), ("zero", "0")):
        pre_dir = tmp_path / f"preflight-{label}"
        pre_dir.mkdir()
        pre_env_log = pre_dir / "env.log"
        pre_run = _run_pool_preflight(
            pool_jobs_harness,
            pre_dir,
            mode=mode,
            log_http="true",
            env_log_file=pre_env_log,
        )
        assert pre_run.returncode == 0, summarise(pre_run)
        assert pre_run.calls == []
        assert _read_env_log(pre_env_log) == []
        assert "HTTP-LOGGING-ON" not in pre_run.stdout + pre_run.stderr

        jobs_dir = tmp_path / f"jobs-{label}"
        jobs_dir.mkdir()
        jobs_env_log = jobs_dir / "env.log"
        jobs_run, _ = _run_pool_jobs(
            pool_jobs_harness,
            jobs_dir,
            mode=mode,
            log_http="true",
            env_log_file=jobs_env_log,
        )
        assert jobs_run.returncode == 0, summarise(jobs_run)
        assert jobs_run.calls == []
        assert _read_env_log(jobs_env_log) == []
        assert "HTTP-LOGGING-ON" not in jobs_run.stdout + jobs_run.stderr

    # Baseline rollout.sh run with Pool unset and CLOUDSDK_CORE_LOG_HTTP unset.
    base_env = {"TR_DEPLOY_TARGET_REGIONS": "us-central1,us-east4"}
    base_env_log = tmp_path / "rollout-base-env.log"
    base_run = rollout_http_logging_harness.run(
        ROLLOUT_SCRIPT,
        extra_env={**base_env, "POOL_FAKE_ENV_LOG": str(base_env_log)},
    )
    assert base_run.returncode == 0, summarise(base_run)
    assert "HTTP-LOGGING-ON" not in base_run.stdout + base_run.stderr
    assert all(value == "UNSET" for value, _ in _read_env_log(base_env_log))

    # With Pool off (unset and 0) and CLOUDSDK_CORE_LOG_HTTP=true, rollout.sh
    # passes CLOUDSDK_CORE_LOG_HTTP=true untouched to every gcloud call (both
    # before and after the Pool block). Note: scripts/deploy/_active_revision.sh
    # merges `2>&1` on `run services describe --format=json` before json.load(),
    # so any gcloud stderr (including HTTP logging) stops rollout.sh at
    # active_revision_json on the off path just as it would without Pool.
    def _strip_tmp(call: list[str]) -> list[str]:
        return [re.sub(r"/run-\d+/tmp/tr-[^/]+/", "/run-N/tmp/tr-TMP/", arg) for arg in call]

    http_runs: list[tuple[HarnessRun, list[tuple[str, list[str]]]]] = []
    for label, extra_mode in (("unset", {}), ("zero", {"TR_POOL_DEPLOY": "0"})):
        env_log = tmp_path / f"rollout-http-{label}.log"
        run = rollout_http_logging_harness.run(
            ROLLOUT_SCRIPT,
            extra_env={
                **base_env,
                **extra_mode,
                "CLOUDSDK_CORE_LOG_HTTP": "true",
                "POOL_FAKE_ENV_LOG": str(env_log),
            },
        )
        entries = [(val, _strip_tmp(cmd)) for val, cmd in _read_env_log(env_log)]
        assert entries, summarise(run)
        assert all(value == "true" for value, _ in entries), entries
        assert any(cmd[:3] == ["gcloud", "secrets", "list"] for _, cmd in entries), entries
        marker_lines = [line for line in run.stderr.splitlines() if "HTTP-LOGGING-ON" in line]
        assert any("projects describe" in line for line in marker_lines), marker_lines
        assert any("secrets list" in line for line in marker_lines), marker_lines
        assert any("spanner databases execute-sql" in line for line in marker_lines), marker_lines
        norm_http_calls = [_strip_tmp(call) for call in run.calls]
        norm_base_prefix = [_strip_tmp(call) for call in base_run.calls[: len(run.calls)]]
        assert norm_http_calls == norm_base_prefix
        http_runs.append((run, entries))

    assert http_runs[0][0].returncode == http_runs[1][0].returncode
    assert [_strip_tmp(c) for c in http_runs[0][0].calls] == [_strip_tmp(c) for c in http_runs[1][0].calls]
    assert http_runs[0][1] == http_runs[1][1]

    # Across a complete exit-0 off-path rollout (with a non-truthy caller value
    # that does not emit stderr into _active_revision.sh's `2>&1`), the variable
    # still reaches every gcloud call untouched and recorded calls are identical
    # to the run without the variable.
    for label, extra_mode in (("unset", {}), ("zero", {"TR_POOL_DEPLOY": "0"})):
        env_log = tmp_path / f"rollout-passthrough-{label}.log"
        run = rollout_http_logging_harness.run(
            ROLLOUT_SCRIPT,
            extra_env={
                **base_env,
                **extra_mode,
                "CLOUDSDK_CORE_LOG_HTTP": "caller-preserved",
                "POOL_FAKE_ENV_LOG": str(env_log),
            },
        )
        assert run.returncode == 0, summarise(run)
        entries = _read_env_log(env_log)
        assert entries, summarise(run)
        assert all(value == "caller-preserved" for value, _ in entries), entries
        assert _normalize_rollout_calls(run.calls) == _normalize_rollout_calls(base_run.calls)


@pytest.mark.parametrize(
    ("initial_http", "pool_mode"),
    [
        (None, None),
        ("true", None),
        ("true", "dark"),
        ("1", "1"),
        ("false", "0"),
    ],
    ids=["unset-unset", "true-unset", "true-dark", "one-live", "false-zero"],
)
def test_b4c_sourcing_pool_settings_alone_does_not_change_http_logging(
    rollout_harness: DeployScriptHarness,
    initial_http: str | None,
    pool_mode: str | None,
) -> None:
    script = rollout_harness.write_script(
        "scripts/deploy/_test_source_pool_settings_http.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pool_settings.sh"\n'
        'if [ "${CLOUDSDK_CORE_LOG_HTTP+set}" = "set" ]; then\n'
        '  printf "SET:%s\\n" "$CLOUDSDK_CORE_LOG_HTTP"\n'
        "else\n"
        '  printf "UNSET\\n"\n'
        "fi\n",
    )
    extra_env: dict[str, str] = {}
    if initial_http is not None:
        extra_env["CLOUDSDK_CORE_LOG_HTTP"] = initial_http
    if pool_mode is not None:
        extra_env["TR_POOL_DEPLOY"] = pool_mode
    run = rollout_harness.run(script, extra_env=extra_env or None)
    assert run.returncode == 0, summarise(run)
    assert run.calls == []
    assert run.stderr == ""
    expected = "UNSET\n" if initial_http is None else f"SET:{initial_http}\n"
    assert run.stdout == expected

    # Calling the helper prints nothing and exports CLOUDSDK_CORE_LOG_HTTP=false
    # for child processes.
    helper_script = rollout_harness.write_script(
        "scripts/deploy/_test_disable_http_helper.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pool_settings.sh"\n'
        'helper_out="$(pool_disable_gcloud_http_logging 2>&1)"\n'
        '[ -z "$helper_out" ] || { printf "UNEXPECTED_OUTPUT:%s\\n" "$helper_out" >&2; exit 1; }\n'
        "pool_disable_gcloud_http_logging\n"
        'python3 -c \'import os; print(os.environ.get("CLOUDSDK_CORE_LOG_HTTP", "UNSET"))\'\n',
    )
    helper_run = rollout_harness.run(
        helper_script,
        extra_env={"CLOUDSDK_CORE_LOG_HTTP": "true"},
    )
    assert helper_run.returncode == 0, summarise(helper_run)
    assert helper_run.calls == []
    assert helper_run.stderr == ""
    assert helper_run.stdout == "false\n"


# -- E1-E5: round job e-mail sender settings and Secret Manager bindings -----------


def _extract_literal_email_env_map(script_path: Path) -> dict[str, str]:
    """Parse literal `"TR_AWS_REGION=..."` and `"TR_SES_...=..."` lines from a deploy script."""
    result: dict[str, str] = {}
    literal_pattern = re.compile(
        r'^\s*"(TR_AWS_REGION|TR_SES_[A-Z0-9_]+)=([^"$`\\]*)"\s*(?:#.*)?$'
    )
    any_assign_pattern = re.compile(r"\b(?:TR_AWS_REGION|TR_SES_[A-Z0-9_]+)=")
    for line in script_path.read_text(encoding="utf-8").splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        match = literal_pattern.match(line)
        if match is not None:
            name, value = match.group(1), match.group(2)
            assert name not in result, f"duplicate {name} in {script_path}"
            result[name] = value
            continue
        code_part = stripped.split("#", 1)[0]
        assert not any_assign_pattern.search(code_part), (
            f"unparsed email env line in {script_path}: {line!r}"
        )
    return result


@pytest.mark.parametrize("mode", ["dark", "1"])
@pytest.mark.parametrize("existing", [False, True], ids=["create", "update"])
def test_e_round_job_email_secrets_bound_for_round_only_across_modes_and_mutations(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    mode: str,
    existing: bool,
) -> None:
    run, _ = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode=mode,
        existing_jobs=(SCHEMA_JOB, ROUND_JOB) if existing else (),
        scheduler_state="PAUSED" if existing else None,
        scheduler_cadence=REAL_CADENCE if existing else None,
    )
    assert run.returncode == 0, summarise(run)

    (secrets_call,) = _gcloud_calls(run, "secrets", "list")
    assert _flag_value(secrets_call, "--format") == "value(name)"
    (sql_call,) = _gcloud_calls(run, "sql", "instances", "describe")
    first_job_call = _gcloud_calls(run, "run", "jobs")[0]
    assert run.calls.index(sql_call) < run.calls.index(secrets_call) < run.calls.index(first_job_call)

    mutation = "update" if existing else "create"
    other_mutation = "create" if existing else "update"
    (schema_call,) = _gcloud_calls(run, "run", "jobs", mutation, SCHEMA_JOB)
    (round_call,) = _gcloud_calls(run, "run", "jobs", mutation, ROUND_JOB)
    assert not _gcloud_calls(run, "run", "jobs", other_mutation)

    assert _flag_value(schema_call, "--set-secrets") == SCHEMA_SECRETS
    assert _flag_value(round_call, "--set-secrets") == ROUND_ALL_SECRETS

    schema_env = _parse_set_env_vars(schema_call)
    assert not any(key.startswith(("TR_AWS_", "TR_SES_")) for key in schema_env), schema_env
    assert "e-mail" not in run.stderr.lower()


def test_e_round_job_email_env_matches_rollout_verbatim_and_preserves_spaces(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    rollout_email_env = _extract_literal_email_env_map(ROOT / ROLLOUT_SCRIPT)
    pool_jobs_email_env = _extract_literal_email_env_map(ROOT / POOL_SETTINGS_SCRIPT)

    assert rollout_email_env, "expected non-empty email env map in rollout.sh"
    assert pool_jobs_email_env == rollout_email_env
    assert pool_jobs_email_env == EXPECTED_ROUND_EMAIL_ENV
    assert pool_jobs_email_env["TR_SES_ALERT_FROM_NAME"] == "TrustedRouter Alerts"
    assert " " in pool_jobs_email_env["TR_SES_ALERT_FROM_NAME"]

    run, _ = _run_pool_jobs(pool_jobs_harness, tmp_path, mode="dark")
    assert run.returncode == 0, summarise(run)

    (schema_create,) = _gcloud_calls(run, "run", "jobs", "create", SCHEMA_JOB)
    (round_create,) = _gcloud_calls(run, "run", "jobs", "create", ROUND_JOB)

    raw_round_env = _unescape_harness_arg(_flag_value(round_create, "--set-env-vars"))
    assert raw_round_env.startswith("^|^"), raw_round_env
    round_entries = raw_round_env.removeprefix("^|^").split("|")
    for name, value in rollout_email_env.items():
        assert f"{name}={value}" in round_entries, (name, value, round_entries)
    assert "TR_SES_ALERT_FROM_NAME=TrustedRouter Alerts" in round_entries

    round_env = _parse_set_env_vars(round_create)
    round_email_subset = {
        key: value
        for key, value in round_env.items()
        if key == "TR_AWS_REGION" or key.startswith("TR_SES_")
    }
    assert round_email_subset == rollout_email_env

    schema_env = _parse_set_env_vars(schema_create)
    assert not any(key.startswith(("TR_AWS_", "TR_SES_")) for key in schema_env), schema_env


@pytest.mark.parametrize(
    ("secrets_inventory", "expected_round_secrets", "expected_absent", "expected_present", "existing"),
    [
        (
            ("trustedrouter-sentry-dsn", AWS_SECRET_KEY_SECRET),
            f"{SCHEMA_SECRETS},TR_AWS_SECRET_ACCESS_KEY={AWS_SECRET_KEY_SECRET}:latest",
            (AWS_ACCESS_KEY_SECRET,),
            (AWS_SECRET_KEY_SECRET,),
            False,
        ),
        (
            ("trustedrouter-sentry-dsn", AWS_ACCESS_KEY_SECRET),
            f"{SCHEMA_SECRETS},TR_AWS_ACCESS_KEY_ID={AWS_ACCESS_KEY_SECRET}:latest",
            (AWS_SECRET_KEY_SECRET,),
            (AWS_ACCESS_KEY_SECRET,),
            False,
        ),
        (
            ("trustedrouter-sentry-dsn",),
            SCHEMA_SECRETS,
            (AWS_ACCESS_KEY_SECRET, AWS_SECRET_KEY_SECRET),
            (),
            False,
        ),
        (
            (),
            SCHEMA_SECRETS,
            (AWS_ACCESS_KEY_SECRET, AWS_SECRET_KEY_SECRET),
            (),
            False,
        ),
        (
            (
                "trustedrouter-sentry-dsn",
                f"{AWS_ACCESS_KEY_SECRET}-old",
                f"prefix-{AWS_ACCESS_KEY_SECRET}",
                f"{AWS_SECRET_KEY_SECRET}-old",
                f"prefix-{AWS_SECRET_KEY_SECRET}",
            ),
            SCHEMA_SECRETS,
            (AWS_ACCESS_KEY_SECRET, AWS_SECRET_KEY_SECRET),
            (),
            False,
        ),
        (
            ("trustedrouter-sentry-dsn", AWS_ACCESS_KEY_SECRET),
            f"{SCHEMA_SECRETS},TR_AWS_ACCESS_KEY_ID={AWS_ACCESS_KEY_SECRET}:latest",
            (AWS_SECRET_KEY_SECRET,),
            (AWS_ACCESS_KEY_SECRET,),
            True,
        ),
    ],
    ids=[
        "missing-access-key",
        "missing-secret-key",
        "missing-both",
        "empty-inventory",
        "prefix-and-suffix-lookalikes",
        "update-drops-removed-secret",
    ],
)
def test_e_absent_or_lookalike_email_secrets_bind_only_exact_matches_and_log_once(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    secrets_inventory: tuple[str, ...],
    expected_round_secrets: str,
    expected_absent: tuple[str, ...],
    expected_present: tuple[str, ...],
    existing: bool,
) -> None:
    run, _ = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB) if existing else (),
        scheduler_state="PAUSED" if existing else None,
        scheduler_cadence=REAL_CADENCE if existing else None,
        secrets_list=secrets_inventory,
    )
    assert run.returncode == 0, summarise(run)

    mutation = "update" if existing else "create"
    (schema_call,) = _gcloud_calls(run, "run", "jobs", mutation, SCHEMA_JOB)
    (round_call,) = _gcloud_calls(run, "run", "jobs", mutation, ROUND_JOB)
    assert _flag_value(schema_call, "--set-secrets") == SCHEMA_SECRETS
    assert _flag_value(round_call, "--set-secrets") == expected_round_secrets

    assert not any(
        line.startswith(("ERROR:", "WARNING:", "CRITICAL:"))
        for line in run.stderr.splitlines()
    ), run.stderr
    email_log_lines = [
        line for line in run.stderr.splitlines() if "e-mail" in line.lower()
    ]
    assert len(email_log_lines) == 1, run.stderr
    log_line = email_log_lines[0]
    assert re.match(r"^\[\d{2}:\d{2}:\d{2}\] ", log_line), log_line
    assert "will not be able to send e-mail" in log_line
    for secret_name in expected_absent:
        assert secret_name in log_line
    for secret_name in expected_present:
        assert secret_name not in log_line


@pytest.mark.parametrize("mode", ["dark", "1"])
def test_e_secrets_list_failure_exits_before_any_mutation_without_leaking_output(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    mode: str,
) -> None:
    run, _ = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode=mode,
        secrets_list_fail=True,
    )
    assert run.returncode == 1
    _assert_only_reads_before_refusal(run, image_checks=1, sql_reads=1, secret_lists=1)
    assert not _gcloud_calls(run, "run", "jobs")
    assert not _gcloud_calls(run, "scheduler", "jobs")

    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert len(error_lines) == 1, run.stderr
    assert "Nothing was changed" in error_lines[0]
    assert "secret" in error_lines[0].lower() and "list" in error_lines[0].lower()

    combined = run.stdout + run.stderr
    assert "FAKE-SECRETS-LIST-STDOUT-SENTINEL" not in combined
    assert "FAKE-SECRETS-LIST-STDERR-SENTINEL" not in combined
    assert "PERMISSION_DENIED" not in combined
    _assert_no_pool_values_leaked(combined)


@pytest.mark.parametrize("mode", [None, "", "0"], ids=["unset", "empty", "zero"])
def test_e_off_modes_issue_no_secrets_list_call(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    mode: str | None,
) -> None:
    run, _ = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode=mode,
        secrets_list_fail=True,
    )
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    assert not _gcloud_calls(run, "secrets", "list")
    assert run.stdout == ""


# -- C1-C6: scheduler describe error classification and unconfirmed create ---------

# What a failed first describe can print. The PERMISSION_DENIED text is what
# gcloud 591.0.0 printed for a principal without cloudscheduler.jobs.get: it
# contains "may not exist" and does not contain NOT_FOUND, so it must be read
# as "could not read", never as "absent". The UNAVAILABLE text stands for any
# other failure. The text for a schedule that does not exist, also as gcloud
# 591.0.0 printed it, is what the fake prints for a missing job. Each text
# here has a sentinel appended, so that c4 proves gcloud's stderr is never
# printed.
GCLOUD_SCHEDULER_DESCRIBE_UNAVAILABLE_STDERR = (
    "ERROR: (gcloud.scheduler.jobs.describe) UNAVAILABLE: "
    "The service is currently unavailable. FAKE-DESCRIBE-STDERR-SENTINEL"
)
GCLOUD_SCHEDULER_DESCRIBE_PERMISSION_DENIED_STDERR = (
    "ERROR: (gcloud.scheduler.jobs.describe) PERMISSION_DENIED: "
    'The principal (user or service account) lacks IAM permission "cloudscheduler.jobs.get" '
    f'for the resource "projects/{SYNTHETIC_PROJECT}/locations/us-central1/jobs/{ROUND_SCHEDULE}" '
    "(or the resource may not exist). FAKE-DESCRIBE-STDERR-SENTINEL"
)


# What the fake prints for a failed create. The script shows it, as it shows gcloud's
# text for a failed pause or update: it is the reason for the failure.
FAKE_CREATE_FAILURE_STDERR = (
    "ERROR: (gcloud.scheduler.jobs.create.http) DEADLINE_EXCEEDED: FAKE-CREATE-STDERR-SENTINEL"
)


def _script_error_lines_after_failed_create(run: HarnessRun) -> list[str]:
    """gcloud's line for the failed create comes first; the script adds exactly one."""
    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert error_lines[:1] == [FAKE_CREATE_FAILURE_STDERR], run.stderr
    assert len(error_lines) == 2, run.stderr
    assert error_lines[1].startswith("ERROR: the creation of Cloud Scheduler job "), run.stderr
    return error_lines[1:]


def test_c1_create_failing_after_apply_pauses_and_reports_paused(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    expected_describe = (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs describe "
        f"{ROUND_SCHEDULE} --location=us-central1 --format='value(state,schedule)'"
    )
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        create_fail="after-apply",
    )
    assert run.returncode == 1
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == ["describe", "create", "pause", "describe"]
    assert _read_fake_scheduler(state_dir) == ("PAUSED", PLACEHOLDER_CADENCE)
    error_lines = _script_error_lines_after_failed_create(run)
    assert "was not confirmed" in error_lines[0]
    assert (
        f"It may have been ENABLED at the placeholder cadence ({PLACEHOLDER_CADENCE})"
        in error_lines[0]
    )
    assert "a pause was attempted and confirmed" in error_lines[0]
    assert "PAUSED" in error_lines[0]
    assert "The next release finishes the creation" in error_lines[0]
    assert expected_describe in error_lines[0]
    assert not any(REAL_CADENCE in arg for call in run.calls for arg in call)
    assert not _gcloud_calls(run, "scheduler", "jobs", "update")
    _assert_no_forbidden_scheduler_actions(run)


def test_c2_create_failing_after_apply_and_pause_failing_reports_unconfirmed(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    expected_describe = (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs describe "
        f"{ROUND_SCHEDULE} --location=us-central1 --format='value(state,schedule)'"
    )
    expected_pause = (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs pause "
        f"{ROUND_SCHEDULE} --location=us-central1"
    )
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        create_fail="after-apply",
        pause_fail_on="all",
    )
    assert run.returncode == 1
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == [
        "describe",
        "create",
        "pause",
        "describe",
        "describe",
        "describe",
    ]
    assert _read_fake_scheduler(state_dir) == ("ENABLED", PLACEHOLDER_CADENCE)
    error_lines = _script_error_lines_after_failed_create(run)
    assert "was not confirmed" in error_lines[0]
    assert (
        f"The schedule may exist ENABLED at the placeholder cadence ({PLACEHOLDER_CADENCE})"
        in error_lines[0]
    )
    assert "a pause was attempted and NOT confirmed" in error_lines[0]
    assert expected_describe in error_lines[0]
    assert expected_pause in error_lines[0]
    assert "The next release finishes the creation" not in error_lines[0]
    assert not any(REAL_CADENCE in arg for call in run.calls for arg in call)
    assert not _gcloud_calls(run, "scheduler", "jobs", "update")
    _assert_no_forbidden_scheduler_actions(run)


def test_c3_create_failing_before_apply_attempts_pause_and_reports_unconfirmed(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    expected_describe = (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs describe "
        f"{ROUND_SCHEDULE} --location=us-central1 --format='value(state,schedule)'"
    )
    expected_pause = (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs pause "
        f"{ROUND_SCHEDULE} --location=us-central1"
    )
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        create_fail="before-apply",
    )
    assert run.returncode == 1
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == [
        "describe",
        "create",
        "pause",
        "describe",
        "describe",
        "describe",
    ]
    assert _read_fake_scheduler(state_dir) == (None, None)
    error_lines = _script_error_lines_after_failed_create(run)
    assert "was not confirmed" in error_lines[0]
    assert (
        f"The schedule may exist ENABLED at the placeholder cadence ({PLACEHOLDER_CADENCE})"
        in error_lines[0]
    )
    assert "a pause was attempted and NOT confirmed" in error_lines[0]
    assert "if no schedule exists, the next release creates it" in error_lines[0]
    assert expected_describe in error_lines[0]
    assert expected_pause in error_lines[0]
    assert "The next release finishes the creation" not in error_lines[0]
    assert not any(REAL_CADENCE in arg for call in run.calls for arg in call)
    assert not _gcloud_calls(run, "scheduler", "jobs", "update")
    _assert_no_forbidden_scheduler_actions(run)


@pytest.mark.parametrize(
    "describe_error",
    [
        GCLOUD_SCHEDULER_DESCRIBE_UNAVAILABLE_STDERR,
        GCLOUD_SCHEDULER_DESCRIBE_PERMISSION_DENIED_STDERR,
    ],
    ids=["unavailable", "permission-denied"],
)
@pytest.mark.parametrize(
    ("initial_state", "initial_cadence"),
    [
        (None, None),
        ("ENABLED", REAL_CADENCE),
        ("PAUSED", PLACEHOLDER_CADENCE),
    ],
    ids=["absent", "enabled-real", "paused-placeholder"],
)
def test_c4_first_describe_non_not_found_failure_exits_without_changing_schedule(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    describe_error: str,
    initial_state: str | None,
    initial_cadence: str | None,
) -> None:
    expected_describe = (
        f"gcloud --project {SYNTHETIC_PROJECT} scheduler jobs describe "
        f"{ROUND_SCHEDULE} --location=us-central1 --format='value(state,schedule)'"
    )
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB) if initial_state is not None else (),
        scheduler_state=initial_state,
        scheduler_cadence=initial_cadence,
        first_describe_error=describe_error,
    )
    assert run.returncode == 1
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == ["describe"]
    assert not _gcloud_calls(run, "scheduler", "jobs", "create")
    assert not _gcloud_calls(run, "scheduler", "jobs", "pause")
    assert not _gcloud_calls(run, "scheduler", "jobs", "update")
    _assert_no_forbidden_scheduler_actions(run)
    assert _read_fake_scheduler(state_dir) == (initial_state, initial_cadence)
    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert len(error_lines) == 1, run.stderr
    assert "Nothing about the schedule was changed" in error_lines[0]
    assert expected_describe in error_lines[0]
    combined = run.stdout + run.stderr
    assert "FAKE-DESCRIBE-STDERR-SENTINEL" not in combined
    assert "UNAVAILABLE" not in combined
    assert "PERMISSION_DENIED" not in combined


def test_c5_not_found_path_unchanged_and_does_not_print_not_found(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, state_dir = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
    )
    assert run.returncode == 0, summarise(run)
    sched_calls = _gcloud_calls(run, "scheduler", "jobs")
    assert [call[5] for call in sched_calls] == [
        "describe",
        "create",
        "pause",
        "describe",
        "update",
        "describe",
    ]
    assert _read_fake_scheduler(state_dir) == ("PAUSED", REAL_CADENCE)
    assert "NOT_FOUND" not in run.stdout + run.stderr
    _assert_no_forbidden_scheduler_actions(run)


@pytest.mark.parametrize(
    ("initial_state", "initial_cadence", "describe_error", "expected_rc"),
    [
        (None, None, None, 0),
        (None, None, GCLOUD_SCHEDULER_DESCRIBE_UNAVAILABLE_STDERR, 1),
        ("ENABLED", REAL_CADENCE, GCLOUD_SCHEDULER_DESCRIBE_PERMISSION_DENIED_STDERR, 1),
        ("PAUSED", REAL_CADENCE, None, 0),
    ],
    ids=["not-found", "c4-unavailable", "c4-permission-denied", "existing-paused"],
)
def test_c6_describe_stderr_temp_file_is_removed_on_every_path(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    initial_state: str | None,
    initial_cadence: str | None,
    describe_error: str | None,
    expected_rc: int,
) -> None:
    custom_tmpdir = tmp_path / "tmpdir"
    custom_tmpdir.mkdir()
    assert list(custom_tmpdir.iterdir()) == []
    run, _ = _run_pool_jobs(
        pool_jobs_harness,
        tmp_path,
        mode="dark",
        existing_jobs=(SCHEMA_JOB, ROUND_JOB) if initial_state is not None else (),
        scheduler_state=initial_state,
        scheduler_cadence=initial_cadence,
        first_describe_error=describe_error,
        tmpdir=custom_tmpdir,
    )
    assert run.returncode == expected_rc, summarise(run)
    assert list(custom_tmpdir.iterdir()) == []


# -- T16b: the certificate value through the application's validator ---------------


def _rewrap_pem(pem: str, width: int) -> str:
    lines = pem.strip().splitlines()
    body = "".join(lines[1:-1])
    wrapped = "\n".join(body[i : i + width] for i in range(0, len(body), width))
    return f"{lines[0]}\n{wrapped}\n{lines[-1]}"


def _pem_ders(pem: str) -> list[bytes]:
    return [
        base64.b64decode("".join(body.split()))
        for body in re.findall(
            r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", pem, flags=re.DOTALL
        )
    ]


@pytest.mark.parametrize("width", [64, 48, 76], ids=["canonical", "wrapped-at-48", "wrapped-at-76"])
def test_t16_release_ca_value_round_trips_through_the_app_validator(width: int) -> None:
    """The release passes pool_database.py's output as TR_AUCTION_DATABASE_CA_PEM.

    The application's validator returns the canonical PEM of what it accepted, which
    need not be the text it was given. Whatever wrapping the instance reports, the value
    the release passes must be accepted, must come back as the same certificates in the
    same order, and what comes back must validate to itself.
    """
    raw = f"{_rewrap_pem(TEST_CA_PEM_1, width)}\n{_rewrap_pem(TEST_CA_PEM_2, width)}"
    parsed = pool_database.resolve_ca_pem(_make_instance_doc(ca_pem=raw))
    validated = validate_auction_ca_pem(parsed)
    expected_ders = _pem_ders(f"{TEST_CA_PEM_1}\n{TEST_CA_PEM_2}")
    assert len(expected_ders) == 2
    assert _pem_ders(parsed) == expected_ders
    assert _pem_ders(validated) == expected_ders
    assert validate_auction_ca_pem(validated) == validated

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="worker",
        service_surface="control",
        auction_enabled=False,
        auction_database_url=f"postgresql://{SYNTHETIC_CONTROL_LOGIN}@10.0.0.9:5432/exchange?sslmode=verify-ca",
        auction_database_auth="gcp-iam",
        auction_database_ca_pem=parsed,
    )
    assert settings.auction_database_ca_pem == validated


# -- T21: the first-run round under the outbox override ----------------------------


class _RoundReportStub:
    has_errors = False
    all_failed = False
    fence = None

    def as_dict(self) -> dict[str, Any]:
        return {"book_id": "0123456789ab", "error_count": 0}


class _RoundServiceStub:
    def tick(self, *, budget_seconds: float, clock: Any) -> _RoundReportStub:
        _ = (budget_seconds, clock)
        return _RoundReportStub()

    def close(self) -> None:
        return None


def _pool_runbook_section() -> str:
    lines = RUNBOOK_PATH.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if '<a id="pool"></a>' in line)
    end = next(
        (i for i, line in enumerate(lines) if i > start and line.startswith("## ")),
        len(lines),
    )
    return "\n".join(lines[start:end])


def test_t21_round_job_as_deployed_without_the_outbox_logs_heartbeat_failed_and_succeeds(
    pool_jobs_harness: DeployScriptHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hold the runbook's sentence about the first-run round check to the code.

    That check executes the round job once with
    TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED=false. This test takes the environment the
    release gives the round job, applies that override, loads the settings from it, and
    runs the job's entry function with its own store factory. Only the cloud clients are
    stubbed (the way tests/test_storage_gcp.py stubs them) and the exchange. The
    production store is then built without an outbox, its heartbeat write raises, and
    the job logs `auction_tick.heartbeat_failed` at ERROR and keeps exit status 0.
    """
    from google.cloud import spanner, spanner_v1
    from google.cloud.spanner_v1 import database as spanner_database

    from trusted_router.storage import _STORE_PROXY, configure_store
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.synthetic import fleet
    from trusted_router.token_auction import tick_cli

    run, _ = _run_pool_jobs(pool_jobs_harness, tmp_path, mode="1")
    assert run.returncode == 0, summarise(run)
    (round_create,) = _gcloud_calls(run, "run", "jobs", "create", ROUND_JOB)
    env = _parse_set_env_vars(round_create)
    assert env["TR_STORAGE_BACKEND"] == "spanner-clickhouse"
    assert env["TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED"] == "true"
    # The runbook's command: --update-env-vars replaces this one value for one execution.
    env["TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED"] = "false"

    class _FakeSpannerClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def instance(self, _instance_id: str) -> _FakeSpannerClient:
            return self

    class _FakePool:
        def __init__(self, *, size: int) -> None:
            self.size = size

        def bind(self, _database: object) -> None:
            pass

    built: list[Any] = []

    def service_factory(_settings: Settings, *, store: Any) -> _RoundServiceStub:
        built.append(store)
        return _RoundServiceStub()

    original_store = _STORE_PROXY.target
    fleet.reset_for_tests()
    try:
        with monkeypatch.context() as isolated:
            for key in list(os.environ):
                if key.startswith("TR_"):
                    isolated.delenv(key)
            for key, value in env.items():
                isolated.setenv(key, value)
            isolated.setenv("TR_SENTRY_DSN", "https://key@example.invalid/1")
            isolated.delenv("GCP_SERVICE_ACCOUNT_KEY_JSON", raising=False)
            isolated.setattr(tick_cli, "init_sentry", lambda _settings: None)
            isolated.setattr(
                "trusted_router.storage_gcp.configure_spanner_rpc_deadlines",
                lambda _database: None,
            )
            isolated.setattr(spanner, "Client", _FakeSpannerClient)
            isolated.setattr(spanner_v1, "FixedSizePool", _FakePool)
            isolated.setattr(spanner_database, "Database", lambda *_args, **_kwargs: object())
            settings = Settings(_env_file=None)  # type: ignore[call-arg]
            assert settings.operational_analytics_outbox_enabled is False
            assert settings.operational_analytics_sink == "outbox"
            with caplog.at_level(logging.INFO):
                rc = tick_cli.main(
                    ["--no-align"], settings=settings, service_factory=service_factory
                )
    finally:
        fleet.reset_for_tests()
        configure_store(original_store)

    # The store the job built for itself is the production one, without an outbox.
    (store,) = built
    assert isinstance(store, SpannerStore)
    assert store._operational_analytics_outbox is None

    messages = [record.getMessage() for record in caplog.records]
    assert rc == 0, messages
    assert any(message.startswith("auction_tick.report ") for message in messages), messages
    failed = [
        record
        for record in caplog.records
        if record.getMessage().startswith("auction_tick.heartbeat_failed ")
    ]
    assert len(failed) == 1, messages
    assert failed[0].levelno == logging.ERROR
    assert re.fullmatch(
        r"auction_tick\.heartbeat_failed error_type=RuntimeError "
        r"where=storage_gcp\.py:record_synthetic_probe_sample:\d+",
        failed[0].getMessage(),
    ), messages
    assert not any("heartbeat record failed" in message for message in messages), messages

    section = _pool_runbook_section()
    assert "--update-env-vars=TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED=false" in section
    assert "`auction_tick.heartbeat_failed error_type=RuntimeError` at ERROR" in section
    assert "the execution still succeeds" in section
    assert "heartbeat record failed" not in section


# -- T22: the schedule messages the runbook quotes ---------------------------------

RUNBOOK_QUOTED_SCHEDULE_MESSAGES = (
    "CRITICAL:",
    "could not read Cloud Scheduler job",
    "was not confirmed",
    "a pause was attempted and confirmed",
    "a pause was attempted and NOT confirmed",
)


@pytest.mark.parametrize("fragment", RUNBOOK_QUOTED_SCHEDULE_MESSAGES)
def test_t22_runbook_quotes_schedule_messages_that_the_script_prints(fragment: str) -> None:
    """The runbook says what to do after each of these messages by quoting a piece of it.

    A piece the script no longer prints would leave the operator searching a release
    log for text that is not there, so each one must be in the Pool section, quoted,
    and in a line the script writes to stderr.
    """
    assert f"`{fragment}`" in _pool_runbook_section()
    script_lines = (ROOT / "scripts" / "deploy" / "pool_jobs.sh").read_text(encoding="utf-8").splitlines()
    printed = [
        line
        for line in script_lines
        if line.lstrip().startswith("echo ") and line.rstrip().endswith(">&2") and fragment in line
    ]
    assert printed, fragment
