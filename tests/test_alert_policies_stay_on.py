"""An alert policy that a script applies is on afterwards.

On 2026-12-24 Cloud Monitoring took an update of "TR Gateway: billing path
5xx", answered success, and left the policy switched off with its old filter.
The new documentation text was over the limit of 4,000 characters. A create
with the same text is refused outright.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts" / "deploy"
BASH = shutil.which("bash") or "/bin/bash"
TEXT_LIMIT = 4000
OFF = "False,13,Recompilation of log match condition failed during update."

STUB_GCLOUD = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$STUB_LOG"
args="$*"
case "$args" in
  *"monitoring policies list"*"--format=csv[no-heading](enabled,validity.code,validity.message)"*)
    # A look that is limited does not see all that there are.
    limit=100
    case "$args" in *" --limit"*) limit="${args##* --limit?}"; limit="${limit%% *}" ;; esac
    printf '%s' "$STUB_STATE" | head -n "$limit"
    exit "${STUB_LOOK_EXIT:-0}" ;;
  *"monitoring policies list"*)
    # Each policy has an id of its own: its name.
    name="${args#*displayName=\"}"; name="${name%%\"*}"
    [ "$STUB_MISSING" = 1 ] || echo "projects/p/alertPolicies/${name// /_}" ;;
  *"monitoring channels list"*) echo "projects/p/notificationChannels/1" ;;
  *"compute instances list"*) echo 1 ;;
  *"monitoring policies $STUB_HOW "*"--policy-from-file="*)
    file="${args##*--policy-from-file=}"
    name="$(sed -n 's/^displayName: "\(.*\)"$/\1/p' "${file%% *}")"
    case "$args" in
      *"policies create "*|*"policies update projects/p/alertPolicies/${name// /_} "*) echo "applied $name" >>"$STUB_LOG" ;;
    esac ;;
esac
"""


def _texts() -> dict[str, str]:
    texts = {
        str(path.relative_to(ROOT)): str(yaml.safe_load(path.read_text(encoding="utf-8"))["documentation"]["content"])
        for path in sorted(DEPLOY.glob("*-alerts/*.yaml"))
    }
    for path in sorted((ROOT / "infra").glob("*.tf")):
        for name, body in re.findall(
            r'^resource "google_monitoring_alert_policy" "(\w+)" \{\n(.*?)^\}', path.read_text(encoding="utf-8"), re.S | re.M
        ):
            # As it is written: what a ${...} in it stands for is not measured.
            block = re.search(r"^  documentation \{\n(.*?)^  \}", body, re.S | re.M)
            texts[f"{path.relative_to(ROOT)} {name}"] = block.group(1) if block else ""
    return texts


def test_every_alert_text_is_within_cloud_monitorings_limit() -> None:
    texts = _texts()
    for folder in ("clickhouse-alerts", "gateway-alerts", "spanner-alerts"):
        assert any(f"/{folder}/" in name for name in texts), folder
    assert any(name.startswith("infra/") and text for name, text in texts.items())
    assert {name: len(text) for name, text in texts.items() if len(text) > TEXT_LIMIT} == {}


def test_every_applied_policy_says_that_it_is_on() -> None:
    files = sorted(DEPLOY.glob("*-alerts/*.yaml"))
    assert files
    assert [path.name for path in files if yaml.safe_load(path.read_text(encoding="utf-8")).get("enabled") is not True] == []


def _run(
    tmp_path: Path, script: str, state: str, missing: bool = False, look_exit: int = 0
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "gcloud").write_text(STUB_GCLOUD, encoding="utf-8")
    (stub / "gcloud").chmod(0o755)
    log = tmp_path / "gcloud.log"
    log.touch()
    result = subprocess.run(  # noqa: S603 - the repo's own functions, fixed arguments
        [BASH, "-euo", "pipefail", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "PATH": f"{stub}:{os.environ['PATH']}",
            "SCRIPT_DIR": str(DEPLOY),
            "TMPDIR": str(tmp_path),
            "STUB_LOG": str(log),
            "STUB_MISSING": "1" if missing else "0",
            "STUB_HOW": "create" if missing else "update",
            "STUB_STATE": state,
            "STUB_LOOK_EXIT": str(look_exit),
        },
    )
    return result, log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("state", "on"),
    [
        ("True,,\n", True),
        (f"{OFF}\n", False),
        ("False,,\n", False),
        ("True,13,Recompilation failed.\n", False),
        ("", False),
        ("True,,\nTrue,,\n", False),
    ],
    ids=["on", "off with an error", "off", "on with an error", "none of that name", "two of that name"],
)
def test_a_policy_counts_as_on_only_when_enabled_and_valid(tmp_path: Path, state: str, on: bool) -> None:
    result, calls = _run(
        tmp_path, 'source "${SCRIPT_DIR}/_lib.sh"; require_alert_policy_on gc "A policy"; echo went on', state,
    )
    assert (result.returncode == 0) is on, result.stderr
    assert ("went on" in result.stdout) is on
    assert ('"A policy" is not on after it was applied' in result.stderr) is not on
    (asked,) = [call for call in calls if "(enabled,validity" in call]
    assert 'displayName="A policy"' in asked


def test_a_look_that_failed_is_no_sign_that_a_policy_is_on(tmp_path: Path) -> None:
    """What it printed before it failed may say so. `if` keeps `set -e` out of it,
    as the caller's own check does."""
    result, _ = _run(
        tmp_path, 'source "${SCRIPT_DIR}/_lib.sh"; if require_alert_policy_on gc "A policy"; then echo went on; fi',
        "True,,\n", look_exit=1,
    )
    assert "went on" not in result.stdout, result


@pytest.mark.parametrize(("apply", "state"), [(1, "True,,\n"), (1, f"{OFF}\n"), (0, f"{OFF}\n")])
@pytest.mark.parametrize("missing", [False, True], ids=["updated", "created"])
@pytest.mark.parametrize("name", ["spanner", "clickhouse"])
def test_the_other_scripts_stop_at_a_policy_that_is_off(
    tmp_path: Path, name: str, missing: bool, apply: int, state: str
) -> None:
    """A dry run changes nothing, so it does not ask."""
    source = (DEPLOY / f"{name}_reliability.sh").read_text(encoding="utf-8")
    functions = [
        match.group(0)
        for function in ("run", "source_gc", "ensure_alerts")
        if (match := re.search(rf"^{function}\(\) \{{\n.*?^\}}\n", source, re.S | re.M))
    ]
    result, calls = _run(
        tmp_path,
        "\n".join(
            [
                'source "${SCRIPT_DIR}/_lib.sh"',
                f"APPLY={apply} ALERT_EMAIL=a@example.com ALERT_CHANNEL_DISPLAY_NAME=c",
                *functions,
                "ensure_alerts projects/p/notificationChannels/1",
            ]
        ),
        state,
        missing,
    )
    policies = [
        yaml.safe_load(path.read_text(encoding="utf-8"))["displayName"]
        for path in sorted((DEPLOY / f"{name}-alerts").glob("*.yaml"))
    ]
    done = [
        "read " + call.split('displayName="')[1].split('"')[0] if "(enabled,validity" in call else call
        for call in calls if "(enabled,validity" in call or call.startswith("applied ")
    ]
    assert result.returncode == (1 if apply and state != "True,,\n" else 0), result.stderr
    if not apply:
        assert done == []
    else:
        looked_at = policies if state == "True,,\n" else policies[:1]
        assert done == [step for policy in looked_at for step in (f"applied {policy}", f"read {policy}")]
