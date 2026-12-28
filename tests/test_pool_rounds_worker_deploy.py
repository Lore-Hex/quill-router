"""Execute scripts/deploy/pool_rounds_worker.sh through the deploy-script harness.

Covers opt-in gating, regional deploy holds, flag and environment parity with
the Pool round job, real Settings validation, optional e-mail secret bindings,
read-back verification, output redaction, first and repeat deployments, missing
images, unreadable exchange database metadata, and cross-file name alignment.
"""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from psycopg.conninfo import conninfo_to_dict

from tests.deploy_script_harness import DeployScriptHarness, HarnessRun, summarise
from tests.test_pool_deploy import (
    _POOL_DB_FAILURE_CASES,
    _STATEFUL_GCLOUD_FAKE,
    AWS_ACCESS_KEY_SECRET,
    AWS_SECRET_KEY_SECRET,
    POOL_SETTINGS_SCRIPT,
    ROOT,
    ROUND_ALL_SECRETS,
    ROUND_JOB,
    SCHEMA_SECRETS,
    SYNTHETIC_CA_PEM,
    SYNTHETIC_CONTROL_LOGIN,
    SYNTHETIC_CONTROL_SA,
    SYNTHETIC_DSN,
    SYNTHETIC_HOST,
    SYNTHETIC_IMAGE,
    SYNTHETIC_PROJECT,
    TEST_CA_PEM_1,
    _assert_no_pool_values_leaked,
    _assert_only_reads_before_refusal,
    _cert_lines,
    _flag_value,
    _gcloud_calls,
    _parse_set_env_vars,
    _read_env_log,
    _run_pool_jobs,
    _write_instance_doc_file,
)
from trusted_router.config import Settings

POOL_ROUNDS_WORKER_SCRIPT = "scripts/deploy/pool_rounds_worker.sh"
POOL_ROUNDS_CHECK_SCRIPT = "scripts/deploy/pool_rounds_check.py"
POOL_ROUNDS_SERVICE = "trusted-router-pool-rounds"
POOL_ALERT_POLICY_PATH = (
    ROOT / "scripts" / "deploy" / "gateway-alerts" / "pool-ledger-order-error.yaml"
)
ROUND_WORKER_MODULE = "trusted_router.token_auction.round_worker"

_WORKER_GCLOUD_WRAPPER = r"""#!/usr/bin/env python3
import fcntl
import json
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


def parse_env_arg(raw: str) -> list[dict[str, str]]:
    if not raw.startswith("^|^"):
        return []
    entries: list[dict[str, str]] = []
    for item in raw[3:].split("|"):
        if "=" in item:
            name, value = item.split("=", 1)
            entries.append({"name": name, "value": value})
    return entries


def main() -> int:
    raw_argv = sys.argv[1:]
    args = strip_global_project(raw_argv)

    handled = (
        (len(args) >= 3 and args[:2] == ["run", "deploy"])
        or (len(args) >= 4 and args[:3] == ["run", "services", "describe"])
        or (len(args) >= 4 and args[:3] == ["run", "services", "get-iam-policy"])
    )
    if not handled:
        base = Path(__file__).resolve().parent / "base" / "gcloud"
        os.execv(str(base), [str(base), *raw_argv])

    record_argv(raw_argv)
    record_env_log(args)
    http_log = http_logging_enabled()
    if http_log:
        print(f"HTTP-LOGGING-ON: gcloud {' '.join(args[:4])}", file=sys.stderr)

    state_dir = Path(os.environ["POOL_FAKE_STATE_DIR"])
    state_dir.mkdir(parents=True, exist_ok=True)

    if args[:2] == ["run", "deploy"]:
        service = args[2]
        env_val = option_value(args, "--set-env-vars") or ""
        if http_log and env_val:
            print(f"HTTP-LOGGING-ON body: {env_val}", file=sys.stderr)
        if os.environ.get("POOL_FAKE_DEPLOY_FAIL") == "1":
            fail_env = env_val
            if os.environ.get("POOL_FAKE_DEPLOY_FAIL_ESCAPED") == "1":
                fail_env = fail_env.replace("\n", "\\n")
            print(
                f"ERROR: (gcloud.run.deploy) deploy failed for {service} with env {fail_env}",
                file=sys.stderr,
            )
            return 1

        counter_file = state_dir / f"service.{service}.count"
        rev_num = int(counter_file.read_text(encoding="utf-8").strip()) + 1 if counter_file.is_file() else 1
        counter_file.write_text(f"{rev_num}\n", encoding="utf-8")
        revision = f"{service}-{rev_num:05d}-rev"

        command_val = option_value(args, "--command") or ""
        args_val = option_value(args, "--args") or ""
        service_doc = {
            "metadata": {
                "name": service,
                "generation": rev_num,
                "annotations": {
                    "run.googleapis.com/ingress": option_value(args, "--ingress") or "all",
                    "run.googleapis.com/ingress-status": option_value(args, "--ingress") or "all",
                },
            },
            "spec": {
                "template": {
                    "spec": {
                        "serviceAccountName": option_value(args, "--service-account") or "",
                        "containers": [
                            {
                                "image": option_value(args, "--image") or "",
                                "command": [command_val] if command_val else [],
                                "args": args_val.split(",") if args_val else [],
                                "env": parse_env_arg(env_val),
                            }
                        ],
                    }
                }
            },
            "status": {
                "observedGeneration": rev_num,
                "latestCreatedRevisionName": revision,
                "latestReadyRevisionName": revision,
                "traffic": [
                    {
                        "revisionName": revision,
                        "percent": 100,
                        "latestRevision": True,
                    }
                ],
            },
        }
        (state_dir / f"service.{service}.json").write_text(
            json.dumps(service_doc),
            encoding="utf-8",
        )
        # Emit verbose output containing the arguments on success to prove the
        # script captures and suppresses all gcloud output when deploy succeeds.
        print(f"FAKE-DEPLOY-STDOUT-SENTINEL service={service} revision={revision}")
        print(f"FAKE-DEPLOY-STDERR-SENTINEL env={env_val}", file=sys.stderr)
        return 0

    if args[:3] == ["run", "services", "describe"]:
        service = args[3]
        print("FAKE-DESCRIBE-STDERR-SENTINEL 10.200.0.7", file=sys.stderr)
        if os.environ.get("POOL_FAKE_DESCRIBE_FAIL") == "1":
            print(f"ERROR: describe failed for {service}", file=sys.stderr)
            return 1
        override_file = os.environ.get("POOL_FAKE_DESCRIBE_OVERRIDE_FILE", "")
        if override_file:
            sys.stdout.write(Path(override_file).read_text(encoding="utf-8"))
            return 0
        service_file = state_dir / f"service.{service}.json"
        if not service_file.is_file():
            print(f"ERROR: NOT_FOUND: service {service}", file=sys.stderr)
            return 1
        sys.stdout.write(service_file.read_text(encoding="utf-8"))
        return 0

    if args[:3] == ["run", "services", "get-iam-policy"]:
        service = args[3]
        print("FAKE-IAM-STDERR-SENTINEL", file=sys.stderr)
        if os.environ.get("POOL_FAKE_IAM_FAIL") == "1":
            print(f"ERROR: get-iam-policy failed for {service}", file=sys.stderr)
            return 1
        override_file = os.environ.get("POOL_FAKE_IAM_OVERRIDE_FILE", "")
        if override_file:
            sys.stdout.write(Path(override_file).read_text(encoding="utf-8"))
            return 0
        sys.stdout.write(json.dumps({"etag": "BwX123="}))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
"""


