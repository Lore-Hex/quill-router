"""Step 12's switch, mark lists, Go readers, and runbook gates.

With TR_FASTPATH_MARKED_HEARTBEATS on in scripts/deploy/rollout.sh, the routers
prepare to second-mark leased streams, send X-TR-Heartbeat-Refusal-By on
heartbeat refusals, and publish fastpath_heartbeat_mark_workspaces and
fastpath_heartbeat_mark_percent in the signed edge policy once either is set.
Every fast path node and the load generator must run a release whose edge
policy parser reads both members and whose front door SettleOf accepts Endpoint
(f2d71bb2e, #3802, or later).

These tests hold the deploy scripts, the pinned fleet release and HEAD's Go
readers, and the service allow-lists together, reusing the parsers of
tests/test_fastpath_marked_settles_fleet.py.
"""

from __future__ import annotations

import re
import runpy
from pathlib import Path

import pytest

from tests.test_fastpath_lists import resolved_lists
from tests.test_fastpath_marked_settles_fleet import _rollout_literal_bool, _structs, _taken
from tests.test_fastpath_p1 import _source_at

ROOT = Path(__file__).resolve().parents[1]
ROLLOUT = ROOT / "scripts" / "deploy" / "rollout.sh"
LISTS = ROOT / "scripts" / "deploy" / "fastpath_lists.sh"
EDGE_POLICY_GO = "fastpath/internal/routingsnapshot/edgepolicy.go"
FRONT_DOOR_GO = "fastpath/internal/frontdoor/frontdoor.go"
FASTPATH_TF = ROOT / "infra" / "fastpath.tf"

# Releases in infra/fastpath.tf older than f2d71bb2e (#3802), which lack
# step 12's edge-policy and SettleOf.Endpoint readers.
PRE_STEP_12_RELEASES = frozenset({
    "0be5c34b0694e9f03472729c422c01907bbc19e0",
    "81138674348a755ae0f6403ad1f63314c2302e9d",
    "f09be9f6d1650d1e917443682ade436f32ce85f6",
    "471976a3cab9f3516ca69dbf3c887110c6c679f6",
    "8e2c7e6117bf678a93a52836e8108487236eb143",
    "0a9419f019468072032e1ab501eba1b52c13c779",
})

STEP_12_POLICY_FIELDS = (
    ("FastpathHeartbeatMarkWorkspaces", "*[]string", '`json:"fastpath_heartbeat_mark_workspaces,omitempty"`'),
    ("FastpathHeartbeatMarkPercent", "*int64", '`json:"fastpath_heartbeat_mark_percent,omitempty"`'),
)
SETTLE_ENDPOINT_FIELD = r'^\tEndpoint\s+string `json:",omitempty"`$'


def _routers_mark_heartbeats(rollout: str) -> bool:
    return _rollout_literal_bool(rollout, "TR_FASTPATH_MARKED_HEARTBEATS")


def _comment_above(rollout: str, literal_line: str) -> str:
    """Return the contiguous comment block immediately above literal_line."""
    lines = rollout.splitlines()
    matches = [i for i, line in enumerate(lines) if line.strip() == literal_line]
    assert len(matches) == 1, matches
    idx = matches[0] - 1
    comment: list[str] = []
    while idx >= 0 and lines[idx].lstrip().startswith("#"):
        comment.append(lines[idx].lstrip().lstrip("#").strip())
        idx -= 1
    comment.reverse()
    return " ".join(comment)


