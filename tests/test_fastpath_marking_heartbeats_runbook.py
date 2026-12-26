"""Runbook checks for step 12's "Marking heartbeats" procedure, alerts, and
terminal counts.

Holds docs/runbooks/fastpath-deploy.md ("Marking heartbeats"),
docs/runbooks/fastpath-alerts.md, and docs/runbooks/fastpath-terminal-counts.md
to the prerequisites, sizes, gate commands, latency checks,
load generator verification, and unconditional rollback census required by
docs/design/fast-admission-terminals.md (sections 4.1, 4.6, 5.2, 8, and 8.1).
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"
ALERTS_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-alerts.md"
COUNTS_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-terminal-counts.md"


def _section(text: str, heading: str) -> str:
    """Return one top-level (##) markdown section up to the next ## heading."""
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match is not None, f"missing section ## {heading}"
    return match.group(1)


def _subsection(section: str, heading: str) -> str:
    """Return one ### subsection inside a section up to the next ### heading."""
    match = re.search(rf"^### {re.escape(heading)}\n(.*?)(?=^### |\Z)", section, re.MULTILINE | re.DOTALL)
    assert match is not None, f"missing subsection ### {heading}"
    return match.group(1)


def _bash_blocks(text: str) -> list[str]:
    return re.findall(r"^ *```bash\n(.*?)^ *```$", text, re.MULTILINE | re.DOTALL)


def test_marking_heartbeats_prerequisites_step_11_and_loadgen_check() -> None:
    """Prerequisites require step 12 readers on serving nodes, a separate
    artifact check for the load generator's installed files, step 8/9/11 live
    and complete, the reference-difference alert applied, and step 12's gate
    day taken during step 11 with section 4.6 latency checks."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Marking heartbeats")
    prereqs = section.split("**Then mark**", 1)[0]
    flat = " ".join(prereqs.split())

    for required in (
        "f2d71bb2e",
        "fastpath_heartbeat_mark_workspaces",
        "fastpath_heartbeat_mark_percent",
        "SettleOf.Endpoint",
        "TR_FASTPATH_HEARTBEAT_FIELDS=true",
        "TR_FASTPATH_HEARTBEAT_RULES=true",
        "TR_FASTPATH_FULL_RECORD=true",
        "TR_FASTPATH_MARKED_SETTLES=true",
        "TR_FASTPATH_SETTLE_FOLLOWUPS=true",
        "TR_FASTPATH_EDGE_SETTLES=true",
        "TR_FASTPATH_EDGE_SETTLE_PERCENT=100",
        "Step 11",
        "TR_FASTPATH_MARKED_HEARTBEATS=true",
        "X-TR-Heartbeat-Refusal-By",
        "infra/fastpath_control_plane_alerts.tf",
        "fastpath.heartbeat_rules_differ",
        "begun at the S of step 11's size of all or later",
        "never while step 11 is still off",
        "reservation's longest life",
        "section 4.6",
        "99 percent",
        "30 seconds",
        "over_2m",
        "untimed",
    ):
        assert required in flat, required

    # Load generator artifact verification is its own bash block checking the
    # three files infra/fastpath.tf installs, without calling systemctl fastpath.
    blocks = _bash_blocks(prereqs)
    loadgen_blocks = [b for b in blocks if "load-mix.json" in b]
    assert len(loadgen_blocks) == 1, loadgen_blocks
    lg = loadgen_blocks[0]
    for artifact in ("/opt/fastpath/release", "SHA256SUMS", "loadgen", "fastpathwatch", "load-mix.json", "sha256sum -c"):
        assert artifact in lg, artifact
    assert "systemctl" not in lg and "/opt/fastpath/fastpath" not in lg

    # Four-region active revision check for TR_FASTPATH_MARKED_HEARTBEATS is present.
    router_blocks = [b for b in blocks if "TR_FASTPATH_MARKED_HEARTBEATS" in b]
    assert len(router_blocks) == 1
    for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1"):
        assert f"trusted-router/{region}" in router_blocks[0]


def test_marking_heartbeats_sizes_and_gate_commands() -> None:
    """Sizes are a tenth and then all, each a window of four hours or more, with
    section 4.6 latency checks, admission-hour
    held-back counts, safe primary-key/indexed Spanner queries, pack and winner
    coverage columns, and --comparison binding on heartbeat-apart."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Marking heartbeats")
    gate = _subsection(section, "Closing off a heartbeat gate day, or a size")
    sizes_part = section.split("**Then mark**", 1)[1].split("### Closing off", 1)[0]
    flat_sizes = " ".join(sizes_part.split())
    flat_gate = " ".join(gate.split())

    for required in (
        "a tenth (`10`), and then all (`100`), with a half (`50`) between them when the tenth has too few",
        "a tenth with a hundred verdicts or more in its day is read with `--size --tenth`",
        "The next size is then a half, and not all, and is read without `--tenth`",
        "No size is one workspace by name",
        "four hours or more of the standing comparison (section 8.1 of the design)",
        "no size begins before the window of the one before it is closed off",
        "E is four hours or more after S and a day at most",
        "One that has too few after a day gets a later S",
        "A window with fewer gets a later E",
        "TR_FASTPATH_SETTLE_MARK_PERCENT=100",
        "fastpath_shares.held_back(authorization_id, 12)",
        "<word>@YYYY-MM-DDTHH",
        "at least 60 seconds after S",
        "HELD_BACK_CLOCK_SKEW_MS",
        "12:00",
        "each before the next one begins and that of all before step 14",
        "the list at its end included",
        "That list holds then too, for as long as a stream is second-marked",
        "1,000",
        "at least 10",
    ):
        assert required in flat_sizes, required
    assert "UTC hours at or after S" not in flat_sizes
    assert not re.search(r"\b(?:first|second|next|24-hour) (?:day|coverage)\b|\bDay [12]\b", flat_sizes)
    assert "day that counts" not in flat_gate and "the day or size" not in flat_gate

    for required in (
        "comparison_day.py --of heartbeat",
        "--size",
        "--end",
        "--served hb_served.txt",
        "--apart apart.txt",
        "> hb-comparison.json",
        "apart_sha256",
        "deadline_passed",
        "at least 60 seconds after S and before E",
        "[S + 60s, E)",
        "12:00",
        "close_off.py heartbeat-apart --start 2026-12-28T10:30:00Z",
        "--end 2026-12-29T10:30:00Z --comparison hb-comparison.json",
        "lease_commit_version",
        "holds_listed_seq",
        "boundary_seq",
        "gap_seq",
        "drain_auth_count",
        "holds_listed_seq IS NULL",
        "payload_lease_mark",
        "idempotency_key",
        "pack_count",
        "hold_count",
        "tr_lease_hold",
        "winner_count",
        "p.pack",
        "drain_reap",
        "drain_auth",
        "undecided drain terminal",
        "any reap rows in `tr_lease_drain`",
        "all `kind = 'reap'` drain rows",
        "snapshot_owner_seq = 0",
        "decodePackStrict",
        "marks.Admission",
        "gwauth.EndOfLifeText",
        "heartbeat_divergence",
        "fastpath.heartbeat_rules_differ",
        "Section 4.6 latency checks",
        "FORCE_INDEX=tr_gateway_authorization_by_mark",
        "lease_mark = 'settle,hb' AND settled = FALSE",
        "seq=lease",
    ):
        assert required in flat_gate, required
    assert "UTC hours within `[S, E)`" not in flat_gate
    assert "any zero-reap rows in `tr_lease_drain`" not in flat_gate

    # Every Spanner query in the gate section uses low priority and seeks by
    # primary key or a named index.
    spanner_blocks = [b for b in _bash_blocks(gate) if "gcloud spanner databases execute-sql" in b]
    assert len(spanner_blocks) == 3, spanner_blocks
    for block in spanner_blocks:
        assert "--priority=low" in block, block
        assert "--timeout=" in block, block
        assert "LIKE" not in block and "REGEXP_CONTAINS" not in block, block
    assert "WHERE a.authorization_id IN (" in spanner_blocks[0]
    assert "WITH leases AS (" in spanner_blocks[1]
    assert "FROM tr_lease WHERE (workspace_id = " in spanner_blocks[1]
    assert "holds_listed_seq" in spanner_blocks[1]
    assert "l.holds_listed_seq" in spanner_blocks[1]
    assert "CAST(NULL AS INT64) AS holds_listed_seq" in spanner_blocks[1]
    assert "l.boundary_seq" in spanner_blocks[1]
    assert "l.gap_seq" in spanner_blocks[1]
    assert "CAST(NULL AS INT64) AS boundary_seq" in spanner_blocks[1]
    assert "CAST(NULL AS INT64) AS gap_seq" in spanner_blocks[1]
    assert "COUNT(DISTINCT d2.authorization_id)" in spanner_blocks[1]
    assert "AS drain_auth_count" in spanner_blocks[1]
    assert "'drain_auth' AS row_kind" in spanner_blocks[1]
    assert "LEFT JOIN tr_lease_winners p" in spanner_blocks[1]
    assert "JOIN tr_lease_drain d" in spanner_blocks[1]
    assert "WHERE d.kind = 'reap'" in spanner_blocks[1]
    assert "JOIN tr_lease_hold h" in spanner_blocks[1]
    assert "AS hold_count" in spanner_blocks[1]
    assert "'hold' AS row_kind" in spanner_blocks[1]
    assert "snapshot_owner_seq = 0" not in spanner_blocks[1]
    assert "FORCE_INDEX=tr_gateway_authorization_by_mark" in spanner_blocks[2]