@pytest.fixture(scope="module")
def pool_rounds_worker_harness(tmp_path_factory: pytest.TempPathFactory) -> DeployScriptHarness:
    harness = DeployScriptHarness(tmp_path_factory.mktemp("pool-rounds-worker"))
    base_dir = harness.bin / "base"
    base_dir.mkdir()
    base_gcloud = base_dir / "gcloud"
    base_gcloud.write_text(_STATEFUL_GCLOUD_FAKE, encoding="utf-8")
    base_gcloud.chmod(0o755)
    wrapper = harness.bin / "gcloud"
    wrapper.write_text(_WORKER_GCLOUD_WRAPPER, encoding="utf-8")
    wrapper.chmod(0o755)
    return harness


def _valid_service_doc(*, auction_enabled: str = "true", revision: str = f"{POOL_ROUNDS_SERVICE}-00001-rev") -> dict[str, Any]:
    return {
        "metadata": {
            "name": POOL_ROUNDS_SERVICE,
            "generation": 1,
            "annotations": {
                "run.googleapis.com/ingress": "internal",
                "run.googleapis.com/ingress-status": "internal",
                "pool.test/canary": "SERVICE-DOCUMENT-CANARY-DO-NOT-PRINT",
            },
        },
        "spec": {
            "template": {
                "spec": {
                    "serviceAccountName": SYNTHETIC_CONTROL_SA,
                    "containers": [
                        {
                            "image": SYNTHETIC_IMAGE,
                            "command": ["/app/.venv/bin/python"],
                            "args": ["-m", ROUND_WORKER_MODULE],
                            "env": [
                                {"name": "TR_AUCTION_ENABLED", "value": auction_enabled},
                                {"name": "TR_AUCTION_DATABASE_URL", "value": SYNTHETIC_DSN},
                                {"name": "TR_AUCTION_DATABASE_CA_PEM", "value": SYNTHETIC_CA_PEM},
                            ],
                        }
                    ],
                }
            }
        },
        "status": {
            "observedGeneration": 1,
            "latestCreatedRevisionName": revision,
            "latestReadyRevisionName": revision,
            "traffic": [
                {
                    "revisionName": revision,
                    "percent": 100,
                    "latestRevision": True,
                }
            ],
        },
    }


