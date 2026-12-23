"""Runbook checks for step 11's "Answering settles" procedure.

Holds docs/runbooks/fastpath-deploy.md ("Answering settles") to the
prerequisites, sizes, reference hundredth, rollout checks, gate commands,
not-yet-buildable reader notes, and rollback order required by
docs/design/fast-admission-terminals.md (sections 1, 5.1, 8, and 8.1), and
checks that every environment variable, script, flag, and file the section
names exists in the repository.
"""

from __future__ import annotations

import ast
import re
import shlex
import subprocess
import textwrap
from pathlib import Path

import pytest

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
    assert len(blocks) == 9
    for block in blocks:
        checked = subprocess.run(  # noqa: S603 - syntax check only, executes nothing
            ["bash", "-n"],  # noqa: S607
            input=textwrap.dedent(block),
            capture_output=True,
            text=True,
            check=False,
        )
        assert checked.returncode == 0, checked.stderr


def test_answering_settles_prerequisites_and_not_yet_buildable_prereqs() -> None:
    """Prerequisites pin the exact settings, step 8 at 100, step 10 Go release
    and weight 100 with its gate met, four-region active-revision checks, clean
    policy and snapshot polls, synthetic match, and the two not-yet-buildable
    prerequisite items."""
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
        "Every serving node runs the commit pinned in `infra/fastpath.tf` (`f2d71bb2e`, `#3802`, or later), which "
        "reads `fastpath_edge_settles` including `answer_workspaces` and `answer_percent`, answers settles, and sets "
        "`Stopping` past the 24 s settle route timeout.",
        "Confirm `fastpath_edge_settle_weight = 100` in `infra/fastpath_edge_backend.tf` is live on "
        "`trusted-router-control-map`:",
        "Confirm step 10's 24-hour counted gate day at weight `100` passed (\"Raising the settle route weight\", step "
        "5): `scripts/fastpath/comparison_day.py` invoked with `--of settle` exited `0`, and step 10's three-step "
        "marked-winner origin reconciliation passed with `problem_count = 0`, zero pending packs, and zero "
        "quarantined settles.",
        "Confirm the production `settle_shapes` coverage check over 7 to 30 daily files "
        "(`docs/runbooks/fastpath-terminal-counts.md`) exited `0`:",
        "Today `proofs/code_guards.py` checks only `AuditorCommit`, `RecordHandover`, `TerminalOrder`, and "
        "`WinnerRepair`; `proofs/SettleAnswers.code.toml` does not exist yet (`proofs/README.md` lists it as "
        "planned).",
        "Today `fastpath/internal/service/service.go` writes `fastpath.settle_differs` through `writeError` as plain "
        "error text without `labels.fastpath_alert`, and no Cloud Monitoring alert policy in "
        "`infra/fastpath_alerts.tf`, `infra/fastpath_control_plane_alerts.tf`, or `scripts/deploy/gateway-alerts/` "
        "matches `fastpath.settle_differs`.",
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


