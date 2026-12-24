"""Runbook checks for step 11's "Answering settles" procedure.

Holds docs/runbooks/fastpath-deploy.md ("Answering settles") to the
prerequisites, sizes, reference hundredth, rollout checks, gate commands,
step 11 readers, code guards, alert policy, origin reconciliation, and
rollback order required by docs/design/fast-admission-terminals.md
(sections 1, 5.1, 8, and 8.1), and checks that every environment variable,
script, flag, and file the section names exists in the repository.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import textwrap
from pathlib import Path

from scripts.fastpath import comparison_day, instances_left
from tests.terminal_corpus import observed as terminal_observed
from tests.test_logging_sampling import EXCLUSIONS, _filter, journal, matches_either_way, run_line
from trusted_router.config import Settings

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"
LISTS_SCRIPT = ROOT / "scripts" / "deploy" / "fastpath_lists.sh"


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


def _python_cli_flags_and_subcommands(path: Path) -> tuple[set[str], set[str]]:
    """Extract literal --flag options and add_parser subcommand names from a Python script."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    flags: set[str] = set()
    subcommands: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == "add_argument":
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("-"):
                    flags.add(arg.value)
        elif node.func.attr == "add_parser" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                subcommands.add(first.value)
    return flags, subcommands


def test_answering_settles_placement_style_and_bash_syntax() -> None:
    """Answering settles sits right after Marking settles and its subsections,
    contains no em or en dashes and no real workspace UUIDs, and every bash
    block parses cleanly under bash -n."""
    whole = DEPLOY_RUNBOOK.read_text(encoding="utf-8")
    headings = re.findall(r"^## .+$", whole, re.MULTILINE)
    mark_idx = headings.index("## Marking settles")
    assert headings[mark_idx + 1] == "## Answering settles"
    assert headings[mark_idx + 2] == "## Turning the fleet audit on"

    mark_section = _section(whole, "Marking settles")
    assert "### Closing off a day, or a size" in mark_section
    assert "### Stopping, and going back" in mark_section

    section = _section(whole, "Answering settles")
    subheadings = re.findall(r"^### .+$", section, re.MULTILINE)
    assert subheadings == [
        "### Closing off an answering size, or a day",
        "### Stopping edge settle answers, and going back",
    ]

    assert "\u2014" not in section and "\u2013" not in section
    uuid_pattern = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
    assert not uuid_pattern.search(section), "section must name no real workspace UUID"
    for real_uuid in uuid_pattern.findall(LISTS_SCRIPT.read_text(encoding="utf-8")):
        assert real_uuid not in section, real_uuid

    blocks = _bash_blocks(section)
    assert len(blocks) == 15
    for block in blocks:
        checked = subprocess.run(  # noqa: S603 - syntax check only, executes nothing
            ["bash", "-n"],  # noqa: S607
            input=textwrap.dedent(block),
            capture_output=True,
            text=True,
            check=False,
        )
        assert checked.returncode == 0, checked.stderr