def _run_pool_rounds_worker(
    harness: DeployScriptHarness,
    tmp_path: Path,
    *,
    mode: str | None,
    hold_regions: str | None = None,
    pool_region: str | None = None,
    network: str | None = None,
    subnet: str | None = None,
    instance_doc: dict[str, Any] | str | None = None,
    image_missing: bool = False,
    sql_fail: bool = False,
    sql_stderr_doc: bool = False,
    secrets_list: tuple[str, ...] | None = None,
    secrets_list_fail: bool = False,
    deploy_fail: bool = False,
    deploy_fail_escaped: bool = False,
    describe_fail: bool = False,
    describe_override: dict[str, Any] | str | None = None,
    iam_fail: bool = False,
    iam_override: dict[str, Any] | str | None = None,
    state_dir: Path | None = None,
    log_http: str | None = None,
    env_log_file: Path | None = None,
) -> tuple[HarnessRun, Path]:
    if state_dir is None:
        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
    doc_file = _write_instance_doc_file(tmp_path, instance_doc)

    extra_env: dict[str, str] = {
        "IMAGE": SYNTHETIC_IMAGE,
        "POOL_FAKE_STATE_DIR": str(state_dir),
        "POOL_FAKE_SQL_DOC_FILE": str(doc_file),
    }
    if mode is not None:
        extra_env["TR_POOL_DEPLOY"] = mode
    if hold_regions is not None:
        extra_env["TR_DEPLOY_HOLD_REGIONS"] = hold_regions
    if pool_region is not None:
        extra_env["TR_POOL_REGION"] = pool_region
    if network is not None:
        extra_env["TR_CLOUD_RUN_NETWORK"] = network
    if subnet is not None:
        extra_env["TR_CLOUD_RUN_SUBNET"] = subnet
    if image_missing:
        extra_env["POOL_FAKE_IMAGE_MISSING"] = "1"
    if sql_fail:
        extra_env["POOL_FAKE_SQL_FAIL"] = "1"
    if sql_stderr_doc:
        extra_env["POOL_FAKE_SQL_STDERR_DOC"] = "1"
    if secrets_list is not None:
        extra_env["POOL_FAKE_SECRETS_LIST"] = "\n".join(secrets_list)
    if secrets_list_fail:
        extra_env["POOL_FAKE_SECRETS_LIST_FAIL"] = "1"
    if deploy_fail:
        extra_env["POOL_FAKE_DEPLOY_FAIL"] = "1"
    if deploy_fail_escaped:
        extra_env["POOL_FAKE_DEPLOY_FAIL_ESCAPED"] = "1"
    if describe_fail:
        extra_env["POOL_FAKE_DESCRIBE_FAIL"] = "1"
    if describe_override is not None:
        override_path = tmp_path / "describe_override.json"
        override_path.write_text(
            describe_override if isinstance(describe_override, str) else json.dumps(describe_override),
            encoding="utf-8",
        )
        extra_env["POOL_FAKE_DESCRIBE_OVERRIDE_FILE"] = str(override_path)
    if iam_fail:
        extra_env["POOL_FAKE_IAM_FAIL"] = "1"
    if iam_override is not None:
        iam_path = tmp_path / "iam_override.json"
        iam_path.write_text(
            iam_override if isinstance(iam_override, str) else json.dumps(iam_override),
            encoding="utf-8",
        )
        extra_env["POOL_FAKE_IAM_OVERRIDE_FILE"] = str(iam_path)
    if log_http is not None:
        extra_env["CLOUDSDK_CORE_LOG_HTTP"] = log_http
    if env_log_file is not None:
        extra_env["POOL_FAKE_ENV_LOG"] = str(env_log_file)

    return harness.run(POOL_ROUNDS_WORKER_SCRIPT, extra_env=extra_env), state_dir


def _assert_only_worker_service_touched(run: HarnessRun) -> None:
    """Confirm no call touches a job, a schedule, another service, or deletes anything."""
    assert not _gcloud_calls(run, "run", "jobs"), run.calls
    assert not _gcloud_calls(run, "scheduler"), run.calls
    assert not any("delete" in call for call in run.calls), run.calls
    for call in _gcloud_calls(run, "run", "deploy"):
        assert call[5] == POOL_ROUNDS_SERVICE, call
    for call in _gcloud_calls(run, "run", "services"):
        assert call[6] == POOL_ROUNDS_SERVICE, call


@pytest.mark.parametrize("mode", [None, "", "0"], ids=["unset", "empty", "zero"])
def test_off_modes_issue_no_commands(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
    mode: str | None,
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode=mode,
        image_missing=True,
        secrets_list_fail=True,
    )
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    assert run.stdout == ""
    stderr_lines = run.stderr.splitlines()
    assert len(stderr_lines) == 1, run.stderr
    assert "opt-in" in stderr_lines[0].lower() and "skipping" in stderr_lines[0].lower()


@pytest.mark.parametrize(
    "bad_mode",
    ["true", "DARK", "2", " 1", "dark "],
    ids=["true", "DARK", "two", "leading-space", "trailing-space"],
)
def test_invalid_modes_fail_without_commands(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
    bad_mode: str,
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode=bad_mode,
        hold_regions="all",
    )
    assert run.returncode == 1
    assert run.calls == [], run.calls
    assert run.stdout == ""
    assert "TR_POOL_DEPLOY" in run.stderr
    for accepted in ("0", "dark", "1"):
        assert accepted in run.stderr


