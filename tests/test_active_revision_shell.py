from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SHELL_TEST = ROOT / "tests" / "shell" / "test_active_revision.sh"
# As the scripts write it: by name, or with a time limit in front (_bounded_gcloud.sh).
GCLOUD_CALL = r'(?:\b(?:gcloud|gc|gc_router_revision)|"\$\{GCLOUD_(?:READ|CHANGE)\[@\]\}")'


def test_active_revision_shell_contract() -> None:
    assert os.access(SHELL_TEST, os.X_OK), "active revision shell contract must be executable"
    result = subprocess.run(  # noqa: S603 - fixed repository-owned executable
        [str(SHELL_TEST)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "8 passed" in result.stdout


def test_active_revision_helpers_live_in_the_sourced_side_effect_free_file() -> None:
    helpers = (ROOT / "scripts/deploy/_active_revision.sh").read_text()
    library = (ROOT / "scripts/deploy/_lib.sh").read_text()
    for name in ("active_revision_json", "revision_env", "resolve_image_digest"):
        assert f"\n{name}() {{" in helpers
        assert f"\n{name}() {{" not in library
    assert 'source "${_TR_LIB_DIR}/_active_revision.sh"' in library
    # Sourcing the helpers alone must not reach a cloud: the shell contract
    # above depends on it, and so does every phase script's `bash -n`.
    assert "PROJECT_NUMBER=" not in helpers
    assert "$(gc " not in helpers.split("resolve_image_digest() {")[0]


def _run_bash(tmp_path: Path, body: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "TMPDIR": str(tmp_path), **(extra_env or {})}
    return subprocess.run(  # noqa: S603 - repository-local shell script test
        ["bash", "-c", body],  # noqa: S607
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_active_revision_and_probe_reads_hide_stderr_and_disable_http_logging(tmp_path: Path) -> None:
    env_log = tmp_path / "http.log"
    svc_leak = "leak-service@example.com"
    rev_leak = "leak-revision@example.com"
    res = _run_bash(
        tmp_path,
        f"""
set -uo pipefail
source "{ROOT}/scripts/deploy/_active_revision.sh"
SERVICE=trusted-router
log() {{ printf '%s\\n' "$*" >&2; }}
gc() {{
  printf '%s\\t%s\\n' "${{CLOUDSDK_CORE_LOG_HTTP-UNSET}}" "$*" >> "{env_log}"
  if [ "$1 $2 $3" = "run services describe" ]; then
    echo "ERROR: decode failed body={svc_leak}" >&2
    return 7
  fi
  return 0
}}
active_revision_json us-central1 true >/dev/null
""",
        {"CLOUDSDK_CORE_LOG_HTTP": "true"},
    )
    assert res.returncode == 1
    assert "(exit 7)" in res.stderr, res.stderr
    assert svc_leak not in res.stdout + res.stderr
    assert env_log.read_text().splitlines() == [
        "false\trun services describe trusted-router --region=us-central1 --format=json"
    ]

    rev_res = _run_bash(
        tmp_path,
        f"""
set -uo pipefail
source "{ROOT}/scripts/deploy/_active_revision.sh"
SERVICE=trusted-router
log() {{ printf '%s\\n' "$*" >&2; }}
gc() {{
  printf '%s\\t%s\\n' "${{CLOUDSDK_CORE_LOG_HTTP-UNSET}}" "$*" >> "{env_log}"
  if [ "$1 $2 $3" = "run services describe" ]; then
    printf '{{"status":{{"traffic":[{{"revisionName":"rev-1","percent":100}}]}}}}\\n'
    return 0
  fi
  echo "ERROR: decode failed body={rev_leak}" >&2
  return 9
}}
active_revision_json us-central1 false >/dev/null
""",
        {"CLOUDSDK_CORE_LOG_HTTP": "true"},
    )
    assert rev_res.returncode == 1
    assert "(exit 9)" in rev_res.stderr, rev_res.stderr
    assert rev_leak not in rev_res.stdout + rev_res.stderr

    # Exact NOT_FOUND still returns 3 and prints nothing.
    nf_res = _run_bash(
        tmp_path,
        f"""
set -uo pipefail
source "{ROOT}/scripts/deploy/_active_revision.sh"
SERVICE=trusted-router
log() {{ printf '%s\\n' "$*" >&2; }}
gc() {{
  echo "ERROR: (gcloud.run.services.describe) NOT_FOUND: Service [trusted-router] was not found" >&2
  return 1
}}
active_revision_json us-central1 true >/dev/null
""",
        {"CLOUDSDK_CORE_LOG_HTTP": "true"},
    )
    assert nf_res.returncode == 3
    assert nf_res.stdout == "" and nf_res.stderr == ""

    # _cloud_run_revision_probe.sh also disables HTTP logging and hides read stderr.
    probe_leak = "leak-probe@example.com"
    probe_env_log = tmp_path / "probe-http.log"
    for call in (
        "cloud_run_probe_tag_revision trusted-router us-central1 p staged-probe",
        "cloud_run_service_ingress trusted-router us-central1 p",
        "cloud_run_revision_capacity_ready trusted-router us-central1 p rev-1 1",
    ):
        probe_env_log.write_text("")
        p = _run_bash(
            tmp_path,
            f"""
set -uo pipefail
gcloud() {{
  printf '%s\\t%s\\n' "${{CLOUDSDK_CORE_LOG_HTTP-UNSET}}" "$*" >> "{probe_env_log}"
  echo "ERROR: {probe_leak}" >&2
  return 4
}}
source "{ROOT}/scripts/deploy/_cloud_run_revision_probe.sh"
{call} >/dev/null
""",
            {"CLOUDSDK_CORE_LOG_HTTP": "true"},
        )
        assert p.returncode == 1, call
        assert "(exit 4)" in p.stderr, (call, p.stderr)
        assert probe_leak not in p.stdout + p.stderr, (call, p.stderr)
        assert all(line.startswith("false\t") for line in probe_env_log.read_text().splitlines()), call


def test_failing_cloud_run_reads_hide_stderr_in_deploy_scripts_and_workflow(tmp_path: Path) -> None:
    # Production workflow sets CLOUDSDK_CORE_LOG_HTTP=false at top level and
    # discards raw stderr on every inline gcloud run describe.
    workflow_text = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    assert (workflow.get("env") or {}).get("CLOUDSDK_CORE_LOG_HTTP") == "false"
    for match in re.finditer(
        r"gcloud run (?:services|revisions|jobs) describe(?:[^\\\n]|\\.)*(?:\\\n(?:[^\\\n]|\\.)*)*",
        workflow_text,
    ):
        assert "2>/dev/null" in match.group(0), match.group(0)

    # Every shell script invoking gcloud/gc run either sources _lib.sh or
    # exports CLOUDSDK_CORE_LOG_HTTP=false directly.
    lib_text = (ROOT / "scripts/deploy/_lib.sh").read_text(encoding="utf-8")
    assert "export CLOUDSDK_CORE_LOG_HTTP=false" in lib_text
    for script in sorted((ROOT / "scripts/deploy").glob("*.sh")):
        text = script.read_text(encoding="utf-8")
        # Ignore comments and echo-only log lines.
        code = "\n".join(
            line for line in text.splitlines()
            if not line.lstrip().startswith("#") and not re.match(r'\s*(?:echo|log)\s+"', line)
        )
        if re.search(GCLOUD_CALL + r"\s+run\s+(?:services|revisions|jobs|deploy)\b", code):
            assert (
                "export CLOUDSDK_CORE_LOG_HTTP=false" in code
                or "source \"${SCRIPT_DIR}/_lib.sh\"" in code
                or "pool_disable_gcloud_http_logging" in code
            ), script.name

    # synthetic_image_refresh.sh before-describe and after-describe failures.
    leak = "leak-job@example.com"
    env_log = tmp_path / "refresh-http.log"
    for phase, code_num in (("before", 6), ("after", 8)):
        env_log.write_text("")
        count_file = tmp_path / f"count-{phase}"
        count_file.write_text("0")
        stub = tmp_path / f"stub-{phase}.sh"
        stub.write_text(
            f"""gcloud() {{
  printf '%s\\t%s\\n' "${{CLOUDSDK_CORE_LOG_HTTP-UNSET}}" "$*" >> "{env_log}"
  [ "$1" != --project ] || shift 2
  case "$*" in
    "projects describe "*) echo 44325983244; return 0 ;;
    "artifacts docker images describe "*) echo ok; return 0 ;;
    "run jobs update "*) return 0 ;;
    "run jobs describe "*)
      c="$(cat "{count_file}")"
      echo "$((c + 1))" > "{count_file}"
      if [ "{phase}" = "before" ] || [ "$c" -ge 1 ]; then
        echo "ERROR: decode {leak}" >&2
        return {code_num}
      fi
      printf '%s\\n' '{{"spec":{{"template":{{"spec":{{"template":{{"metadata":{{"annotations":{{}}}},"spec":{{"containers":[{{"env":[{{"name":"TR_SERVICE_SURFACE","value":"combined"}}]}}]}}}}}}}}}}}}'
      return 0
      ;;
  esac
  return 0
}}
""",
            encoding="utf-8",
        )
        r = subprocess.run(  # noqa: S603
            ["bash", str(ROOT / "scripts/deploy/synthetic_image_refresh.sh")],  # noqa: S607
            cwd=ROOT,
            env={
                **os.environ,
                "BASH_ENV": str(stub),
                "IMAGE": "us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/trusted-router:x",
                "SHA": "1234567",
                "CLOUDSDK_CORE_LOG_HTTP": "true",
                "TR_BILLING_SERVICE": "",
                "TR_ALLOW_DEPLOYED_COMBINED_SURFACE": "",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode != 0, (phase, r.stdout, r.stderr)
        assert f"(exit {code_num})" in r.stderr, (phase, r.stderr)
        assert leak not in r.stdout + r.stderr, (phase, r.stderr)
        run_lines = [line for line in env_log.read_text().splitlines() if "\t" in line and " run " in f" {line.split(chr(9), 1)[1]} "]
        assert run_lines and all(line.startswith("false\t") for line in run_lines), run_lines

    # staged_traffic.sh sets CLOUDSDK_CORE_LOG_HTTP=false and hides prepare_revision_drain stderr.
    staged_leak = "leak-staged@example.com"
    staged_env_log = tmp_path / "staged-http.log"
    staged_fn = (ROOT / "scripts/deploy/staged_traffic.sh").read_text(encoding="utf-8")
    assert "export CLOUDSDK_CORE_LOG_HTTP=false" in staged_fn
    staged_stub = tmp_path / "staged-stub.sh"
    staged_stub.write_text(
        f"""gcloud() {{
  printf '%s\\t%s\\n' "${{CLOUDSDK_CORE_LOG_HTTP-UNSET}}" "$*" >> "{staged_env_log}"
  echo "ERROR: {staged_leak}" >&2
  return 5
}}
cloud_run_probe_tag_revision() {{ return 0; }}
go_back_if_called() {{ return 0; }}
log() {{ printf '%s\\n' "$*" >&2; }}
""",
        encoding="utf-8",
    )
    fn_block = staged_fn.split("prepare_revision_drain() {", 1)[1].split("\n}\n", 1)[0]
    sr = _run_bash(
        tmp_path,
        f"""
set -uo pipefail
source "{staged_stub}"
SERVICE=trusted-router REGION=us-central1 PROJECT_ID=p DRAIN_TAG=staged-drain OLD_REV=rev-old GCLOUD_READ=(gcloud)
export CLOUDSDK_CORE_LOG_HTTP=false
prepare_revision_drain() {{{fn_block}
}}
prepare_revision_drain
""",
        {"CLOUDSDK_CORE_LOG_HTTP": "true"},
    )
    assert sr.returncode == 1
    assert "(exit 5)" in sr.stderr, sr.stderr
    assert staged_leak not in sr.stdout + sr.stderr

    # confirm_regions_ready.sh and normalize_staged_traffic.sh and _retired_soak.sh.
    for label, cmd, exit_code in (
        (
            "confirm",
            f'bash "{ROOT}/scripts/deploy/confirm_regions_ready.sh" us-central1',
            3,
        ),
        (
            "normalize",
            f'bash "{ROOT}/scripts/deploy/normalize_staged_traffic.sh" us-central1',
            11,
        ),
    ):
        clog = tmp_path / f"{label}-http.log"
        cstub = tmp_path / f"{label}-stub.sh"
        cstub.write_text(
            f"""gcloud() {{
  printf '%s\\t%s\\n' "${{CLOUDSDK_CORE_LOG_HTTP-UNSET}}" "$*" >> "{clog}"
  [ "$1" != --project ] || shift 2
  if [ "$1 $2" = "projects describe" ]; then echo 44325983244; return 0; fi
  echo "ERROR: leak-{label}@example.com" >&2
  return {exit_code}
}}
""",
            encoding="utf-8",
        )
        cr = _run_bash(tmp_path, cmd, {"BASH_ENV": str(cstub), "CLOUDSDK_CORE_LOG_HTTP": "true"})
        assert cr.returncode != 0, label
        assert f"(exit {exit_code})" in cr.stderr, (label, cr.stderr)
        assert f"leak-{label}@example.com" not in cr.stdout + cr.stderr, (label, cr.stderr)
        run_lines = [line for line in clog.read_text().splitlines() if " run " in f" {line.split(chr(9), 1)[1]} "]
        assert run_lines and all(line.startswith("false\t") for line in run_lines), (label, run_lines)

    # _retired_soak.sh hides raw stderr on non-NOT_FOUND run jobs describe failures.
    soak_leak = "leak-soak@example.com"
    soak_res = _run_bash(
        tmp_path,
        f"""
set -uo pipefail
log() {{ printf '%s\\n' "$*" >&2; }}
gc() {{
  if [ "$1" = "scheduler" ]; then
    echo "ERROR: (gcloud.scheduler.jobs.describe) NOT_FOUND: missing" >&2
    return 1
  fi
  echo "ERROR: {soak_leak}" >&2
  return 12
}}
source "{ROOT}/scripts/deploy/_retired_soak.sh"
remove_retired_spend_lease_soak
""",
        {"CLOUDSDK_CORE_LOG_HTTP": "true"},
    )
    assert soak_res.returncode == 1
    assert "(exit 12)" in soak_res.stderr, soak_res.stderr
    assert soak_leak not in soak_res.stdout + soak_res.stderr


def _redact(tmp_path: Path, text: str) -> str:
    payload = tmp_path / "redact-input.txt"
    payload.write_text(text, encoding="utf-8")
    res = _run_bash(
        tmp_path,
        f"""
set -euo pipefail
TR_LIB_HELPERS_ONLY=1
source "{ROOT}/scripts/deploy/_lib.sh"
redact_addresses < "{payload}"
""",
    )
    assert res.returncode == 0, res.stderr
    return res.stdout


def test_redact_addresses_masks_every_sendable_address_whole(tmp_path: Path) -> None:
    from trusted_router.services.email import sendable_address

    addresses = [f"a{ch}b@example.org" for ch in "!#$%&'*+-/=?^_`{|}~."]
    addresses += ["legacy!@example.org", "oncall~@example.com", "first/last@example.org", "o'neil@example.org"]
    assert all(sendable_address(value) for value in addresses)
    assert _redact(tmp_path, "\n".join(addresses) + "\n") == "[address]\n" * len(addresses)

    # Addresses joined by characters an address may hold, and quoted ones.
    assert _redact(
        tmp_path,
        "a@example.com|b@example.org a@example.com/b@example.org 'ops@example.com' "
        '{"value": "ops@example.com"} '
        "projects/p/serviceAccounts/run@p.iam.gserviceaccount.com/keys "
        "sa@p.iam.gserviceaccount.com|ops@example.com\n",
    ) == (
        "[address] [address] '[address]' "
        '{"value": "[address]"} '
        "projects/p/serviceAccounts/run@p.iam.gserviceaccount.com/keys "
        "[address]\n"
    )


def test_redact_addresses_reads_a_long_token_in_linear_time(tmp_path: Path) -> None:
    # 256 KiB without a break took about a minute when the pattern was retried
    # from every character; the traffic watchdog waits for this filter.
    token = "a" * (256 * 1024)
    began = time.monotonic()
    assert _redact(tmp_path, f"{token} {token}@example.com\n") == f"{token} [address]\n"
    assert time.monotonic() - began < 15


def test_redact_addresses_helper_masks_non_service_accounts_and_fails_closed(tmp_path: Path) -> None:
    lib_text = (ROOT / "scripts/deploy/_lib.sh").read_text(encoding="utf-8")
    assert "redact_addresses() {" in lib_text
    assert ">(" not in lib_text and "<(" not in lib_text

    # Helpers-only source must not invoke gcloud or call projects describe.
    payload = tmp_path / "payload.bin"
    payload.write_bytes(
        b"decode failed for legacy-user@example.com, ALICE+ops@sub.example.com, "
        b"fake@gserviceaccount.com, fake@gserviceaccount.com.example.com, "
        b"mailto:bob@example.com. "
        b"sa1=44325983244-compute@developer.gserviceaccount.com "
        b"sa2=tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com "
        b"img=us-central1-docker.pkg.dev/p/r/s@sha256:0123456789abcdef "
        b"bad=\xff"
        b"raw@example.com\n"
    )
    res = _run_bash(
        tmp_path,
        f"""
set -euo pipefail
gcloud() {{ echo "unexpected gcloud call" >&2; return 99; }}
TR_LIB_HELPERS_ONLY=1
source "{ROOT}/scripts/deploy/_lib.sh"
unset TR_LIB_HELPERS_ONLY
redact_addresses < "{payload}"
""",
    )
    assert res.returncode == 0, res.stderr
    assert res.stderr == ""
    assert "example.com" not in res.stdout
    assert "fake@gserviceaccount.com" not in res.stdout
    assert res.stdout == (
        "decode failed for [address], [address], "
        "[address], [address], "
        "mailto:[address]. "
        "sa1=44325983244-compute@developer.gserviceaccount.com "
        "sa2=tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com "
        "img=us-central1-docker.pkg.dev/p/r/s@sha256:0123456789abcdef "
        "[address]\n"
    )

    # Failing filter cases must print only the fixed suppression line and no input.
    for label, setup in (
        ("nonzero-after-echo", 'python3() { printf "LEAK:%s\\n" "$(cat)"; return 1; }'),
        ("missing-python", 'PATH="/nonexistent"'),
        ("zero-without-sentinel", "python3() { cat; return 0; }"),
    ):
        fail_res = _run_bash(
            tmp_path,
            f"""
set -uo pipefail
TR_LIB_HELPERS_ONLY=1
source "{ROOT}/scripts/deploy/_lib.sh"
unset TR_LIB_HELPERS_ONLY
{setup}
printf 'secret-detail legacy-fail@example.com\\n' | redact_addresses
""",
        )
        assert fail_res.returncode != 0, (label, fail_res.stdout, fail_res.stderr)
        assert fail_res.stdout == "[output suppressed: address filter failed]\n", (label, fail_res.stdout)
        assert "legacy-fail@example.com" not in fail_res.stdout + fail_res.stderr, label
        assert "secret-detail" not in fail_res.stdout + fail_res.stderr, label
        assert "LEAK:" not in fail_res.stdout + fail_res.stderr, label

    # Command-wrapper modes (-- and --stderr) fail closed when the filter fails.
    cmd_fail = _run_bash(
        tmp_path,
        f"""
set -uo pipefail
TR_LIB_HELPERS_ONLY=1
source "{ROOT}/scripts/deploy/_lib.sh"
unset TR_LIB_HELPERS_ONLY
python3() {{ printf "LEAK:%s\\n" "$(cat)"; return 1; }}
emit() {{ echo "stdout-secret@example.com"; echo "stderr-secret@example.com" >&2; return 0; }}
redact_addresses -- emit
""",
    )
    assert cmd_fail.returncode != 0
    assert cmd_fail.stdout == "[output suppressed: address filter failed]\n"
    assert cmd_fail.stderr == "[output suppressed: address filter failed]\n"
    assert "example.com" not in cmd_fail.stdout + cmd_fail.stderr


def test_cloud_run_mutation_output_redacts_addresses(tmp_path: Path) -> None:
    sa_compute = "44325983244-compute@developer.gserviceaccount.com"
    sa_deploy = "tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com"

    # 1. synthetic_image_refresh.sh: run jobs update decode error on stderr.
    refresh_stub = tmp_path / "refresh-update-stub.sh"
    refresh_stub.write_text(
        f"""gcloud() {{
  [ "$1" != --project ] || shift 2
  case "$*" in
    "projects describe "*) echo 44325983244 ;;
    "artifacts docker images describe "*) echo ok ;;
    "run jobs describe "*)
      printf '%s\\n' '{{"spec":{{"template":{{"metadata":{{"annotations":{{}}}},"spec":{{"template":{{"spec":{{"containers":[{{"env":[{{"name":"TR_SERVICE_SURFACE","value":"combined"}}]}}]}}}}}}}}}}}}'
      ;;
    "run jobs update "*)
      echo "ERROR: (gcloud.run.jobs.update) decode failed for legacy-job@example.com using {sa_compute}" >&2
      return 7
      ;;
  esac
}}
""",
        encoding="utf-8",
    )
    refresh_res = subprocess.run(  # noqa: S603 - repository-local shell script test
        ["bash", str(ROOT / "scripts/deploy/synthetic_image_refresh.sh")],  # noqa: S607
        cwd=ROOT,
        env={
            **os.environ,
            "BASH_ENV": str(refresh_stub),
            "IMAGE": "us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/trusted-router:x",
            "SHA": "1234567",
            "TR_BILLING_SERVICE": "",
            "TR_ALLOW_DEPLOYED_COMBINED_SURFACE": "",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert refresh_res.returncode == 7, (refresh_res.returncode, refresh_res.stderr)
    assert "legacy-job@example.com" not in refresh_res.stdout + refresh_res.stderr
    assert f"decode failed for [address] using {sa_compute}" in refresh_res.stderr, refresh_res.stderr

    # 2. normalize_staged_traffic.sh: run services update-traffic decode error on stdout and stderr.
    norm_stub = tmp_path / "norm-update-stub.sh"
    norm_stub.write_text(
        f"""gcloud() {{
  [ "$1" != --project ] || shift 2
  case "$*" in
    "projects describe "*) echo 44325983244 ;;
    "run services describe "*)
      printf '%s\\n' '{{"status":{{"traffic":[{{"revisionName":"rev-1","percent":100}}]}}}}'
      ;;
    "run services update-traffic "*)
      echo "stdout detail legacy-stdout@example.com"
      echo "ERROR: (gcloud.run.services.update-traffic) decode failed for legacy-traffic@example.com using {sa_deploy}" >&2
      return 5
      ;;
  esac
}}
""",
        encoding="utf-8",
    )
    norm_res = subprocess.run(  # noqa: S603 - repository-local shell script test
        ["bash", str(ROOT / "scripts/deploy/normalize_staged_traffic.sh"), "us-central1"],  # noqa: S607
        cwd=ROOT,
        env={**os.environ, "BASH_ENV": str(norm_stub)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert norm_res.returncode == 5, (norm_res.returncode, norm_res.stdout, norm_res.stderr)
    assert "example.com" not in norm_res.stdout + norm_res.stderr
    assert f"decode failed for [address] using {sa_deploy}" in norm_res.stderr, norm_res.stderr
    assert "stdout detail [address]" in norm_res.stdout, norm_res.stdout

    # 3. _cloud_run_revision_probe.sh update-traffic (shared by staged_traffic.sh and rollout.sh).
    probe_res = _run_bash(
        tmp_path,
        f"""
set -uo pipefail
gcloud() {{
  echo "ERROR: (gcloud.run.services.update-traffic) decode probe legacy-probe@example.com" >&2
  return 6
}}
source "{ROOT}/scripts/deploy/_cloud_run_revision_probe.sh"
cloud_run_probe_tag_reconcile trusted-router us-central1 p staged-probe rev-1
""",
    )
    assert probe_res.returncode == 1
    assert "legacy-probe@example.com" not in probe_res.stdout + probe_res.stderr
    assert "decode probe [address]" in probe_res.stderr, probe_res.stderr

    # 4. ramp_secondaries.sh rollback update-traffic redacts legacy addresses.
    ramp_text = (ROOT / "scripts/deploy/ramp_secondaries.sh").read_text(encoding="utf-8")
    ramp_fn = ramp_text.split("rollback_region() {", 1)[1].split("\n}\n", 1)[0]
    ramp_res = _run_bash(
        tmp_path,
        f"""
set -uo pipefail
TR_LIB_HELPERS_ONLY=1
source "{ROOT}/scripts/deploy/_lib.sh"
unset TR_LIB_HELPERS_ONLY
SERVICE=trusted-router PROJECT_ID=p RAMP_BASELINE=rev-old RAMP_NEW_REVISION=rev-new GCLOUD_CHANGE=(gcloud)
deploy_region_is_held() {{ return 1; }}
resolve_current_revision() {{ return 1; }}
deploy_mutex_assert() {{ return 0; }}
gcloud() {{
  echo "ERROR: (gcloud.run.services.update-traffic) decode ramp legacy-ramp@example.com" >&2
  return 4
}}
rollback_region() {{{ramp_fn}
}}
rollback_region europe-west4
""",
    )
    assert ramp_res.returncode == 4
    assert "legacy-ramp@example.com" not in ramp_res.stdout + ramp_res.stderr
    assert "decode ramp [address]" in ramp_res.stderr, ramp_res.stderr

    # 5. Every Cloud Run gcloud/gc command in scripts/deploy/ either suppresses
    # stderr/output (for silent reads/deletes), routes through redact_addresses,
    # or is one of the three Pool/rollout captured mutations redacted via
    # pool_redact_text followed by redact_addresses before printing.
    captured_then_redacted = {"rollout.sh", "pool_jobs.sh", "pool_rounds_worker.sh"}
    for script in sorted((ROOT / "scripts/deploy").glob("*.sh")):
        if script.name == "_lib.sh":
            continue
        lines = script.read_text(encoding="utf-8").splitlines()
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            stripped = line.lstrip()
            if not stripped.startswith("#") and not re.match(r'(?:echo|log)\s+"', stripped):
                m = re.search(
                    GCLOUD_CALL + r"\s+run\s+(deploy|(?:services|revisions|jobs)\s+\S+)",
                    line,
                )
                if m:
                    block_lines = [line]
                    while lines[idx].rstrip().endswith("\\") and idx + 1 < len(lines):
                        idx += 1
                        block_lines.append(lines[idx])
                    block = "\n".join(block_lines)
                    is_wrapped = "redact_addresses " in block
                    is_silent_err = any(
                        tok in block for tok in ("2>/dev/null", '2>"$err_file"', '2>"$error_file"', "2>&1")
                    )
                    if m.group(1).endswith(("describe", "list", "get-iam-policy", "delete")):
                        assert is_wrapped or is_silent_err, (script.name, block)
                    elif script.name in captured_then_redacted and "2>&1" in block:
                        assert "redact_addresses" in script.read_text(encoding="utf-8"), script.name
                    else:
                        assert "redact_addresses --" in block, (script.name, block)
            idx += 1
    workflow_text = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    for match in re.finditer(r"gcloud run services update-traffic[^\n]*(?:\n[^\n]*){0,12}", workflow_text):
        assert "redact_addresses" in match.group(0), match.group(0)
