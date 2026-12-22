"""Step 12's switch, mark lists, Go readers, and runbook gates.

With TR_FASTPATH_MARKED_HEARTBEATS on in scripts/deploy/rollout.sh, the routers
prepare to second-mark leased streams, send X-TR-Heartbeat-Refusal-By on
heartbeat refusals, and publish fastpath_heartbeat_mark_workspaces and
fastpath_heartbeat_mark_percent in the signed edge policy once either is set.
Every fast path node and the load generator must run a release whose edge
policy parser reads both members and whose front door SettleOf accepts Endpoint
(f2d71bb2e, #3802, or later; docs/runbooks/fastpath-deploy.md, "Marking
heartbeats").

These tests hold the deploy scripts, the pinned fleet release and HEAD's Go
readers, the service allow-lists, and the runbooks' gate sentences and commands
together, reusing the parsers of tests/test_fastpath_marked_settles_fleet.py
and tests/test_fastpath_close_off.py.
"""

from __future__ import annotations

import re
import runpy
import subprocess
from pathlib import Path

import pytest

from tests.test_fastpath_close_off import as_the_shell_reads
from tests.test_fastpath_lists import resolved_lists
from tests.test_fastpath_marked_settles_fleet import _rollout_literal_bool, _structs, _taken

ROOT = Path(__file__).resolve().parents[1]
ROLLOUT = ROOT / "scripts" / "deploy" / "rollout.sh"
LISTS = ROOT / "scripts" / "deploy" / "fastpath_lists.sh"
DEPLOY_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"
ALERTS_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-alerts.md"
COUNTS_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-terminal-counts.md"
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


def _marking_heartbeats_section(runbook: str) -> str:
    start = runbook.index("## Marking heartbeats\n")
    end = runbook.index("\n## Holds: ", start)
    return runbook[start:end]