def _assert_go_reads_step_12(edgepolicy_src: str, frontdoor_src: str, of: str) -> None:
    """EdgePolicy takes both second-mark policy members once each, and SettleOf
    takes Endpoint once."""
    ep_structs = dict(_structs(edgepolicy_src))
    assert "EdgePolicy" in ep_structs, f"{of}: EdgePolicy struct missing"
    ep_body = ep_structs["EdgePolicy"]
    ep_taken = _taken(ep_body)
    for field_name, go_type, tag in STEP_12_POLICY_FIELDS:
        pattern = rf"^\t{re.escape(field_name)}\s+{re.escape(go_type)}\s+{re.escape(tag)}$"
        assert len(re.findall(pattern, ep_body, re.MULTILINE)) == 1, (
            f"{of}: EdgePolicy missing {field_name} {go_type} {tag}"
        )
        json_name = re.search(r'json:"([^",]+)', tag)
        assert json_name is not None
        assert ep_taken.count(json_name.group(1).lower()) == 1, (
            f"{of}: EdgePolicy has another field taking {json_name.group(1)}"
        )

    fd_structs = dict(_structs(frontdoor_src))
    assert "SettleOf" in fd_structs, f"{of}: SettleOf struct missing"
    settle_body = fd_structs["SettleOf"]
    assert len(re.findall(SETTLE_ENDPOINT_FIELD, settle_body, re.MULTILINE)) == 1, (
        f"{of}: SettleOf missing Endpoint string `json:\",omitempty\"`"
    )
    assert _taken(settle_body).count("endpoint") == 1, (
        f"{of}: SettleOf has another field taking Endpoint"
    )


def test_the_switch_is_a_literal_once_with_its_comment() -> None:
    """TR_FASTPATH_MARKED_HEARTBEATS is a literal true once in rollout.sh, with
    a comment naming what it does, what it waits for, and the way back, and
    both second-mark lists in fastpath_lists.sh are in the one spelling the
    settle marks take. Whom they name is a change of its own, held by
    tests/test_fastpath_lists.py."""
    rollout = ROLLOUT.read_text(encoding="utf-8")
    assert _routers_mark_heartbeats(rollout) is True

    sample = '  "TR_FASTPATH_MARKED_HEARTBEATS=%s"\n'
    assert _routers_mark_heartbeats(sample % "true") is True
    assert _routers_mark_heartbeats(sample % "false") is False
    for wrong in (sample % "True", sample % "", sample % "true" + sample % "false", sample % "true" * 2, ""):
        with pytest.raises(AssertionError):
            _routers_mark_heartbeats(wrong)

    comment = _comment_above(rollout, '"TR_FASTPATH_MARKED_HEARTBEATS=true"')
    for required in (
        "second mark",
        "X-TR-Heartbeat-Refusal-By",
        "every node and the load generator",
        "step 12's readers",
        "f2d71bb2e",
        "TR_FASTPATH_HEARTBEAT_RULES",
        "TR_FASTPATH_MARKED_SETTLES",
        "Only trusted-router reads these three settings",
        "2 h 20 min",
        "false",
    ):
        assert required in comment, required

    lists = resolved_lists()
    forms = runpy.run_path(str(ROOT / "scripts" / "deploy" / "settle_drain_config.py"))["OPTIONAL_COPIED_MARKS"]
    workspaces_form = forms["TR_FASTPATH_SETTLE_MARK_WORKSPACES"][0]
    percent_form = forms["TR_FASTPATH_SETTLE_MARK_PERCENT"][0]
    assert re.fullmatch(workspaces_form, lists["TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES"])
    assert re.fullmatch(percent_form, lists["TR_FASTPATH_HEARTBEAT_MARK_PERCENT"])


def test_only_trusted_router_receives_the_heartbeat_mark_settings() -> None:
    """Only trusted-router (rollout.sh) reads TR_FASTPATH_MARKED_HEARTBEATS and
    the second-mark lists; no other deployed service script copies them, and
    every runtime caller in src/trusted_router sits on the router surface."""
    names = (
        "TR_FASTPATH_MARKED_HEARTBEATS",
        "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES",
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT",
    )
    rollout = ROLLOUT.read_text(encoding="utf-8")
    for name in names:
        assert f'"{name}=' in rollout, name

    for other in (
        ROOT / "scripts" / "deploy" / "settle_drain_config.py",
        ROOT / "scripts" / "deploy" / "settle_drain_worker.sh",
        ROOT / "scripts" / "deploy" / "public_surface.sh",
        ROOT / "scripts" / "deploy" / "fastpath_enabler_job.sh",
    ):
        text = other.read_text(encoding="utf-8")
        for name in names:
            assert name not in text, (other.name, name)

    # Every file in src/trusted_router reading these settings belongs to the
    # router surface (config, edge policy, marks, gateway).
    allowed_files = {
        "config.py",
        "edge_policy.py",
        "services/edge_policy_publisher.py",
        "services/fastpath_marks.py",
        "services/fastpath_shares.py",
        "routes/internal/gateway.py",
    }
    src_root = ROOT / "src" / "trusted_router"
    found_files: set[str] = set()
    pattern = re.compile(r"\b(?:fastpath_marked_heartbeats|fastpath_heartbeat_mark_\w+|fastpath_marks_heartbeats_of)\b")
    for path in sorted(src_root.rglob("*.py")):
        if pattern.search(path.read_text(encoding="utf-8")):
            found_files.add(path.relative_to(src_root).as_posix())
    assert found_files == allowed_files