def test_marking_heartbeats_close_off_examples_match_comparison_windows() -> None:
    """Every heartbeat comparison_day.py example (day and size) in step 2 has a
    close_off.py heartbeat-apart example in step 3 with the exact same window."""
    import datetime as dt
    import shlex

    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Marking heartbeats")
    gate = _subsection(section, "Closing off a heartbeat gate day, or a size")
    blocks = _bash_blocks(gate)

    comp_windows: list[tuple[str, str]] = []
    apart_windows: list[tuple[str, str]] = []
    for block in blocks:
        tokens = shlex.split(block.replace("\\\n", " "))
        if "scripts/fastpath/comparison_day.py" in tokens:
            start = tokens[tokens.index("--start") + 1]
            if "--end" in tokens:
                end = tokens[tokens.index("--end") + 1]
            else:
                end = (
                    dt.datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
                    + dt.timedelta(hours=24)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
            comp_windows.append((start, end))
        elif "scripts/fastpath/close_off.py" in tokens and "heartbeat-apart" in tokens:
            start = tokens[tokens.index("--start") + 1]
            end = tokens[tokens.index("--end") + 1]
            apart_windows.append((start, end))

    assert comp_windows == [
        ("2026-12-28T10:30:00Z", "2026-12-29T10:30:00Z"),
        ("2026-12-28T10:30:00Z", "2026-12-28T16:30:00Z"),
    ]
    assert apart_windows == comp_windows


def test_marking_heartbeats_size_example_uses_size_specific_log_and_served_cutoffs() -> None:
    """The six-hour size example ending at 16:30 exports its own logs through
    16:42 and served timestamps before 16:30 instead of reusing the full-day
    export, because comparison_day.py takes each process's first complete
    post-end line."""
    import shlex

    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Marking heartbeats")
    gate = _subsection(section, "Closing off a heartbeat gate day, or a size")
    blocks = _bash_blocks(gate)

    size_rules_blocks = [
        b for b in blocks
        if "gcloud logging read" in b and "hb_rules_size.txt" in b
    ]
    size_served_blocks = [
        b for b in blocks
        if "gcloud logging read" in b and "hb_served_size.txt" in b
    ]
    assert len(size_rules_blocks) == 1, size_rules_blocks
    assert len(size_served_blocks) == 1, size_served_blocks
    assert 'timestamp>="2026-12-28T10:10:00Z" AND timestamp<="2026-12-28T16:42:00Z"' in size_rules_blocks[0]
    assert 'timestamp>="2026-12-28T10:30:00Z" AND timestamp<"2026-12-28T16:30:00Z"' in size_served_blocks[0]

    size_comp_blocks = [
        b for b in blocks
        if "scripts/fastpath/comparison_day.py" in b and "--size" in b
    ]
    assert len(size_comp_blocks) == 1, size_comp_blocks
    tokens = shlex.split(size_comp_blocks[0].replace("\\\n", " "))
    assert tokens[tokens.index("--served") + 1] == "hb_served_size.txt"
    assert "hb_rules_size.txt" in tokens
    assert "hb_rules.txt" not in tokens and "hb_served.txt" not in tokens


def test_marking_heartbeats_documents_mid_minute_size_windows_denominator_and_delayed_work() -> None:
    """Step 4 documents covering windows for a size starting mid-minute, the
    timed-full-record denominator (never --of), and closing off delayed work
    past E via age/waiting through window_of(R)."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Marking heartbeats")
    gate = _subsection(section, "Closing off a heartbeat gate day, or a size")
    flat_gate = " ".join(gate.split())

    for required in (
        "Check section 4.6 latency bounds and include delayed work.",
        "close_off.py age --end E age.json",
        "close_off.py waiting",
        "undecided = 0",
        "still_waiting = 0",
        "floor_10m(S)",
        "window_of(R)",
        "10:32:17Z",
        "Do not use `--of` for a heartbeat size",
        "timed - short_timed",
        "ceil_10m(S)",
        "floor_10m(E)",
        "close_off.py windows --from 2026-12-28T10:32:17Z",
        "--size-end 2026-12-28T16:32:17Z",
    ):
        assert required in flat_gate, required


def test_marking_heartbeats_rollback_requires_unconditional_census_and_fresh_zero_check() -> None:
    """Rollback unmarks first, unconditionally runs the applied lease census
    with -yes, requires a fresh zero-open-row check after the census before
    turning TR_FASTPATH_MARKED_HEARTBEATS off or reverting either reader, names
    both tests holding the switch, and checks instances_left."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Marking heartbeats")
    rollback = _subsection(section, "Stopping heartbeat marks, and going back")
    flat = " ".join(rollback.split())

    # The census must never be conditional on downgrading Go.
    assert "If any Go node is also going back" not in flat

    for required in (
        'TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES=""',
        'TR_FASTPATH_HEARTBEAT_MARK_PERCENT="0"',
        "lease census with `-yes`",
        "whether rolling back only Python, only Go, or both",
        "After the applied census exits 0",
        "fresh read that `open_second_marked`",
        "TR_FASTPATH_MARKED_HEARTBEATS=false",
        "tests/test_fastpath_lists.py",
        "tests/test_fastpath_marked_heartbeats_fleet.py",
        "instances_left.py --serving hb-serving.txt --expect 4",
        "cmp hb-serving.txt hb-serving-after.txt",
        "either reader go back",
    ):
        assert required in flat, required

    # Order check: unmark (1) -> census (2) -> fresh open_second_marked=0 (3)
    # -> TR_FASTPATH_MARKED_HEARTBEATS=false (4) -> instances_left (5) -> revert readers (6).
    pos_unmark = flat.index("1. Unmark first")
    pos_census = flat.index("2. Wait at least an hour after T and run the lease census")
    pos_zero = flat.index("3. After the applied census exits 0")
    pos_false = flat.index("4. Set `TR_FASTPATH_MARKED_HEARTBEATS=false`")
    pos_gate = flat.index("5. **Gate:")
    pos_revert = flat.index("6. Only after steps 1 to 5")
    assert pos_unmark < pos_census < pos_zero < pos_false < pos_gate < pos_revert