@pytest.mark.parametrize("mode", ["dark", "1"])
@pytest.mark.parametrize(
    ("hold_regions", "pool_region"),
    [
        ("all", None),
        ("us-central1", None),
        (" us-east4, us-central1 ", None),
        ("europe-west4", "europe-west4"),
    ],
    ids=["all", "exact-default-region", "comma-list-with-spaces", "custom-pool-region"],
)
def test_held_region_skips_without_commands(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
    mode: str,
    hold_regions: str,
    pool_region: str | None,
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode=mode,
        hold_regions=hold_regions,
        pool_region=pool_region,
    )
    assert run.returncode == 0, summarise(run)
    assert run.calls == [], run.calls
    assert run.stdout == ""
    assert run.stderr.strip() == "held: Pool rounds worker not deployed"


def test_unrelated_held_region_still_deploys(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode="dark",
        hold_regions="us-east4,europe-west4",
    )
    assert run.returncode == 0, summarise(run)
    assert len(_gcloud_calls(run, "run", "deploy")) == 1
    assert "Pool rounds worker: deployed in us-central1, idle" in run.stderr


@pytest.mark.parametrize("mode", ["dark", "1"])
@pytest.mark.parametrize(
    ("network", "subnet"),
    [(None, None), ("pool-network", "pool-subnet")],
    ids=["default-network", "custom-network"],
)
def test_dark_and_live_deploy_flags_env_match_round_job_and_validate_settings(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    network: str | None,
    subnet: str | None,
) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    jobs_run, _ = _run_pool_jobs(pool_rounds_worker_harness, jobs_dir, mode=mode)
    assert jobs_run.returncode == 0, summarise(jobs_run)
    (round_job_create,) = _gcloud_calls(jobs_run, "run", "jobs", "create", ROUND_JOB)
    round_job_env = _parse_set_env_vars(round_job_create)
    assert round_job_env["TR_SERVING_REGION"] == _flag_value(round_job_create, "--region")

    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    env_log = worker_dir / "env.log"
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        worker_dir,
        mode=mode,
        network=network,
        subnet=subnet,
        log_http="true",
        env_log_file=env_log,
    )
    assert run.returncode == 0, summarise(run)
    assert run.stdout == ""

    stderr_lines = run.stderr.splitlines()
    expected_state = "running rounds" if mode == "1" else "idle"
    assert len(stderr_lines) == 1, run.stderr
    assert f"Pool rounds worker: deployed in us-central1, {expected_state}" in stderr_lines[0]

    combined = run.stdout + run.stderr
    _assert_no_pool_values_leaked(combined)
    for forbidden_output in (
        "FAKE-DEPLOY-STDOUT-SENTINEL",
        "FAKE-DEPLOY-STDERR-SENTINEL",
        "FAKE-DESCRIBE-STDERR-SENTINEL",
        "FAKE-IAM-STDERR-SENTINEL",
        "HTTP-LOGGING-ON",
    ):
        assert forbidden_output not in combined

    env_entries = _read_env_log(env_log)
    assert env_entries
    assert all(value == "false" for value, _ in env_entries), env_entries

    _assert_only_worker_service_touched(run)

    # Call order: project lookup, image check, Cloud SQL read, Secret Manager
    # inventory, Cloud Run deploy, service read-back, IAM policy read-back.
    (project_call,) = _gcloud_calls(run, "projects", "describe")
    (image_call,) = _gcloud_calls(run, "artifacts", "docker", "images", "describe")
    (sql_call,) = _gcloud_calls(run, "sql", "instances", "describe")
    (secrets_call,) = _gcloud_calls(run, "secrets", "list")
    (deploy_call,) = _gcloud_calls(run, "run", "deploy")
    (describe_call,) = _gcloud_calls(run, "run", "services", "describe")
    (iam_call,) = _gcloud_calls(run, "run", "services", "get-iam-policy")
    indices = [
        run.calls.index(call)
        for call in (project_call, image_call, sql_call, secrets_call, deploy_call, describe_call, iam_call)
    ]
    assert indices == sorted(indices), run.calls

    assert image_call[7:] == [SYNTHETIC_IMAGE]
    assert _flag_value(secrets_call, "--format") == "value(name)"

    assert deploy_call[5] == POOL_ROUNDS_SERVICE
    for flag, expected in (
        ("--region", "us-central1"),
        ("--image", SYNTHETIC_IMAGE),
        ("--command", "/app/.venv/bin/python"),
        ("--args", f"-m,{ROUND_WORKER_MODULE}"),
        ("--service-account", SYNTHETIC_CONTROL_SA),
        ("--port", "8080"),
        ("--cpu", "1"),
        ("--memory", "1Gi"),
        ("--min", "1"),
        ("--max", "1"),
        ("--min-instances", "1"),
        ("--max-instances", "1"),
        ("--concurrency", "1"),
        ("--timeout", "10"),
        ("--ingress", "internal"),
        ("--network", network or "default"),
        ("--subnet", subnet or "default"),
        ("--vpc-egress", "private-ranges-only"),
        ("--set-secrets", ROUND_ALL_SECRETS),
        (
            "--startup-probe",
            "httpGet.path=/health,httpGet.port=8080,periodSeconds=5,timeoutSeconds=2,failureThreshold=48",
        ),
        (
            "--liveness-probe",
            "httpGet.path=/health,httpGet.port=8080,periodSeconds=10,timeoutSeconds=5,failureThreshold=6",
        ),
    ):
        assert _flag_value(deploy_call, flag) == expected, (flag, deploy_call)
    assert {"--no-cpu-throttling", "--no-allow-unauthenticated", "--quiet"} <= set(deploy_call)
    assert "--allow-unauthenticated" not in deploy_call
    assert "--no-traffic" not in deploy_call
    assert "--clear-secrets" not in deploy_call

    assert describe_call[6] == POOL_ROUNDS_SERVICE
    assert _flag_value(describe_call, "--region") == "us-central1"
    assert _flag_value(describe_call, "--format") == "json"
    assert iam_call[6] == POOL_ROUNDS_SERVICE
    assert _flag_value(iam_call, "--region") == "us-central1"
    assert _flag_value(iam_call, "--format") == "json"

    # Environment must match the round job's environment in every key except
    # TR_AUCTION_ENABLED, which follows live vs dark for the service.
    worker_env = _parse_set_env_vars(deploy_call)
    expected_enabled = "true" if mode == "1" else "false"
    assert worker_env["TR_AUCTION_ENABLED"] == expected_enabled
    assert round_job_env["TR_AUCTION_ENABLED"] == "true"
    assert {k: v for k, v in worker_env.items() if k != "TR_AUCTION_ENABLED"} == {
        k: v for k, v in round_job_env.items() if k != "TR_AUCTION_ENABLED"
    }

    parsed_dsn = conninfo_to_dict(worker_env["TR_AUCTION_DATABASE_URL"])
    assert parsed_dsn == {
        "host": SYNTHETIC_HOST,
        "port": "5432",
        "dbname": "exchange",
        "user": SYNTHETIC_CONTROL_LOGIN,
        "sslmode": "verify-ca",
        "connect_timeout": "10",
    }

    with monkeypatch.context() as isolated:
        for key in list(os.environ):
            if key.startswith("TR_"):
                isolated.delenv(key)
        for key, value in worker_env.items():
            isolated.setenv(key, value)
        isolated.setenv("TR_SENTRY_DSN", "https://key@example.invalid/1")
        isolated.setenv("TR_AWS_ACCESS_KEY_ID", "test-access-key")
        isolated.setenv("TR_AWS_SECRET_ACCESS_KEY", "test-secret-key")
        settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.auction_enabled is (mode == "1")
    assert settings.auction_database_auth == "gcp-iam"
    assert settings.operational_analytics_outbox_enabled is True
    assert settings.ses_enabled is True
    assert settings.ses_alert_from_name == "TrustedRouter Alerts"