def test_the_switch_is_a_literal_once_with_comment_and_nobody_marked() -> None:
    """TR_FASTPATH_MARKED_HEARTBEATS is a literal true once in rollout.sh, with
    a comment naming what it does, what it waits for, and the way back, and
    both second-mark lists in fastpath_lists.sh mark nobody."""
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
    assert lists["TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES"] == ""
    assert lists["TR_FASTPATH_HEARTBEAT_MARK_PERCENT"] == "0"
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
    fd_client = (ROOT / "src" / "trusted_router" / "services" / "fastpath_frontdoor.py").read_text(encoding="utf-8")
    assert 'body["Endpoint"] = endpoint' in fd_client

    # Verify infra/fastpath.tf pins a release in fastpath_release_digests that is not pre-step-12.
    tf = FASTPATH_TF.read_text(encoding="utf-8")
    pinned = re.findall(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"$', tf, re.MULTILINE)
    assert len(pinned) == 1, pinned
    sha = pinned[0]
    assert sha not in PRE_STEP_12_RELEASES, f"pinned release {sha[:9]} predates step 12 readers"
    assert f'"{sha}" = {{' in tf, f"pinned release {sha[:9]} missing from fastpath_release_digests"

    # When the pinned commit exists in the local git object store (never fetching
    # over the network), check its exact Go sources too.
    has_commit = subprocess.run(  # noqa: S603 - local git object check, no network
        ["git", "-C", str(ROOT), "cat-file", "-e", f"{sha}^{{commit}}"],  # noqa: S607
        capture_output=True, check=False,
    )
    if has_commit.returncode == 0:
        pinned_ep = subprocess.run(  # noqa: S603 - local git show of pinned Go file
            ["git", "-C", str(ROOT), "show", f"{sha}:{EDGE_POLICY_GO}"],  # noqa: S607
            capture_output=True, text=True, check=True,
        ).stdout
        pinned_fd = subprocess.run(  # noqa: S603 - local git show of pinned Go file
            ["git", "-C", str(ROOT), "show", f"{sha}:{FRONT_DOOR_GO}"],  # noqa: S607
            capture_output=True, text=True, check=True,
        ).stdout
        _assert_go_reads_step_12(pinned_ep, pinned_fd, f"pinned {sha[:9]}")


def test_the_runbook_states_step_12_prerequisites_sizes_gate_and_rollback() -> None:
    """docs/runbooks/fastpath-deploy.md has 'Marking heartbeats' with every
    prerequisite, size, gate sentence, invariant, rollback step, and reviewed
    shell command."""
    runbook = DEPLOY_RUNBOOK.read_text(encoding="utf-8")
    section = _marking_heartbeats_section(runbook)
    flat = " ".join(section.split())

    for sentence in (
        "The policy's second mark list reaches every node before the routers publish it.",
        "Every node and the load generator run a release with step 12's readers (`f2d71bb2e`, `#3802`, or later)",
        "Only `trusted-router` (the four regions in `TR_CONTROL_PLANE_REGIONS`) reads these three settings",
        "one workspace by name and then a tenth (`10`, with the name kept, requiring `TR_FASTPATH_SETTLE_MARK_PERCENT=100`) in the first day, and all (`100`) in the second day.",
        "At every size, a hundredth of the marked stream authorizations that step 12 would give the second mark is left with `lease_mark = 'settle'` on Python's row path as the reference",
        "The first two sizes share a day only if the tenth begins in the day's first twelve hours.",
        "It exits 0 only when every heartbeat that arrived in its day has its end and none ended `failed` or `differs`",
        "at least 1,000 heartbeats (and half the mean of up to seven earlier days) were compared.",
        "at least 1,000 second-marked heartbeats ended as `heartbeat_marked` strictly within `[S, E)` (`served >= 1000`) and at least 10 step-12 held-back heartbeats were compared strictly within `[S, E)` (`held_back_compared >= 10`).",
        "`apart.txt` names each stream with a heartbeat that ended `no_verdict`, `decided`, `other_sequence`, or `not_asked`.",
        "no later than its hold's `end_of_life` plus 15 minutes",
        "no later than `expiry` plus 2 hours 31 minutes (`MaxLife` 2 h 20 m plus `Grace` 1 m plus `DrainOverdue` 10 m).",
        "**While any stream is second-marked**, all of these hold",
        "To stop in a hurry, set `TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES=\"\"` and `TR_FASTPATH_HEARTBEAT_MARK_PERCENT=\"0\"` in `scripts/deploy/fastpath_lists.sh` and deploy `trusted-router` to every region.",
        "`TR_FASTPATH_MARKED_HEARTBEATS` and the routers' step 12 code go back only once every live second-marked stream has finished, up to 2 h 20 min.",
        "Unmark first",
        "cmp hb-serving.txt hb-serving-after.txt",
    ):
        assert sentence in flat, sentence

    blocks = re.findall(r"^ *```bash\n(.*?)^ *```$", section, re.MULTILINE | re.DOTALL)

    # Check the four-region TR_FASTPATH_MARKED_HEARTBEATS rollout gate loop.
    [switch_loop] = [b for b in blocks if 'v["name"]=="TR_FASTPATH_MARKED_HEARTBEATS"' in b]
    for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1"):
        assert f"trusted-router/{region}" in switch_loop
    assert "trusted-router-settle-drain" not in switch_loop

    # Check both fail-closed logging reads (limit check before accepting output).
    [rules_log] = [b for b in blocks if "> hb_rules.txt" in b]
    assert '&& test "$(wc -l < hb_rules.txt)" -lt 200000' in rules_log
    assert "metric=heartbeat_rules" in rules_log
    assert "fastpath.heartbeat_rules_apart" in rules_log
    assert "fastpath.heartbeat_rules_differ" in rules_log
    [served_log] = [b for b in blocks if "> hb_served.txt" in b]
    assert '&& test "$(wc -l < hb_served.txt)" -lt 200000' in served_log

    # Check gate-day and size comparison_day.py invocations.
    [day_cmd] = [b for b in blocks if "comparison_day.py --of heartbeat \\" in b]
    assert "--apart apart.txt hb_rules.txt" in day_cmd
    [size_cmd] = [b for b in blocks if "comparison_day.py --of heartbeat --size" in b]
    assert "--end " in size_cmd and "--apart apart.txt hb_rules.txt" in size_cmd

    # Check the two heartbeat-apart Spanner queries (both PK seeks, low priority, JSON) and runner.
    [auths_sql] = [b for b in blocks if "> apart-auths-1.json" in b]
    assert as_the_shell_reads(auths_sql) == [
        "gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \\",
        "--project=quill-cloud-proxy --priority=low --timeout=30s --format=json \\",
        '--sql="SELECT a.authorization_id, a.workspace_id, a.lease_id, '
        "JSON_VALUE(a.payload, '$.fastpath_envelope') AS fastpath_envelope, "
        "JSON_VALUE(a.payload, '$.fastpath_end_of_life') AS fastpath_end_of_life, "
        "l.state, l.close_kind, l.expiry, l.closed_at FROM tr_gateway_authorization a "
        "LEFT JOIN tr_lease l ON l.workspace_id = a.workspace_id AND l.lease_id = a.lease_id "
        "WHERE a.authorization_id IN ('AUTH1', 'AUTH2')\" \\",
        "> apart-auths-1.json",
    ]
    [winners_sql] = [b for b in blocks if "> apart-winners-1.json" in b]
    assert as_the_shell_reads(winners_sql) == [
        "gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \\",
        "--project=quill-cloud-proxy --priority=low --timeout=30s --format=json \\",
        '--sql="SELECT l.workspace_id, l.lease_id, p.commit_version, p.work_done_at, '
        "JSON_VALUE(w, '$.a') AS lease_auth, JSON_VALUE(w, '$.kind') AS kind FROM tr_lease l "
        "LEFT JOIN tr_lease_winners p ON p.workspace_id = l.workspace_id AND p.lease_id = l.lease_id "
        "LEFT JOIN UNNEST(JSON_QUERY_ARRAY(SAFE_CONVERT_BYTES_TO_STRING(p.pack), '$.winners')) AS w "
        "WHERE (l.workspace_id = 'WS1' AND l.lease_id = 'LEASE1') "
        "OR (l.workspace_id = 'WS2' AND l.lease_id = 'LEASE2')\" \\",
        "> apart-winners-1.json",
    ]
    [apart_cmd] = [b for b in blocks if "close_off.py heartbeat-apart" in b]
    assert "--apart apart.txt" in apart_cmd and "--auths apart-auths-1.json" in apart_cmd
    assert "--winners apart-winners-1.json" in apart_cmd

    # Check the open_second_marked index query.
    [open_sql] = [b for b in blocks if "AS open_second_marked" in b]
    assert as_the_shell_reads(open_sql) == [
        "gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \\",
        "--project=quill-cloud-proxy --priority=low --timeout=10s \\",
        '--sql="SELECT COUNT(*) AS open_second_marked FROM '
        "tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_mark} "
        "WHERE lease_mark = 'settle,hb' AND settled = FALSE\"",
    ]

    # Check the four-region instances_left.py gate command for rollback.
    [inst_cmd] = [b for b in blocks if "instances_left.py" in b]
    inst_lines = as_the_shell_reads(inst_cmd)
    assert any(
        'resource.labels.service_name="trusted-router"' in line for line in inst_lines
    )
    assert inst_lines[-1] == (
        '| python3 scripts/fastpath/instances_left.py --serving hb-serving.txt --expect 4 '
        '--after "$DEPLOYED" --start "$START" --end "$END"'
    )


def test_the_alerts_and_counts_runbooks_document_step_12_lines() -> None:
    """docs/runbooks/fastpath-terminal-counts.md and fastpath-alerts.md document
    the new fields and lines step 12 adds."""
    counts_flat = " ".join(COUNTS_RUNBOOK.read_text(encoding="utf-8").split())
    for phrase in (
        "heartbeat_marked",
        "held_back={\"<word>\":<n>,...}",
        "fastpath_marks.heartbeat_held_back_of",
        "comparison_day.py --of heartbeat --size",
        "seq=<0|1|2-9|10+|lease>",
        "`seq=lease`",
        "For a second-marked stream (`lease_mark = 'settle,hb'`, step 12)",
    ):
        assert phrase in counts_flat, phrase

    alerts_flat = " ".join(ALERTS_RUNBOOK.read_text(encoding="utf-8").split())
    for phrase in (
        "On a second-marked stream (`lease_mark = 'settle,hb'`, step 12)",
        "expected refusal and does not log this line",
        "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES",
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT",
        "For second-marked streams (`lease_mark = 'settle,hb'`, step 12), `leased_wire` records `seq=lease`",
    ):
        assert phrase in alerts_flat, phrase