def test_the_pinned_release_and_tree_read_step_12_policy_and_settle_endpoint() -> None:
    """While TR_FASTPATH_MARKED_HEARTBEATS is on, HEAD and the pinned release
    must carry step 12's edge-policy and SettleOf.Endpoint readers, and the pin
    must not be a pre-step-12 commit."""
    if not _routers_mark_heartbeats(ROLLOUT.read_text(encoding="utf-8")):
        return

    edgepolicy_head = (ROOT / EDGE_POLICY_GO).read_text(encoding="utf-8")
    frontdoor_head = (ROOT / FRONT_DOOR_GO).read_text(encoding="utf-8")
    _assert_go_reads_step_12(edgepolicy_head, frontdoor_head, "HEAD")

    # Verify the Go reader checker fails when either policy member or Endpoint is missing or shadowed.
    with pytest.raises(AssertionError, match="FastpathHeartbeatMarkWorkspaces"):
        _assert_go_reads_step_12(
            edgepolicy_head.replace("FastpathHeartbeatMarkWorkspaces", "RemovedField"),
            frontdoor_head,
            "missing-ws",
        )
    with pytest.raises(AssertionError, match="FastpathHeartbeatMarkPercent"):
        _assert_go_reads_step_12(
            edgepolicy_head.replace("FastpathHeartbeatMarkPercent", "RemovedField"),
            frontdoor_head,
            "missing-pct",
        )
    with pytest.raises(AssertionError, match="SettleOf missing Endpoint"):
        _assert_go_reads_step_12(
            edgepolicy_head,
            frontdoor_head.replace('\tEndpoint string `json:",omitempty"`', "\tRemoved string"),
            "missing-endpoint",
        )
    with pytest.raises(AssertionError, match="another field taking Endpoint"):
        _assert_go_reads_step_12(
            edgepolicy_head,
            frontdoor_head.replace(
                '\tEndpoint string `json:",omitempty"`',
                '\tDup int `json:"endpoint"`\n\tEndpoint string `json:",omitempty"`',
            ),
            "shadowed-endpoint",
        )

    # Confirm the Python publishers send the exact names Go declares.
    publisher = (ROOT / "src" / "trusted_router" / "services" / "edge_policy_publisher.py").read_text(encoding="utf-8")
    assert '"fastpath_heartbeat_mark_workspaces"' in publisher
    assert '"fastpath_heartbeat_mark_percent"' in publisher
    # The settle's own body names the endpoint, not only the heartbeat's.
    fd_client = (ROOT / "src" / "trusted_router" / "services" / "fastpath_frontdoor.py").read_text(encoding="utf-8")
    settle_start = fd_client.index("\n    def settle(\n")
    settle_end = re.search(r"\n    (?:async )?def |\n(?:def|class) ", fd_client[settle_start + 1:])
    assert settle_end is not None
    settle_body = fd_client[settle_start:settle_start + 1 + settle_end.start()]
    assert 'body["Endpoint"] = endpoint' in settle_body

    # Verify infra/fastpath.tf pins a release in fastpath_release_digests that is not pre-step-12.
    tf = FASTPATH_TF.read_text(encoding="utf-8")
    pinned = re.findall(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"$', tf, re.MULTILINE)
    assert len(pinned) == 1, pinned
    sha = pinned[0]
    assert sha not in PRE_STEP_12_RELEASES, f"pinned release {sha[:9]} predates step 12 readers"
    assert f'"{sha}" = {{' in tf, f"pinned release {sha[:9]} missing from fastpath_release_digests"

    # The pinned commit's own Go sources, fetched when the checkout is shallow.
    _assert_go_reads_step_12(_source_at(sha, EDGE_POLICY_GO), _source_at(sha, FRONT_DOOR_GO), f"pinned {sha[:9]}")