def test_first_and_subsequent_deployments_succeed_and_touch_only_worker_service(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "shared-state"
    state_dir.mkdir()
    service_file = state_dir / f"service.{POOL_ROUNDS_SERVICE}.json"
    assert not service_file.exists()

    first_dir = tmp_path / "first"
    first_dir.mkdir()
    first_run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        first_dir,
        mode="dark",
        state_dir=state_dir,
    )
    assert first_run.returncode == 0, summarise(first_run)
    assert "Pool rounds worker: deployed in us-central1, idle" in first_run.stderr
    _assert_only_worker_service_touched(first_run)
    first_doc = json.loads(service_file.read_text(encoding="utf-8"))
    assert first_doc["status"]["latestReadyRevisionName"] == f"{POOL_ROUNDS_SERVICE}-00001-rev"

    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second_run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        second_dir,
        mode="1",
        state_dir=state_dir,
    )
    assert second_run.returncode == 0, summarise(second_run)
    assert "Pool rounds worker: deployed in us-central1, running rounds" in second_run.stderr
    _assert_only_worker_service_touched(second_run)
    second_doc = json.loads(service_file.read_text(encoding="utf-8"))
    assert second_doc["status"]["latestReadyRevisionName"] == f"{POOL_ROUNDS_SERVICE}-00002-rev"


