"""The internal port's credential check as the node is started with it: the
startup script passes -door-auth from the instance attribute fastpath-door-auth
alone, absent by default, requires fastpath-edge-token-secret for count and
require, and refuses a value the release would not take before it writes the
unit."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_fastpath_p1 import _command_flags, _source_at

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "infra" / "fastpath_node_startup.sh.tftpl"
TF = ROOT / "infra" / "fastpath.tf"

# The pinned-source check may fetch into the same shallow checkout.
pytestmark = pytest.mark.xdist_group("fastpath-pinned-source")


def _run_door_auth_block(
    value: str | None,
    *,
    edge_ref: str = "projects/p/secrets/s/versions/1",
) -> subprocess.CompletedProcess[str]:
    script = SCRIPT.read_text(encoding="utf-8")
    start = script.index('door_auth="$(attribute fastpath-door-auth)"')
    block = script[start:script.index("\nfi\n", start) + len("\nfi\n")]
    # Rendered as it stands: the block has no template interpolation.
    assert "${" not in block and "%{" not in block
    stub = (
        'attribute() { printf "%s" "${A_DOOR_AUTH:-}"; }\n'
        "systemd-cat() { cat >&2; }\n"
        f'edge_token_secret="{edge_ref}"\n'
    )
    env = {"PATH": "/usr/bin:/bin", **({"A_DOOR_AUTH": value} if value is not None else {})}
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(  # noqa: S603 - bash on the repository's own script
        [bash, "-c", "set -euo pipefail\n" + stub + block + 'printf "%s" "$door_auth_flags"'],
        capture_output=True, text=True, env=env, check=False,
    )


def test_absent_the_unit_passes_no_door_auth_flag() -> None:
    for value in (None, ""):
        for ref in ("", "projects/p/secrets/s/versions/1"):
            ran = _run_door_auth_block(value, edge_ref=ref)
            assert ran.returncode == 0 and ran.stdout == "", (value, ref, ran.stderr)


def test_off_count_or_require_pass_as_the_flag() -> None:
    for value in ("off", "count", "require"):
        ran = _run_door_auth_block(value)
        assert ran.returncode == 0, (value, ran.stderr)
        assert ran.stdout.split() == ["-door-auth", value]
    # off needs no edge token secret.
    ran = _run_door_auth_block("off", edge_ref="")
    assert ran.returncode == 0 and ran.stdout.split() == ["-door-auth", "off"], ran.stderr


def test_count_or_require_without_edge_token_secret_stops_the_script() -> None:
    for value in ("count", "require"):
        ran = _run_door_auth_block(value, edge_ref="")
        assert ran.returncode == 1, (value, ran.stdout)
        assert "fastpath-door-auth count or require needs fastpath-edge-token-secret" in ran.stderr, (value, ran.stderr)


def test_a_value_the_release_would_refuse_stops_the_script() -> None:
    for value in ("on", "Count", "REQUIRE", "true", "1", " count", "count ", "count -roles auditor",
                  "count\n-roles x", "x\ncount", "log", "close"):
        ran = _run_door_auth_block(value)
        assert ran.returncode == 1, (value, ran.stdout)
        assert "fastpath-door-auth is off, count, require, or absent" in ran.stderr, (value, ran.stderr)


def test_the_flag_waits_for_the_attribute_and_a_release_that_takes_it() -> None:
    """The unit passes -door-auth only from instance metadata; HEAD's command
    takes it, and once Terraform sets the attribute the pinned release must
    take it too: a flag it does not take stops the node before either role
    starts."""
    script = SCRIPT.read_text(encoding="utf-8")
    unit_line = re.search(r"^  -subscriptions auditor,stager \$edge_flags \$snapshot_flags( \$\w+)*$", script, re.M)
    assert unit_line and "$door_auth_flags" in unit_line.group(0).split(), unit_line
    head = _command_flags((ROOT / "fastpath" / "cmd" / "fastpath" / "main.go").read_text(encoding="utf-8"))
    assert "door-auth" in head
    tf = TF.read_text(encoding="utf-8")
    local = re.findall(r'^\s*fastpath_door_auth\s*=\s*"([^"]*)"$', tf, re.M)
    assert len(local) == 1, local
    assert "local.fastpath_door_auth_metadata," in tf
    if local[0]:
        assert local[0] in {"off", "count", "require"}, local[0]
        pinned = re.search(r'fastpath_release\s*=\s*"([0-9a-f]{40})"', tf)
        assert pinned
        taken = _command_flags(_source_at(pinned.group(1), "fastpath/cmd/fastpath/main.go"))
        assert "door-auth" in taken


def test_the_runbook_names_the_rollout_steps_and_way_back() -> None:
    deploy = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = deploy[deploy.index("\n## Requiring a credential on the internal port\n"):]
    section = section[:section.index("\n## ", 1)] if "\n## " in section[1:] else section
    for needed in (
        "X-TR-Fastpath-Door",
        'fastpath_door_auth = "count"',
        'fastpath_door_auth = "require"',
        'fastpath_door_auth = ""',
        "fastpath.door_unauthenticated",
        "sudo google_metadata_script_runner startup",
        "-door-auth count",
        "-door-auth require",
        "-door-credential-file",
        "gcloud logging read",
        "trustedrouter-internal-gateway-token",
    ):
        assert needed in section, needed