def test_answering_settles_sizes_hundredth_and_node_verification() -> None:
    """Sizes cover one workspace, a tenth, and all with step 11's independent
    reference hundredth, two qualifying days with the twelve-hour split rule
    and continuous coverage, and node-level policy installation checks."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    sizes_part = section.split("**Then answer**", 1)[1].split("### Closing off an answering size, or a day", 1)[0]
    flat = " ".join(sizes_part.split())

    for sentence in (
        "Set `TR_FASTPATH_EDGE_SETTLE_WORKSPACES=\"WS\"` and `TR_FASTPATH_EDGE_SETTLE_PERCENT=0` (or leave "
        "`TR_FASTPATH_EDGE_SETTLE_PERCENT` unset) in `scripts/deploy/rollout.sh`.",
        "**Size 2 (a tenth, `10`):** keep the first workspace in `TR_FASTPATH_EDGE_SETTLE_WORKSPACES=\"WS\"` (so it "
        "stays answering even if its step-11 share is 10 or higher) and set `TR_FASTPATH_EDGE_SETTLE_PERCENT=10` in "
        "`scripts/deploy/rollout.sh`.",
        "**Size 3 (all, `100`):** set `TR_FASTPATH_EDGE_SETTLE_WORKSPACES=\"\"` (or omit it) and set "
        "`TR_FASTPATH_EDGE_SETTLE_PERCENT=100` in `scripts/deploy/rollout.sh`.",
        "Of the marked `async-v1` authorizations whose settles the edge would answer, one in a hundred is held back "
        "by `marks.HeldBack(authorization_id, marks.StepAnswers)` (`sha256(\"11:\" + authorization_id)` mod 100 == 0 "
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


def test_answering_settles_gate_and_not_yet_buildable_readers_match_repo() -> None:
    """Gate subsection pins existing checks, marks unbuilt step-11 readers
    plainly without inventing commands, and every not-yet-buildable claim
    matches the current repository code."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    gate = _subsection(section, "Closing off an answering size, or a day")
    flat = " ".join(gate.split())

    for sentence in (
        "Hard: `failed` has nothing except 503s with `response_sent_by_backend` (Python's own designed retryable 503s "
        "passed through; Go answers no 5xx of its own other than 502 when upstream cannot be reached), and "
        "`throttled` is `0`.",
        "Any `fastpath.settle_differs` line blocks the next size, restarts the hold, and must be explained and added "
        "to the synthetic match corpus before restarting (design section 8.1).",
        "**No reader in the repository makes this reading yet; it is not yet buildable:**",
        "`scripts/fastpath/comparison_day.py` refuses `--size` and `--end` for `--of settle` (`--size` is accepted "
        "only for `--of heartbeat`), treats both `answered` and `asked.*` as wrong ends (`WRONG_WORDS[\"settle\"]` "
        "and `WRONG_PREFIXES`), ignores `held_back={...}` for `--of settle`, and checks `compared >= least` over all "
        "`totals` rather than `answered >= 1,000` and `held_back` compared `>= 10`.",
        "`scripts/fastpath/close_off.py` (`held-back`) reads Python's `metric=settle_held_back` (step 8's held-back "
        "hundredth), not the edge's `metric=edge_settles` `held_back={...}`, and has no subcommand to check "
        "`fastpath.settle_apart` authorizations (unlike `heartbeat-apart`).",
        "`fastpathwatch edge` (`fastpath/cmd/fastpathwatch/edge.go`) reads only `fastpath edge decide` lines and "
        "ignores `fastpath edge settles`.",
        "Step 10's marked-winner origin reconciliation script in \"Raising the settle route weight\", step 5, rejects "
        "`origin == \"edge\"` as a fault and assumes zero edge answers; and in the current code "
        "(`fastpath/internal/asyncsettle/record.go` and `fastpath/internal/edge/settle.go`), an edge-answered settle "
        "still sends `Origin: \"async_v1\"` rather than `\"edge\"`, so pack and authorization `settle_origins` do not "
        "separate edge-answered settles from Python-answered `async-v1` settles.",
        "Do not pass step 11 logs to `comparison_day.py --of settle` expecting exit 0 until a step-11 reader is built "
        "and tested.",
        "Every covering window from `floor_10m(S)` through `window_of(R)` must be `complete=true`, with zero "
        "`differing`, zero missing records or rows, zero `over_2m`, zero `untimed`, `python_short` within "
        "`--too-large`, and 99 percent of timed full records (`timed - short_timed` over complete windows inside "
        "`[S, E)`) ready and written under 30 seconds.",
    ):
        assert sentence in flat, sentence

    # The section never invents a command invoking comparison_day.py for step 11.
    for block in _bash_blocks(section):
        assert "comparison_day.py" not in block, block

    diff_blocks = [b for b in _bash_blocks(gate) if "fastpath.settle_differs" in b]
    assert len(diff_blocks) == 1
    assert 'test "$(wc -l < edge_settle_differs.log)" -eq 0' in diff_blocks[0]

    # Hold each not-yet-buildable claim to the current codebase so adding the
    # missing reader or alert requires updating the runbook.
    assert "answered" in comparison_day.WRONG_WORDS["settle"]
    assert "asked" in comparison_day.WRONG_PREFIXES
    with pytest.raises(ValueError, match="--size is only for --of heartbeat"):
        comparison_day.day([], "settle", 0, 3_600_000, {}, size=True)

    _, close_off_cmds = _python_cli_flags_and_subcommands(ROOT / "scripts" / "fastpath" / "close_off.py")
    assert "settle-apart" not in close_off_cmds

    watch_edge = (ROOT / "fastpath" / "cmd" / "fastpathwatch" / "edge.go").read_text(encoding="utf-8")
    assert 'jsonPayload.MESSAGE:"fastpath edge decide"' in watch_edge
    assert "fastpath edge settles" not in watch_edge

    for alert_tf in ("fastpath_alerts.tf", "fastpath_control_plane_alerts.tf"):
        assert "settle_differs" not in (ROOT / "infra" / alert_tf).read_text(encoding="utf-8")
    service_go = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    assert "LogDiff: func(line string) { writeError(alertOutput, line) }," in service_go

    code_guards_py = (ROOT / "proofs" / "code_guards.py").read_text(encoding="utf-8")
    assert '"SettleAnswers"' not in code_guards_py
    assert not (ROOT / "proofs" / "SettleAnswers.code.toml").exists()

    record_go = (ROOT / "fastpath" / "internal" / "asyncsettle" / "record.go").read_text(encoding="utf-8")
    assert 'settleOriginAsyncV1           = "async_v1"' in record_go
    assert "Origin: settleOriginAsyncV1," in record_go
    settle_go = (ROOT / "fastpath" / "internal" / "edge" / "settle.go").read_text(encoding="utf-8")
    assert "ans, cause := admitter.SettleByOwner(ctx, ask.Settle)" in settle_go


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
    settles exists, except proofs/SettleAnswers.code.toml which the section
    explicitly notes does not exist yet."""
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
    } <= set(paths)

    explicitly_absent = {"proofs/SettleAnswers.code.toml"}
    for rel in paths:
        target = ROOT / rel
        if rel in explicitly_absent:
            assert not target.exists(), f"{rel} now exists; update the runbook's not-yet-buildable note"
        elif rel.endswith("/"):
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
    for flag in ("--of", "--end", "--size"):
        assert flag in section and flag in comp_flags, flag

    close_flags, close_cmds = _python_cli_flags_and_subcommands(ROOT / "scripts" / "fastpath" / "close_off.py")
    for subcmd in ("age", "waiting", "windows", "held-back", "heartbeat-apart"):
        assert subcmd in section and subcmd in close_cmds, subcmd
    for flag in ("--day-end", "--size-end", "--of", "--too-large"):
        assert flag in section and flag in close_flags, flag

    obs_actions = {opt for action in terminal_observed.build_parser()._actions for opt in action.option_strings}
    assert "--check" in section and "--check" in obs_actions

    # Every --flag named anywhere in the section belongs to a checked repo script
    # or to one of the standard gcloud, curl, or systemctl flags used in the blocks.
    external_flags = {"--data-urlencode", "--format", "--global", "--limit", "--project", "--region", "--value"}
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

    watch_main = (ROOT / "fastpath" / "cmd" / "fastpathwatch" / "main.go").read_text(encoding="utf-8")
    assert 'args[0] == "edge"' in watch_main and "fastpathwatch edge" in section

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
        run_line("INFO trusted_router.services.edge_policy_publisher edge policy published: sha256=abc size=900 issued_at=1"),
    ]
    for entry in queried_entries:
        for exclusion in EXCLUSIONS:
            assert not matches_either_way(_filter(exclusion), entry), (exclusion, entry)