@pytest.mark.parametrize(
    ("secrets_inventory", "expected_secrets", "expected_absent", "expected_present"),
    [
        (
            ("trustedrouter-sentry-dsn", AWS_ACCESS_KEY_SECRET, AWS_SECRET_KEY_SECRET),
            ROUND_ALL_SECRETS,
            (),
            (AWS_ACCESS_KEY_SECRET, AWS_SECRET_KEY_SECRET),
        ),
        (
            ("trustedrouter-sentry-dsn", AWS_SECRET_KEY_SECRET),
            f"{SCHEMA_SECRETS},TR_AWS_SECRET_ACCESS_KEY={AWS_SECRET_KEY_SECRET}:latest",
            (AWS_ACCESS_KEY_SECRET,),
            (AWS_SECRET_KEY_SECRET,),
        ),
        (
            ("trustedrouter-sentry-dsn", AWS_ACCESS_KEY_SECRET),
            f"{SCHEMA_SECRETS},TR_AWS_ACCESS_KEY_ID={AWS_ACCESS_KEY_SECRET}:latest",
            (AWS_SECRET_KEY_SECRET,),
            (AWS_ACCESS_KEY_SECRET,),
        ),
        (
            ("trustedrouter-sentry-dsn",),
            SCHEMA_SECRETS,
            (AWS_ACCESS_KEY_SECRET, AWS_SECRET_KEY_SECRET),
            (),
        ),
        (
            (
                "trustedrouter-sentry-dsn",
                f"{AWS_ACCESS_KEY_SECRET}-old",
                f"prefix-{AWS_SECRET_KEY_SECRET}",
            ),
            SCHEMA_SECRETS,
            (AWS_ACCESS_KEY_SECRET, AWS_SECRET_KEY_SECRET),
            (),
        ),
    ],
    ids=["both-present", "missing-access-key", "missing-secret-key", "missing-both", "lookalikes"],
)
def test_email_secrets_present_and_absent(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
    secrets_inventory: tuple[str, ...],
    expected_secrets: str,
    expected_absent: tuple[str, ...],
    expected_present: tuple[str, ...],
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode="1",
        secrets_list=secrets_inventory,
    )
    assert run.returncode == 0, summarise(run)
    (deploy_call,) = _gcloud_calls(run, "run", "deploy")
    assert _flag_value(deploy_call, "--set-secrets") == expected_secrets

    email_lines = [line for line in run.stderr.splitlines() if "e-mail" in line.lower()]
    if not expected_absent:
        assert email_lines == [], run.stderr
    else:
        assert len(email_lines) == 1, run.stderr
        assert "will not be able to send e-mail" in email_lines[0]
        for secret_name in expected_absent:
            assert secret_name in email_lines[0]
        for secret_name in expected_present:
            assert secret_name not in email_lines[0]


def test_secrets_list_failure_exits_before_deploy_without_leaking_output(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode="1",
        secrets_list_fail=True,
    )
    assert run.returncode == 1
    _assert_only_reads_before_refusal(run, image_checks=1, sql_reads=1, secret_lists=1)
    assert not _gcloud_calls(run, "run", "deploy")
    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert len(error_lines) == 1, run.stderr
    assert "Nothing was changed" in error_lines[0]
    combined = run.stdout + run.stderr
    assert "FAKE-SECRETS-LIST-STDOUT-SENTINEL" not in combined
    assert "FAKE-SECRETS-LIST-STDERR-SENTINEL" not in combined
    _assert_no_pool_values_leaked(combined)


def _mutated_service_doc(kind: str, *, mode: str = "1") -> dict[str, Any] | str:
    doc = copy.deepcopy(_valid_service_doc(auction_enabled="true" if mode == "1" else "false"))
    container = doc["spec"]["template"]["spec"]["containers"][0]
    if kind == "service-invalid-json":
        return f"not json {SYNTHETIC_HOST} SERVICE-DOCUMENT-CANARY-DO-NOT-PRINT"
    if kind == "service-missing-containers":
        doc["spec"]["template"]["spec"]["containers"] = []
    elif kind == "wrong-image":
        container["image"] = "us-central1-docker.pkg.dev/other/image:wrong"
    elif kind == "wrong-command":
        container["command"] = ["/usr/bin/python3"]
    elif kind == "wrong-args":
        container["args"] = ["-m", "trusted_router.token_auction.tick_cli"]
    elif kind == "wrong-service-account":
        doc["spec"]["template"]["spec"]["serviceAccountName"] = (
            f"other@{SYNTHETIC_PROJECT}.iam.gserviceaccount.com"
        )
    elif kind == "wrong-auction-enabled":
        container["env"][0]["value"] = "false" if mode == "1" else "true"
    elif kind == "missing-auction-enabled":
        container["env"] = [entry for entry in container["env"] if entry["name"] != "TR_AUCTION_ENABLED"]
    elif kind == "secret-backed-auction-enabled":
        container["env"][0] = {
            "name": "TR_AUCTION_ENABLED",
            "valueFrom": {"secretKeyRef": {"name": "x", "key": "latest"}},
        }
    elif kind == "ingress-all":
        doc["metadata"]["annotations"]["run.googleapis.com/ingress"] = "all"
    elif kind == "ingress-lb":
        doc["metadata"]["annotations"]["run.googleapis.com/ingress"] = "internal-and-cloud-load-balancing"
    elif kind == "ingress-missing":
        doc["metadata"]["annotations"].pop("run.googleapis.com/ingress")
    elif kind == "ingress-status-all":
        doc["metadata"]["annotations"]["run.googleapis.com/ingress-status"] = "all"
    elif kind == "ready-revision-differs":
        doc["status"]["latestCreatedRevisionName"] = f"{POOL_ROUNDS_SERVICE}-00002-rev"
    elif kind == "generation-not-observed":
        doc["metadata"]["generation"] = 2
        doc["status"]["observedGeneration"] = 1
    elif kind == "traffic-split":
        doc["status"]["traffic"] = [
            {"revisionName": f"{POOL_ROUNDS_SERVICE}-00001-rev", "percent": 50},
            {"revisionName": f"{POOL_ROUNDS_SERVICE}-00000-rev", "percent": 50},
        ]
    elif kind == "traffic-wrong-revision":
        doc["status"]["traffic"] = [
            {"revisionName": f"{POOL_ROUNDS_SERVICE}-00000-rev", "percent": 100},
        ]
    else:
        raise AssertionError(f"unknown mutation kind: {kind}")
    return doc