def test_answering_settles_prerequisites_include_origin_guards_and_alert() -> None:
    """Prerequisites pin the exact settings, step 8 at 100, step 10 Go release
    and weight 100 with its gate met, four-region active-revision checks, clean
    policy and snapshot polls, synthetic match, SettleAnswers code-guard check,
    and automatic paging on fastpath.settle_differs."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    prereqs = section.split("**Then answer**", 1)[0]
    flat = " ".join(prereqs.split())

    for sentence in (
        "In Stage B, the Go edge answers a marked `async-v1` settle with a live ticket itself when the signed edge "
        "policy's `fastpath_edge_settles` member names its workspace in `answer_workspaces` or takes it in "
        "`answer_percent` (`docs/design/fast-admission-terminals.md` section 5.1, and section 8, step 11; "
        "`fastpath/internal/edge/settle.go`, `fastpath/internal/routingsnapshot/edgepolicy.go`).",
        "The edge reads the authorization row, builds the full record and response body, and asks the lease owner "
        "directly through `SettleByOwner` without writing the drain log.",
        "Because nothing about a settle lives in the process that answered it after stage A (design section 1), Go or "
        "Python can answer any request in either order, and the switch can move back at any time without a census or "
        "a wait for open rows.",
        "Whom the edge answers for is set by `TR_FASTPATH_EDGE_SETTLE_WORKSPACES` (comma-separated workspace ids, 1 "
        "to 32 when non-empty) and `TR_FASTPATH_EDGE_SETTLE_PERCENT` (`0` to `100`, by `marks.Share` at step 11) in "
        "the `ENV_VARS` array of `scripts/deploy/rollout.sh`, deployed across every region in "
        "`TR_CONTROL_PLANE_REGIONS` (`scripts/deploy/_lib.sh`: `us-central1`, `us-east4`, `europe-west4`, "
        "`southamerica-east1`) via `.github/workflows/deploy-production.yml`.",
        "Only `trusted-router` reads these two settings (`trusted-router-settle-drain`, `trusted-router-public`, and "
        "`trusted-router-fastpath-enabler` read neither, and neither setting lives in "
        "`scripts/deploy/fastpath_lists.sh`).",
        "Because `test_the_deployed_marks_are_ones_the_settings_start_with` in `tests/test_fastpath_lists.py` holds "
        "both unset in `scripts/deploy/rollout.sh` while step 11 is off, the change that adds them for step 11 "
        "updates that test in the same pull request.",
        "`fastpath/internal/asyncsettle/record.go` (`Compose`) passes any unmarked row through as "
        "`passed.not_marked`, so the edge answers only marked `async-v1` settles.",
        "Every serving node runs a release built after the commit pinned in `infra/fastpath.tf` (`f2d71bb2e`, "
        "`#3802`), which reads `fastpath_edge_settles` including `answer_workspaces` and `answer_percent`, answers "
        'settles with origin `"edge"` (`fastpath/internal/edge/settle.go`), and sets `Stopping` past the 24 s settle '
        "route timeout.",
        "Confirm `fastpath_edge_settle_weight = 100` in `infra/fastpath_edge_backend.tf` is live on "
        "`trusted-router-control-map`:",
        "Confirm step 10's 24-hour counted gate day at weight `100` passed (\"Raising the settle route weight\", step "
        "5): `scripts/fastpath/comparison_day.py` invoked with `--of settle` exited `0`, and step 10's three-step "
        "marked-winner origin reconciliation passed with `problem_count = 0`, zero pending packs, and zero "
        "quarantined settles.",
        "Confirm the production `settle_shapes` coverage check over 7 to 30 daily files "
        "(`docs/runbooks/fastpath-terminal-counts.md`) exited `0`:",
        "Confirm `proofs/code_guards.py` (and `.github/workflows/proofs-code-guards.yml` planting `SettleAnswers`) "
        "passed on the commits being gated, covering every rested-on guard in `proofs/SettleAnswers.guards.toml` "
        "including the edge answering line (`fastpath/internal/edge/settle.go`) and the hold-out of the reference "
        "hundredth (`marks.HeldBack(..., marks.StepAnswers)`):",
        "Confirm the Terraform-managed log-based metric `logging.googleapis.com/user/fastpath_settle_differs` and "
        'alert policy `"TR Fast path: settle_differs"` (`docs/runbooks/fastpath-alerts.md`, "Edge settle differences '
        '(`settle_differs`)") are applied and enabled in `quill-cloud-proxy`, matching every '
        "`fastpath.settle_differs ` ERROR line from `fastpath.service` in `fastpath_journal` with no exclusion in "
        "`infra/logging_sampling.tf` dropping it.",
    ):
        assert sentence in flat, sentence

    blocks = _bash_blocks(prereqs)
    router_blocks = [b for b in blocks if "resolve_active_revision.py" in b]
    assert len(router_blocks) == 1
    for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1"):
        assert f"trusted-router/{region}" in router_blocks[0]

    poll_blocks = [b for b in blocks if "fastpath edge policy:" in b and "fastpath edge snapshot:" in b]
    assert len(poll_blocks) == 1
    assert 'test "$(wc -l < edge_settle_policy.log)" -lt 5000' in poll_blocks[0]

    observed_blocks = [b for b in blocks if "tests.terminal_corpus.observed" in b]
    assert len(observed_blocks) == 1
    assert "--check" in observed_blocks[0]

    guard_blocks = [b for b in blocks if "proofs/code_guards.py" in b]
    assert len(guard_blocks) == 1
    assert "proofs/code_guards.py SettleAnswers" in guard_blocks[0]


def test_answering_settles_sizes_hundredth_and_node_verification() -> None:
    """Sizes cover one workspace, a tenth, and all with step 11's independent
    reference hundredth, two qualifying days with the twelve-hour split rule
    and continuous coverage, and node-level policy installation checks."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    sizes_part = section.split("**Then answer**", 1)[1].split("### Closing off an answering size, or a day", 1)[0]
    flat = " ".join(sizes_part.split())

    for sentence in (
        'Set `TR_FASTPATH_EDGE_SETTLE_WORKSPACES="WS"` and `TR_FASTPATH_EDGE_SETTLE_PERCENT=0` (or leave '
        "`TR_FASTPATH_EDGE_SETTLE_PERCENT` unset) in `scripts/deploy/rollout.sh`.",
        '**Size 2 (a tenth, `10`):** keep the first workspace in `TR_FASTPATH_EDGE_SETTLE_WORKSPACES="WS"` (so it '
        "stays answering even if its step-11 share is 10 or higher) and set `TR_FASTPATH_EDGE_SETTLE_PERCENT=10` in "
        "`scripts/deploy/rollout.sh`.",
        '**Size 3 (all, `100`):** set `TR_FASTPATH_EDGE_SETTLE_WORKSPACES=""` (or omit it) and set '
        "`TR_FASTPATH_EDGE_SETTLE_PERCENT=100` in `scripts/deploy/rollout.sh`.",
        "Of the marked `async-v1` authorizations whose settles the edge would answer, one in a hundred is held back "
        'by `marks.HeldBack(authorization_id, marks.StepAnswers)` (`sha256("11:" + authorization_id)` mod 100 == 0 '
        "in `fastpath/internal/marks/marks.go`, matching `fastpath_shares.held_back(authorization_id, 11)` in "
        "`src/trusted_router/services/fastpath_shares.py`).",
        "For each held-back settle of an answering workspace, `fastpath/internal/edge/settle.go` never calls "
        "`SettleByOwner`, passes the settle to Python, compares it beside Python as in step 10, and counts its end in "
        "`held_back={...}` beside `totals={...}` on every `fastpath edge settles total: metric=edge_settles` line.",
        "Size 2 shares Day 1 only if Size 1 is closed off early enough for Size 2 to begin within the first twelve "
        "hours of Day 1, leaving Size 2 at least twelve hours of Day 1 to reach its own 1,000 answered settles and 10 "
        "held-back compared.",
        "If Size 1 does not reach its numbers in time for Size 2 to begin by the twelfth hour, Day 1 is Size 1's "
        "alone, Size 2 takes Day 2, and Size 3 takes Day 3.",
        "Never jump from one workspace straight to all in one day.",
        "Keep continuous coverage across every transition (`[E1, S2)` between Size 1's close-off and Size 2's start, "
        "and `[D1, S3)` between Day 1's end and Size 3's start) so no error or difference between sizes goes unread.",
        "Once step 11 is running, step 12's 24-hour `heartbeat_rules` gate day (\"Marking heartbeats\", step 4) is "
        "taken on one of step 11's qualifying days, never while step 11 is still off.",
        "An edge policy lives 60 seconds (`PolicyLifetimeSeconds = 60`, refreshed every 15 seconds in "
        "`fastpath/internal/routingsnapshot/edgepolicy.go`), so every node holds the new policy within two minutes "
        "after the last old `us-central1` instance stops serving.",
        "Once every serving node has logged `fastpath edge policy: poll status=200 outcome=installed` for a `sha256` "
        "published by the new revision (at least two minutes after `DEPLOYED` with no older revision serving), write "
        "down that UTC timestamp as `S`.",
    ):
        assert sentence in flat, sentence

    blocks = _bash_blocks(sizes_part)
    inst_blocks = [b for b in blocks if "instances_left.py" in b]
    assert len(inst_blocks) == 1
    ib = inst_blocks[0]
    assert 'token="$(gcloud auth print-access-token)"' in ib
    assert 'test -n "$token"' in ib
    assert f'metric.type="{instances_left.METRIC}"' in ib
    assert 'resource.labels.service_name="trusted-router"' in ib
    assert "aggregation.alignmentPeriod=60s" in ib
    assert "aggregation.perSeriesAligner=ALIGN_MAX" in ib
    assert "aggregation.crossSeriesReducer=REDUCE_SUM" in ib
    for label in sorted(instances_left.SUMMED_BY):
        assert f"aggregation.groupByFields=resource.labels.{label}" in ib
    assert '--serving edge_settle_serving.txt --expect 4 --after "$DEPLOYED" --start "$START" --end "$END"' in ib

    policy_blocks = [b for b in blocks if "edge policy published:" in b]
    assert len(policy_blocks) == 1
    assert 'test "$(wc -l < edge_policy_published.log)" -lt 500' in policy_blocks[0]
    assert 'test "$(wc -l < edge_policy_installed.log)" -lt 5000' in policy_blocks[0]

    minute_blocks = [b for b in blocks if "fastpath edge settles: arrived=" in b]
    assert len(minute_blocks) == 1
    assert 'test "$(wc -l < edge_settles_minute.log)" -lt 1000' in minute_blocks[0]