def test_alerts_and_terminal_counts_runbooks_document_step_12_and_rules_differ() -> None:
    """fastpath-alerts.md covers both second-marked expected refusals and
    fastpath.heartbeat_rules_differ paging under heartbeat_divergence plus
    seq=lease; fastpath-terminal-counts.md documents owner-verdict
    heartbeat_marked, admission-hour held_back, and seq=lease."""
    alerts = ALERTS_RUNBOOK.read_text(encoding="utf-8")
    hb_row = re.search(r"^\| `heartbeat_divergence` \| .*$", alerts, re.MULTILINE)
    assert hb_row is not None
    row_text = hb_row.group(0)
    for required in (
        "fastpath.heartbeat_divergence",
        "fastpath.heartbeat_rules_differ",
        "lease_mark = 'settle,hb'",
        "stale_seq",
        "endpoint_mismatch",
        "usage_regression",
        "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES",
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT",
    ):
        assert required in row_text, required
    assert "seq=lease" in alerts and "fastpath drain_settle_seq:" in alerts

    counts = " ".join(COUNTS_RUNBOOK.read_text(encoding="utf-8").split())
    for required in (
        "lease_mark = 'settle,hb'",
        "fastpath_marks.heartbeat_held_back_hour",
        'held_back={"same@YYYY-MM-DDTHH":<n>,"differs@YYYY-MM-DDTHH":<n>,...}',
        "28 most recent admission hours",
        "`heartbeat_marked`",
        "owner returned a verdict",
        "pure checks before asking the owner",
        "owner returned 503 with no verdict",
        "seq=<0|1|2-9|10+|lease>",
        "seq=lease",
    ):
        assert required in counts, required