@pytest.mark.parametrize(
    ("case_id", "mode", "kwargs_kind", "expected_reason"),
    [
        ("describe-fails", "1", "describe-fails", "the service document could not be read"),
        ("service-invalid-json", "1", "service-invalid-json", "the service document could not be read"),
        ("service-missing-containers", "1", "service-missing-containers", "the service document could not be read"),
        ("iam-fails", "1", "iam-fails", "the IAM policy document could not be read"),
        ("iam-invalid-json", "1", "iam-invalid-json", "the IAM policy document could not be read"),
        ("wrong-image", "1", "wrong-image", "image does not match"),
        ("wrong-command", "1", "wrong-command", "command does not match"),
        ("wrong-args", "1", "wrong-args", "arguments do not match"),
        ("wrong-service-account", "1", "wrong-service-account", "service account does not match"),
        ("wrong-auction-enabled-live", "1", "wrong-auction-enabled", "TR_AUCTION_ENABLED does not match"),
        ("wrong-auction-enabled-dark", "dark", "wrong-auction-enabled", "TR_AUCTION_ENABLED does not match"),
        ("missing-auction-enabled", "1", "missing-auction-enabled", "TR_AUCTION_ENABLED does not match"),
        ("secret-backed-auction-enabled", "1", "secret-backed-auction-enabled", "TR_AUCTION_ENABLED does not match"),
        ("ingress-all", "1", "ingress-all", "ingress is not internal"),
        ("ingress-lb", "1", "ingress-lb", "ingress is not internal"),
        ("ingress-missing", "1", "ingress-missing", "ingress is not internal"),
        ("ingress-status-all", "1", "ingress-status-all", "ingress is not internal"),
        (
            "ready-revision-differs",
            "1",
            "ready-revision-differs",
            "latest created revision is not the latest ready revision",
        ),
        (
            "generation-not-observed",
            "1",
            "generation-not-observed",
            "latest created revision is not the latest ready revision",
        ),
        (
            "traffic-split",
            "1",
            "traffic-split",
            "latest ready revision does not take all traffic",
        ),
        (
            "traffic-wrong-revision",
            "1",
            "traffic-wrong-revision",
            "latest ready revision does not take all traffic",
        ),
        (
            "iam-all-users",
            "1",
            "iam-all-users",
            "IAM policy allows public or all-authenticated access",
        ),
        (
            "iam-all-authenticated-users",
            "1",
            "iam-all-authenticated-users",
            "IAM policy allows public or all-authenticated access",
        ),
    ],
    ids=lambda val: val if isinstance(val, str) else None,
)
def test_readback_disagreement_exits_nonzero_with_fixed_reason(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
    case_id: str,
    mode: str,
    kwargs_kind: str,
    expected_reason: str,
) -> None:
    _ = case_id
    extra_kwargs: dict[str, Any] = {}
    if kwargs_kind == "describe-fails":
        extra_kwargs["describe_fail"] = True
    elif kwargs_kind == "iam-fails":
        extra_kwargs["iam_fail"] = True
    elif kwargs_kind == "iam-invalid-json":
        extra_kwargs["iam_override"] = "not json IAM-DOCUMENT-CANARY-DO-NOT-PRINT"
    elif kwargs_kind == "iam-all-users":
        extra_kwargs["iam_override"] = {
            "bindings": [
                {
                    "role": "roles/run.invoker",
                    "members": ["allUsers"],
                    "description": "IAM-DOCUMENT-CANARY-DO-NOT-PRINT",
                }
            ]
        }
    elif kwargs_kind == "iam-all-authenticated-users":
        extra_kwargs["iam_override"] = {
            "bindings": [
                {
                    "role": "roles/run.invoker",
                    "members": ["allAuthenticatedUsers"],
                    "description": "IAM-DOCUMENT-CANARY-DO-NOT-PRINT",
                }
            ]
        }
    else:
        extra_kwargs["describe_override"] = _mutated_service_doc(kwargs_kind, mode=mode)

    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode=mode,
        **extra_kwargs,
    )
    assert run.returncode == 1, summarise(run)
    assert run.stdout == ""
    error_lines = [line for line in run.stderr.splitlines() if line.startswith("ERROR:")]
    assert len(error_lines) == 1, run.stderr
    assert POOL_ROUNDS_SERVICE in error_lines[0]
    assert "us-central1" in error_lines[0]
    assert expected_reason in error_lines[0], error_lines[0]

    combined = run.stdout + run.stderr
    assert "SERVICE-DOCUMENT-CANARY-DO-NOT-PRINT" not in combined
    assert "IAM-DOCUMENT-CANARY-DO-NOT-PRINT" not in combined
    assert "FAKE-DESCRIBE-STDERR-SENTINEL" not in combined
    assert "FAKE-IAM-STDERR-SENTINEL" not in combined
    _assert_no_pool_values_leaked(combined)