def test_answering_settles_gate_uses_real_readers_alert_and_origin() -> None:
    """Gate subsection invokes the real step 11 comparison_day.py, close_off.py
    settle-apart, settle_differs query, and origin reconciliation commands,
    names no missing or not-yet-buildable pieces, and matches the repo."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    assert "not yet buildable" not in section.lower()
    gate = _subsection(section, "Closing off an answering size, or a day")
    flat = " ".join(gate.split())

    for sentence in (
        "Hard: `failed` has nothing except 503s with `response_sent_by_backend` (Python's own designed retryable 503s "
        "passed through; Go answers no 5xx of its own other than 502 when upstream cannot be reached), and "
        "`throttled` is `0`.",
        "Any `fastpath.settle_differs` line blocks the next size, restarts the hold, and must be explained and added "
        "to the synthetic match corpus before restarting (design section 8.1).",
        "Run `scripts/fastpath/comparison_day.py --of settle --size`, passing `--explained PROCESS` for any process "
        "or instance ended by force (at most five, each verified in its journal as nothing a settle did) and saving "
        "its JSON summary to `settle-comparison.json`.",
        "Check every authorization counted apart in `apart.txt` with `scripts/fastpath/close_off.py` (`settle-apart`).",
        'Reconcile every marked settle winner\'s origin over `[WIN_START, WIN_END)`. First confirm zero pending winner '
        'packs and zero quarantined settles using step 1 of "Raising the settle route weight", step 5, and write down '
        "its `wait_ended_at` as `T`.",
        'Marked winners with winning origin `edge` (`marked_winners_by_origin["edge"]`, bounded by '
        '`late_band["edge"]` and `early_band["edge"]`) must reconcile with `settle-comparison.json`\'s '
        '`ends["answered"]` (plus any `asked.*` settle whose owner commit won with `edge` after a lost reply).',
        "Every covering window from `floor_10m(S)` through `window_of(R)` must be `complete=true`, with zero "
        "`differing`, zero missing records or rows, zero `over_2m`, zero `untimed`, `python_short` within "
        "`--too-large`, and 99 percent of timed full records (`timed - short_timed` over complete windows inside "
        "`[S, E)`) ready and written under 30 seconds.",
    ):
        assert sentence in flat, sentence

    gate_blocks = _bash_blocks(gate)
    diff_blocks = [b for b in gate_blocks if "fastpath.settle_differs" in b]
    assert len(diff_blocks) == 1
    assert 'jsonPayload.MESSAGE:"fastpath.settle_differs "' in diff_blocks[0]
    assert "severity>=ERROR" in diff_blocks[0]
    assert 'test "$(wc -l < edge_settle_differs.log)" -eq 0' in diff_blocks[0]

    comp_blocks = [b for b in gate_blocks if "scripts/fastpath/comparison_day.py" in b]
    assert len(comp_blocks) == 2
    assert any("--of settle --size" in b and "--end" not in b for b in comp_blocks)
    assert any("--of settle --size" in b and "--end" in b for b in comp_blocks)

    apart_blocks = [b for b in gate_blocks if "scripts/fastpath/close_off.py settle-apart" in b]
    assert len(apart_blocks) == 2
    assert all("--comparison settle-comparison.json" in b for b in apart_blocks)

    rec_blocks = [b for b in gate_blocks if "marked_winners_by_origin" in b]
    assert len(rec_blocks) == 1

    # Hold all five built pieces to the current codebase.
    assert "answered" in comparison_day.SETTLE_SERVED
    assert "answered" not in comparison_day.SIZE_WRONG_WORDS["settle"]
    assert "asked" not in comparison_day.SIZE_WRONG_PREFIXES["settle"]
    report, apart_ids = comparison_day.day([], "settle", 0, 3_600_000, {}, size=True)
    assert report["counts"] is False and report["whole"] is False and apart_ids == []

    _, close_off_cmds = _python_cli_flags_and_subcommands(ROOT / "scripts" / "fastpath" / "close_off.py")
    assert "settle-apart" in close_off_cmds

    alerts_tf = (ROOT / "infra" / "fastpath_alerts.tf").read_text(encoding="utf-8")
    assert 'resource "google_logging_metric" "fastpath_settle_differs"' in alerts_tf
    assert 'resource "google_monitoring_alert_policy" "fastpath_settle_differs"' in alerts_tf
    alerts_md = (ROOT / "docs" / "runbooks" / "fastpath-alerts.md").read_text(encoding="utf-8")
    assert "## Edge settle differences (`settle_differs`)" in alerts_md
    service_go = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    assert "LogDiff: func(line string) { writeError(alertOutput, line) }," in service_go

    code_guards_py = (ROOT / "proofs" / "code_guards.py").read_text(encoding="utf-8")
    assert '"SettleAnswers"' in code_guards_py
    assert (ROOT / "proofs" / "SettleAnswers.code.toml").is_file()
    proofs_readme = (ROOT / "proofs" / "README.md").read_text(encoding="utf-8")
    assert "`SettleAnswers.code.toml`" in proofs_readme

    record_go = (ROOT / "fastpath" / "internal" / "asyncsettle" / "record.go").read_text(encoding="utf-8")
    assert 'settleOriginAsyncV1           = "async_v1"' in record_go
    assert "Origin: settleOriginAsyncV1," in record_go
    settle_go = (ROOT / "fastpath" / "internal" / "edge" / "settle.go").read_text(encoding="utf-8")
    assert re.search(r'settleOriginEdge\s*=\s*"edge"', settle_go) is not None
    assert "settle.Origin = settleOriginEdge" in settle_go
    assert "ans, cause := admitter.SettleByOwner(ctx, settle)" in settle_go


def test_step_11_origin_reconciliation_counts_edge_and_keeps_all_other_rules(tmp_path: Path) -> None:
    """Step 11's marked-winner origin reconciliation counts winning origin edge
    as the edge's across sub-day sizes and 24-hour days, while keeping every
    other integrity rule from step 10."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    gate = _subsection(section, "Closing off an answering size, or a day")
    reconcile_block = textwrap.dedent(
        next(b for b in _bash_blocks(gate) if "marked_winners_by_origin" in b)
    )
    bash = shutil.which("bash") or "/bin/bash"

    rec_dir = tmp_path / "reconcile"
    rec_dir.mkdir()
    (rec_dir / "apart.txt").write_text("-\ngwa-apart-edge\n", encoding="utf-8")
    rec_bin = rec_dir / "bin"
    rec_bin.mkdir()
    (rec_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "sql = next(a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('--sql='))\n"
        "with open(os.environ['REC_SQL_LOG'], 'a', encoding='utf-8') as log:\n"
        "    log.write(sql + '\\n')\n"
        "data = json.loads(open(os.environ['REC_DATA'], encoding='utf-8').read())\n"
        "if 'tr_lease_winners' in sql:\n"
        "    print(json.dumps(data['packs']))\n"
        "else:\n"
        "    print(json.dumps(data['auths']))\n",
        encoding="utf-8",
    )
    (rec_bin / "gcloud").chmod(0o755)

    early_band_pack = json.dumps({
        "v": 1,
        "winners": [
            {"a": "gwa-early-edge", "kind": "settle", "work": {"origin": "edge", "acked": "2026-12-24T09:59:30Z"}},
        ],
    })
    in_window_pack = json.dumps({
        "v": 1,
        "winners": [
            {"a": "gwa-edge-1", "kind": "settle", "work": {"origin": "edge", "acked": "2026-12-24T11:00:00Z"}},
            {"a": "gwa-edge-retry", "kind": "settle", "work": {"origin": "edge", "acked": "2026-12-24T11:05:00Z"}},
            {"a": "gwa-async-lost-edge", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-24T11:10:00Z"}},
            {"a": "gwa-older-1", "kind": "settle", "work": {"origin": "older", "acked": "2026-12-24T11:15:00Z"}},
            {"a": "gwa-unmarked-1", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-24T11:20:00Z"}},
            {"a": "gwa-refund-1", "kind": "refund", "work": {}},
        ],
    })
    late_band_pack = json.dumps({
        "v": 1,
        "winners": [
            {"a": "gwa-late-edge", "kind": "settle", "work": {"origin": "edge", "acked": "2026-12-24T15:59:59Z"}},
        ],
    })
    post_window_pack = json.dumps({
        "v": 1,
        "winners": [
            {"a": "gwa-post-edge", "kind": "settle", "work": {"origin": "edge", "acked": "2026-12-24T16:01:00Z"}},
        ],
    })
    clean_data = {
        "packs": {
            "metadata": {
                "rowType": {
                    "fields": [
                        {"name": "workspace_id"},
                        {"name": "lease_id"},
                        {"name": "commit_version"},
                        {"name": "work_done_at"},
                        {"name": "pack_json"},
                    ]
                }
            },
            "rows": [
                ["ws-made-up", "lease-1", "1", "2026-12-24T10:00:02Z", early_band_pack],
                ["ws-made-up", "lease-1", "2", "2026-12-24T11:25:00Z", in_window_pack],
                ["ws-made-up", "lease-1", "3", "2026-12-24T16:00:02Z", late_band_pack],
                ["ws-made-up", "lease-1", "4", "2026-12-24T16:02:00Z", post_window_pack],
            ],
        },
        "auths": {
            "metadata": {
                "rowType": {
                    "fields": [
                        {"name": "authorization_id"},
                        {"name": "lease_mark"},
                        {"name": "settled"},
                        {"name": "finalization_outcome"},
                        {"name": "settle_origins"},
                    ]
                }
            },
            "rows": [
                ["gwa-early-edge", "settle", True, "settled", ["edge"]],
                ["gwa-edge-1", "settle", True, "settled", ["edge"]],
                ["gwa-edge-retry", "settle,hb", True, "settled", ["edge", "async_v1"]],
                ["gwa-async-lost-edge", "settle", True, "settled", ["async_v1", "edge"]],
                ["gwa-older-1", "settle", True, "settled", ["older"]],
                ["gwa-unmarked-1", None, True, "settled", None],
                ["gwa-late-edge", "settle", True, "settled", ["edge"]],
                ["gwa-post-edge", "settle", True, "settled", ["edge"]],
                ["gwa-apart-edge", "settle", True, "settled", ["edge"]],
            ],
        },
    }
    rec_data = rec_dir / "data.json"
    rec_sql_log = rec_dir / "sql.log"
    rec_env = {
        **os.environ,
        "PATH": f"{rec_bin}:{os.environ['PATH']}",
        "REC_DATA": str(rec_data),
        "REC_SQL_LOG": str(rec_sql_log),
    }

    def run_reconcile(data: dict[str, object], script: str = reconcile_block) -> tuple[int, dict[str, object]]:
        rec_data.write_text(json.dumps(data), encoding="utf-8")
        rec_sql_log.write_text("", encoding="utf-8")
        res = subprocess.run(  # noqa: S603
            [bash, "-c", script],
            cwd=rec_dir,
            env=rec_env,
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode, json.loads(res.stdout)

    code, out = run_reconcile(clean_data)
    assert code == 0, out
    assert out["marked_winners_by_origin"] == {"async_v1": 1, "edge": 3, "older": 1}
    assert out["late_band"] == {"edge": 1}
    assert out["early_band"] == {"edge": 1}
    assert out["unmarked_winners"] == 1
    assert out["out_of_window_winners"] == 2
    assert out["apart_rows"] == {"settle:settled:edge": 1}
    assert out["problem_count"] == 0
    pack_sql = rec_sql_log.read_text(encoding="utf-8").splitlines()[0]
    assert "work_done_at >= TIMESTAMP '2026-12-24T09:58:00Z'" in pack_sql
    assert "work_done_at <= TIMESTAMP '2026-12-24T16:15:00Z'" in pack_sql

    # Also works on a full 24-hour day window.
    day_script = reconcile_block.replace(
        "WIN_END=2026-12-24T16:00:00Z T=2026-12-24T16:15:00Z",
        "WIN_END=2026-12-25T10:00:00Z T=2026-12-25T10:15:00Z",
    )
    day_code, day_out = run_reconcile(clean_data, day_script)
    assert day_code == 0, day_out
    assert day_out["marked_winners_by_origin"] == {"async_v1": 1, "edge": 4, "older": 1}
    assert day_out["out_of_window_winners"] == 1
    assert day_out["problem_count"] == 0

    # Unmarked settle winner carrying origin "edge" is still a fault.
    bad_unmarked_edge = json.loads(json.dumps(clean_data))
    pack = json.loads(bad_unmarked_edge["packs"]["rows"][1][4])
    for w in pack["winners"]:
        if w["a"] == "gwa-unmarked-1":
            w["work"]["origin"] = "edge"
    bad_unmarked_edge["packs"]["rows"][1][4] = json.dumps(pack)
    code, out = run_reconcile(bad_unmarked_edge)
    assert code == 1 and out["problem_count"] == 1
    assert any("gwa-unmarked-1" in p and "edge" in p for p in out["problems"])

    # Refund winner carrying origin "edge" is still a fault.
    bad_refund = json.loads(json.dumps(clean_data))
    pack = json.loads(bad_refund["packs"]["rows"][1][4])
    for w in pack["winners"]:
        if w["a"] == "gwa-refund-1":
            w["work"]["origin"] = "edge"
    bad_refund["packs"]["rows"][1][4] = json.dumps(pack)
    code, out = run_reconcile(bad_refund)
    assert code == 1 and out["problem_count"] == 1
    assert any("gwa-refund-1" in p and "edge" in p for p in out["problems"])

    # Origin mismatch between pack and authorization row fails (including post-window rows before T).
    bad_mismatch = json.loads(json.dumps(clean_data))
    bad_mismatch["auths"]["rows"][7][4] = ["async_v1"]
    code, out = run_reconcile(bad_mismatch)
    assert code == 1 and out["problem_count"] == 1
    assert any("gwa-post-edge" in p and "!= pack origin 'edge'" in p for p in out["problems"])

    # Duplicate winner across packs fails even when both report "edge".
    bad_dup = json.loads(json.dumps(clean_data))
    bad_dup["packs"]["rows"].append([
        "ws-made-up",
        "lease-1",
        "5",
        "2026-12-24T11:30:00Z",
        json.dumps({
            "v": 1,
            "winners": [
                {"a": "gwa-edge-1", "kind": "settle", "work": {"origin": "edge", "acked": "2026-12-24T11:00:00Z"}},
            ],
        }),
    ])
    code, out = run_reconcile(bad_dup)
    assert code == 1 and out["problem_count"] == 1
    assert any("duplicate winner" in p for p in out["problems"])

    # Missing acked on a settle winner fails.
    bad_acked = json.loads(json.dumps(clean_data))
    bad_acked["packs"]["rows"][2][4] = json.dumps({
        "v": 1,
        "winners": [{"a": "gwa-late-edge", "kind": "settle", "work": {"origin": "edge"}}],
    })
    code, out = run_reconcile(bad_acked)
    assert code == 1 and out["problem_count"] == 1
    assert any("acked" in p for p in out["problems"])

    # Unmarked row with settle_origins, unsettled marked row, unexpected lease_mark, and missing row all fail.
    bad_rows = json.loads(json.dumps(clean_data))
    bad_rows["auths"]["rows"][5][4] = ["async_v1"]  # unmarked row carrying settle_origins
    bad_rows["auths"]["rows"][1][2] = False  # marked row not settled
    bad_rows["auths"]["rows"][4][1] = "hb"  # unexpected lease_mark
    bad_rows["auths"]["rows"].pop(6)  # missing gwa-late-edge row
    code, out = run_reconcile(bad_rows)
    assert code == 1 and out["problem_count"] == 4


def test_answering_settles_way_back_follows_design_order() -> None:
    """Way back follows design section 8's strict order: policy workspaces and
    percent first (with no lease census or wait for open rows), then the route,
    then going further back while keeping the 6cca24c2e and mark-release floors."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    rollback = _subsection(section, "Stopping edge settle answers, and going back")
    flat = " ".join(rollback.split())

    for sentence in (
        "The way back follows design section 8's order: **the policy's workspaces first, then the route.**",
        "No lease census and no wait for open rows is needed to stop Go from answering settles: answering sets no "
        "admission mark, live in-flight settles on the edge finish under the policy captured at arrival "
        "(`fastpath/internal/edge/settle.go`), and retries go safely to Python.",
        "With `TR_FASTPATH_EDGE_SETTLES=true` still on and `fastpath_edge_settle_weight = 100`, every settle passes "
        "back to Python while step 10's shadow comparison continues.",
        "This is all that is done in a hurry for a fault in Go's answering path alone.",
        "Follow \"Raising the settle route weight\", step 6: set `fastpath_edge_settle_weight = 0` in "
        "`infra/fastpath_edge_backend.tf`, merge, and apply via `.github/workflows/infra-apply.yml` (`0 to add, 1 to "
        "change, 0 to destroy` on `google_compute_url_map.control`).",
        "Never pin any Go node below `6cca24c2e` once `lease_id` has been written (\"Taking a pinned release\"), and "
        "once any settle has been marked, no node or load generator goes back to a release from before the mark "
        "(\"Stopping, and going back\", step 7).",
    ):
        assert sentence in flat, sentence

    pos_policy = flat.index("1. **First: the policy's workspaces and percent")
    pos_route = flat.index("2. **Second: the route")
    pos_further = flat.index("3. **Going further back")
    assert pos_policy < pos_route < pos_further


def test_every_named_env_var_exists_in_repo() -> None:
    """Every TR_* environment variable named in Answering settles maps to a
    real Settings field or a real deploy shell variable."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    named = sorted(set(re.findall(r"\bTR_[A-Z0-9_]+\b", section)))
    assert {
        "TR_FASTPATH_EDGE_SETTLES",
        "TR_FASTPATH_EDGE_SETTLE_WORKSPACES",
        "TR_FASTPATH_EDGE_SETTLE_PERCENT",
        "TR_FASTPATH_SETTLE_MARK_PERCENT",
        "TR_CONTROL_PLANE_REGIONS",
    } <= set(named)

    lib_sh = (ROOT / "scripts" / "deploy" / "_lib.sh").read_text(encoding="utf-8")
    settings_fields = set(Settings.model_fields)
    for var in named:
        field_name = var.removeprefix("TR_").lower()
        in_settings = field_name in settings_fields
        in_deploy_lib = re.search(rf"^{re.escape(var)}=", lib_sh, re.MULTILINE) is not None
        assert in_settings or in_deploy_lib, f"environment variable {var} is not defined in Settings or _lib.sh"


def test_every_named_file_and_script_exists_in_repo() -> None:
    """Every repository file, directory, and Python module named in Answering
    settles exists."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    raw_paths = re.findall(
        r"(?<![A-Za-z0-9_./-])(?:\.github|docs|fastpath|infra|proofs|scripts|src|tests)/[A-Za-z0-9_./-]+",
        section,
    )
    paths = sorted({p.rstrip(".,;:)") for p in raw_paths})
    assert {
        "scripts/deploy/rollout.sh",
        "fastpath/internal/edge/settle.go",
        "fastpath/internal/routingsnapshot/edgepolicy.go",
        "src/trusted_router/config.py",
        "src/trusted_router/services/edge_policy_publisher.py",
        "infra/fastpath_edge_backend.tf",
        "proofs/SettleAnswers.code.toml",
        "proofs/code_guards.py",
        "infra/fastpath_alerts.tf",
        "infra/logging_sampling.tf",
    } <= set(paths)

    for rel in paths:
        target = ROOT / rel
        if rel.endswith("/"):
            assert target.is_dir(), f"missing directory {rel}"
        else:
            assert target.is_file(), f"missing file {rel}"

    modules = sorted(set(re.findall(r"-m\s+(tests\.[A-Za-z0-9_.]+)", section)))
    assert modules == ["tests.terminal_corpus.observed"]
    for mod in modules:
        assert (ROOT / Path(*mod.split(".")).with_suffix(".py")).is_file(), mod


def test_every_named_flag_subcommand_and_log_filter_matches_repo() -> None:
    """Every script flag, Go binary flag or subcommand, infra literal, and
    Cloud Logging query in Answering settles matches the real repository code
    and is never sampled out by infra/logging_sampling.tf."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")

    # Python script flags and subcommands.
    inst_flags, _ = _python_cli_flags_and_subcommands(ROOT / "scripts" / "fastpath" / "instances_left.py")
    for flag in ("--serving", "--expect", "--after", "--start", "--end"):
        assert flag in section and flag in inst_flags, flag

    # Parse every bash invocation of instances_left.py and check every --flag.
    for block in _bash_blocks(section):
        if "scripts/fastpath/instances_left.py" not in block:
            continue
        tokens = shlex.split(block.replace("\\\n", " "))
        idx = tokens.index("scripts/fastpath/instances_left.py")
        cli_flags = [tok for tok in tokens[idx + 1 :] if tok.startswith("--")]
        assert cli_flags and set(cli_flags) <= inst_flags, cli_flags

    # Confirm instances_left.read_serving accepts the four-region loop's output shape.
    sample_serving = [
        f"trusted-router/{region} trusted-router-00001-abc {{'TR_FASTPATH_EDGE_SETTLES': 'true'}}"
        for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1")
    ]
    assert len(instances_left.read_serving(sample_serving, expect=4)) == 4

    comp_flags, _ = _python_cli_flags_and_subcommands(ROOT / "scripts" / "fastpath" / "comparison_day.py")
    for flag in ("--of", "--start", "--end", "--size", "--served", "--apart", "--explained"):
        assert flag in section and flag in comp_flags, flag
    for block in _bash_blocks(section):
        if "scripts/fastpath/comparison_day.py" not in block:
            continue
        tokens = shlex.split(block.replace("\\\n", " "))
        idx = tokens.index("scripts/fastpath/comparison_day.py")
        cli_flags = [tok for tok in tokens[idx + 1 :] if tok.startswith("--")]
        assert cli_flags and set(cli_flags) <= comp_flags, cli_flags

    close_flags, close_cmds = _python_cli_flags_and_subcommands(ROOT / "scripts" / "fastpath" / "close_off.py")
    for subcmd in ("age", "waiting", "windows", "settle-apart", "heartbeat-apart"):
        assert subcmd in section and subcmd in close_cmds, subcmd
    for flag in ("--day-end", "--size-end", "--of", "--too-large", "--comparison", "--apart", "--auths", "--winners"):
        assert flag in section and flag in close_flags, flag
    for block in _bash_blocks(section):
        if "scripts/fastpath/close_off.py" not in block:
            continue
        tokens = shlex.split(block.replace("\\\n", " "))
        idx = tokens.index("scripts/fastpath/close_off.py")
        assert tokens[idx + 1] in close_cmds, tokens
        cli_flags = [tok for tok in tokens[idx + 2 :] if tok.startswith("--")]
        assert cli_flags and set(cli_flags) <= close_flags, cli_flags

    obs_actions = {opt for action in terminal_observed.build_parser()._actions for opt in action.option_strings}
    assert "--check" in section and "--check" in obs_actions

    # Every --flag named anywhere in the section belongs to a checked repo script
    # or to one of the standard gcloud, curl, or systemctl flags used in the blocks.
    external_flags = {
        "--data-urlencode",
        "--format",
        "--global",
        "--instance",
        "--limit",
        "--priority",
        "--project",
        "--region",
        "--sql",
        "--timeout",
        "--value",
    }
    repo_script_flags = inst_flags | comp_flags | close_flags | obs_actions
    all_double_flags = set(re.findall(r"(?<![A-Za-z0-9_-])--[a-z][a-z0-9-]*", section))
    assert all_double_flags <= (repo_script_flags | external_flags), sorted(
        all_double_flags - (repo_script_flags | external_flags)
    )

    # Go binary flags and subcommands.
    fastpathctl_go = (ROOT / "fastpath" / "cmd" / "fastpathctl" / "main.go").read_text(encoding="utf-8")
    assert 'fs.String("database",' in fastpathctl_go and "-database" in section
    assert 'case "node", "closed":' in fastpathctl_go and " node " in section
    assert 'case "audit":' in fastpathctl_go and " audit " in section

    fastpath_go = (ROOT / "fastpath" / "cmd" / "fastpath" / "main.go").read_text(encoding="utf-8")
    assert '"write-settles"' in fastpath_go and "-write-settles" in section

    # Infra resources and literals named in the section.
    edge_backend_tf = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    assert "fastpath_edge_settle_weight" in edge_backend_tf
    assert '"tr-fastpath-edge-backend"' in edge_backend_tf
    assert "connection_draining_timeout_sec = 60" in edge_backend_tf
    cloud_armor_tf = (ROOT / "infra" / "cloud_armor.tf").read_text(encoding="utf-8")
    assert "priority    = 1150" in cloud_armor_tf and "count        = 12000" in cloud_armor_tf
    fastpath_tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert "f2d71bb2e" in fastpath_tf

    # Every log line the section queries is never dropped by any Cloud Logging exclusion.
    queried_entries = [
        journal("2026/12/24 10:00:00 fastpath edge policy: poll status=200 outcome=installed sha256=abc issued_at=1"),
        journal("2026/12/24 10:00:00 fastpath edge snapshot: poll status=200 outcome=installed sha256=abc"),
        journal('2026/12/24 10:02:00 fastpath edge settles: arrived=10 answered=8 wires={"async_v1":10}'),
        journal("fastpath.settle_differs authorization_id=gwa-1 what=answer python=200 members=-", severity="ERROR"),
        run_line(
            "INFO trusted_router.services.edge_policy_publisher edge policy published: sha256=abc size=900 issued_at=1"
        ),
    ]
    for entry in queried_entries:
        for exclusion in EXCLUSIONS:
            assert not matches_either_way(_filter(exclusion), entry), (exclusion, entry)
