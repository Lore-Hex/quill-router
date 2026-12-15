from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SHELL_TEST = ROOT / "tests" / "shell" / "test_active_revision.sh"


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
        if re.search(r"\b(?:gcloud|gc|gc_router_revision)\s+run\s+(?:services|revisions|jobs|deploy)\b", code):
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
SERVICE=trusted-router REGION=us-central1 PROJECT_ID=p DRAIN_TAG=staged-drain OLD_REV=rev-old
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