def test_readback_accepts_private_iam_bindings(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode="1",
        iam_override={
            "bindings": [
                {
                    "role": "roles/run.invoker",
                    "members": [f"serviceAccount:{SYNTHETIC_CONTROL_SA}"],
                }
            ]
        },
    )
    assert run.returncode == 0, summarise(run)
    assert "Pool rounds worker: deployed in us-central1, running rounds" in run.stderr


@pytest.mark.parametrize("escaped", [False, True], ids=["verbatim", "escaped-newlines"])
def test_deploy_failure_redacts_arguments_verbatim_and_escaped(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
    escaped: bool,
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode="1",
        deploy_fail=True,
        deploy_fail_escaped=escaped,
    )
    assert run.returncode == 1
    assert run.stdout == ""
    assert not _gcloud_calls(run, "run", "services", "describe")
    assert not _gcloud_calls(run, "run", "services", "get-iam-policy")

    error_lines = [
        line
        for line in run.stderr.splitlines()
        if line.startswith(f"ERROR: failed to deploy Cloud Run service {POOL_ROUNDS_SERVICE}")
    ]
    assert len(error_lines) == 1, run.stderr
    assert "us-central1" in error_lines[0]
    assert "[redacted]" in run.stderr

    combined = run.stdout + run.stderr
    assert SYNTHETIC_HOST not in combined
    assert SYNTHETIC_DSN not in combined
    assert SYNTHETIC_CA_PEM not in combined
    for cert_line in _cert_lines(SYNTHETIC_CA_PEM):
        assert cert_line not in combined


def test_missing_image_stops_before_mutation(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode="dark",
        image_missing=True,
    )
    assert run.returncode == 1
    _assert_only_reads_before_refusal(run, image_checks=1, sql_reads=0)
    (image_call,) = _gcloud_calls(run, "artifacts", "docker", "images", "describe")
    assert image_call[7:] == [SYNTHETIC_IMAGE]
    assert SYNTHETIC_IMAGE in run.stderr


@pytest.mark.parametrize(
    ("case_id", "kwargs", "leaked_host", "expected_reason"),
    _POOL_DB_FAILURE_CASES,
    ids=[case[0] for case in _POOL_DB_FAILURE_CASES],
)
def test_unreadable_database_fails_closed_before_mutation(
    pool_rounds_worker_harness: DeployScriptHarness,
    tmp_path: Path,
    case_id: str,
    kwargs: dict[str, Any],
    leaked_host: str,
    expected_reason: str,
) -> None:
    run, _ = _run_pool_rounds_worker(
        pool_rounds_worker_harness,
        tmp_path,
        mode="dark",
        **kwargs,
    )
    assert run.returncode == 1
    _assert_only_reads_before_refusal(
        run,
        image_checks=1,
        sql_reads=3 if case_id == "sql-read-fails" else 1,
    )
    assert not _gcloud_calls(run, "run", "deploy")
    assert expected_reason in run.stderr, run.stderr
    combined = run.stdout + run.stderr
    assert leaked_host not in combined
    assert SYNTHETIC_HOST not in combined
    for cert_line in _cert_lines(TEST_CA_PEM_1):
        assert cert_line not in combined
    assert "AAECAwQFBgc" not in combined


def test_service_and_module_names_align_across_script_settings_and_alert() -> None:
    """Keep the service name and module name consistent without importing the module."""
    settings_text = (ROOT / POOL_SETTINGS_SCRIPT).read_text(encoding="utf-8")
    service_match = re.search(
        r'^POOL_ROUNDS_SERVICE_NAME="([a-z0-9-]+)"$',
        settings_text,
        flags=re.M,
    )
    assert service_match is not None
    service_name = service_match.group(1)
    assert service_name == POOL_ROUNDS_SERVICE

    worker_script = (ROOT / POOL_ROUNDS_WORKER_SCRIPT).read_text(encoding="utf-8")
    assert 'gc run deploy "$POOL_ROUNDS_SERVICE_NAME"' in worker_script
    args_match = re.search(r"--args=-m,([A-Za-z0-9_.]+)", worker_script)
    assert args_match is not None, worker_script
    module_name = args_match.group(1)
    assert module_name == ROUND_WORKER_MODULE
    assert re.fullmatch(r"trusted_router\.token_auction\.[a-z][a-z0-9_]*", module_name)
    assert "pool_rounds_check.py" in worker_script
    check_script = (ROOT / POOL_ROUNDS_CHECK_SCRIPT).read_text(encoding="utf-8")
    assert f'["-m", "{module_name}"]' in check_script

    alert_doc = yaml.safe_load(POOL_ALERT_POLICY_PATH.read_text(encoding="utf-8"))
    alert_filter = alert_doc["conditions"][0]["conditionMatchedLog"]["filter"]
    assert f'resource.labels.service_name = "{service_name}"' in alert_filter
