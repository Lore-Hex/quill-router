"""Runbook checks for step 11's "Answering settles" procedure.

Holds docs/runbooks/fastpath-deploy.md ("Answering settles") to the
prerequisites, blocking gaps, release ordering, sizes, reference hash,
rollout checks, gate commands, per-node ten-minute coverage, transition
rules, alert checklists, read-only behavior, origin reconciliation, and
rollback order required by docs/design/fast-admission-terminals.md
(sections 1, 5.1, 8, and 8.1), and checks that every environment variable,
script, flag, file, and Cloud Logging filter the section names matches the
repository.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import textwrap
from pathlib import Path
from typing import Any

import pytest

from scripts.fastpath import comparison_day, instances_left
from tests.terminal_corpus import observed as terminal_observed
from tests.test_logging_sampling import (
    EXCLUSIONS,
    _filter,
    journal,
    lb,
    matches,
    matches_either_way,
    run_line,
)
from trusted_router.config import Settings
from trusted_router.services import fastpath_shares

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"
LISTS_SCRIPT = ROOT / "scripts" / "deploy" / "fastpath_lists.sh"
BASH = shutil.which("bash") or "/bin/bash"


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
    return [textwrap.dedent(b) for b in re.findall(r"^ *```bash\n(.*?)^ *```$", text, re.MULTILINE | re.DOTALL)]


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


def _validate_style_and_bash_hygiene(section: str) -> None:
    """Check plain style, no real UUIDs, valid bash syntax, no errexit-hiding
    subshells or echo command substitutions, and no hardcoded calendar dates."""
    assert "\u2014" not in section and "\u2013" not in section
    assert "not yet buildable" not in section.lower()
    uuid_pattern = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
    assert not uuid_pattern.search(section), "section must name no real workspace UUID"
    for real_uuid in uuid_pattern.findall(LISTS_SCRIPT.read_text(encoding="utf-8")):
        assert real_uuid not in section, real_uuid

    blocks = _bash_blocks(section)
    assert len(blocks) == 19, len(blocks)
    date_re = re.compile(r"\b20[0-9]{2}-[0-9]{2}-[0-9]{2}\b")
    for block in blocks:
        checked = subprocess.run(  # noqa: S603 - syntax check only, executes nothing
            [BASH, "-n"],
            input=block,
            capture_output=True,
            text=True,
            check=False,
        )
        assert checked.returncode == 0, checked.stderr
        assert "set -euo pipefail" in block, f"block must enable set -euo pipefail:\n{block[:160]}"
        assert not re.search(r"\)\s*\|\|", block), f"subshell before || disables errexit:\n{block[:160]}"
        assert not re.search(r"\becho\b[^\n]*\$\(", block), f"echo hides command substitution failure:\n{block[:160]}"
        assert not date_re.search(block), f"bash block must not hardcode a calendar date:\n{block[:160]}"
        assert not re.search(r"^\s*DEPLOYED=20", block, re.MULTILINE), "block must not overwrite DEPLOYED"


def _validate_prerequisites(section: str) -> None:
    """Validate prerequisites, rollout block, release ordering, missing-and-blocking
    evidence items, read-only behavior, and built section 8.1 gates."""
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
        "Python can answer any request in either order, and stopping answers moves back at any time without a census "
        "or a wait for open rows.",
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
        "**Read-only mode (`TR_READ_ONLY=1`).** When `TR_READ_ONLY=1` (`settings.read_only`) is set on "
        "`trusted-router` for planned maintenance, `read_only_middleware` (`src/trusted_router/middleware.py`) "
        "refuses `POST /internal/gateway/settle` with `503` (`Retry-After: 1800`), and `edge_settles` in "
        "`src/trusted_router/services/edge_policy_publisher.py` omits `answer_workspaces` and `answer_percent` from "
        "`fastpath_edge_settles` while still publishing `epoch`, `journal_region`, `keys`, and `decide_route` for "
        "comparison.",
        "**Size 1 does not start until every gate and reading step 11 requires exists, is applied, and has passed "
        "against production.** No size begins and no day qualifies while any required gate, test, alert policy, or "
        "reader is missing. Manual log inspection cannot satisfy an automatic paging requirement.",
        "Confirm step 8's second day at `TR_FASTPATH_SETTLE_MARK_PERCENT=100` has counted (\"Marking settles\"), "
        "`TR_FASTPATH_FULL_RECORD=true`, `TR_FASTPATH_MARKED_SETTLES=true`, and `TR_FASTPATH_SETTLE_FOLLOWUPS=true` "
        "are live across every `trusted-router` region and copied to `trusted-router-settle-drain`, every serving "
        "node runs with `-write-settles`, and `tr_lease_quarantine` has no unresolved entry",
        "Every serving node runs a release built after the commit pinned in `infra/fastpath.tf` (`f2d71bb2e`, "
        "`#3802`), which reads `fastpath_edge_settles` including `answer_workspaces` and `answer_percent`, answers "
        'settles with origin `"edge"` (`fastpath/internal/edge/settle.go`), and sets `Stopping` past the 24 s settle '
        "route timeout.",
        "the unit's stop timeout is `1min`, and the backend's draining timeout is `60`:",
        "Reading revision environment variables confirms static configuration only; it does not read each live "
        "process's loaded signer or effective journal region (`ticket_authority(runtime)` in "
        "`edge_policy_publisher.py`), which can still publish a valid signed policy with `fastpath_edge_settles` "
        "absent (`tests/test_edge_policy_publish.py`).",
        "zero `outcome=refused`, `outcome=unavailable`, `outcome=failed` (`fastpath/internal/edge/poll.go`), or "
        "`expired` entries.",
        "Confirm `fastpath_edge_settle_weight = 100` in `infra/fastpath_edge_backend.tf` is live on "
        "`trusted-router-control-map`:",
        "Confirm `/internal/gateway/settle` carries `routeAction.timeout.seconds = 24` with weight `100` on "
        "`tr-fastpath-edge-backend` and `0` on `trusted-router-control-terminal-c1-backend`",
        "busiest minute across both backends under 6,000, half of the 12,000 requests per minute per-IP limit in "
        "`infra/cloud_armor.tf` rule 1150",
        "Confirm step 10's 24-hour counted gate day at weight `100` ran after the synthetic match passed "
        "(prerequisite step 5) on the exact same compared releases throughout (including when step 10's day shares "
        "step 8's second day at `TR_FASTPATH_SETTLE_MARK_PERCENT=100`), with no change to compared code or pricing "
        "during the day:",
        '`"TR Gateway: settle unavailable surge"` (`scripts/deploy/gateway-alerts/billing-settle-unavailable.yaml`)',
        "Design section 8.1 requires the synthetic match to pass before the production gate day begins, on the exact "
        "router, fast-path, and gateway commits running throughout that day (including when step 10's day shares "
        "step 8's second day).",
        "Any change to compared code or pricing between the dispatch and the end of the day restarts both the full "
        "dispatch and the production day.",
        "keeping a retired key listed for 55 hours at a rotation is an operator procedure in "
        "`docs/runbooks/fastpath-key-rotation.md`, not a test",
        "for at least 7 consecutive days, reaching 30 daily files once 30 days are available, and run "
        "`tests.terminal_corpus.observed --check` over all of those daily files together (never a single day's file, "
        "because `tests/terminal_corpus/observed.py` accepts one file without checking earlier days):",
        "Confirm `proofs/code_guards.py` (and `.github/workflows/proofs-code-guards.yml` planting `SettleAnswers`) "
        "passed on the commits being gated, covering every rested-on guard in `proofs/SettleAnswers.guards.toml` "
        "including the edge answering line (`fastpath/internal/edge/settle.go`) and the hold-out of the reference "
        "hundredth (`marks.HeldBack(..., marks.StepAnswers)`):",
        "Confirm the Terraform-managed log-based metric `logging.googleapis.com/user/fastpath_settle_differs` and "
        'alert policy `"TR Fast path: settle_differs"` (`docs/runbooks/fastpath-alerts.md`, "Edge settle differences '
        '(`settle_differs`)") are applied and enabled in `quill-cloud-proxy`, matching every '
        "`fastpath.settle_differs ` ERROR line from `fastpath.service` in `fastpath_journal` with no exclusion in "
        "`infra/logging_sampling.tf` dropping it. Manual log inspection cannot satisfy this paging requirement.",
        "**Missing and blocking (edge retired-key calendar case):** `tests/test_fastpath_calendar.py` explicitly "
        "leaves the edge retired-key case unbuilt: no test exercises the Go edge keeping a retired ticket-verifying "
        "key for five minutes past its edge-policy cache and clock skew (design sections 5.1 and 8.1). Size 1 is "
        "blocked until this test exists and passes in the gated dispatch.",
        "**Missing and blocking (edge old signed policy kept for a minute fault case):** "
        "`test_authority_epoch_and_journal_region_change` in `tests/conformance/test_fastpath_faults_native.py` "
        "exercises separate Python router runtimes rather than a Go edge node retaining its old signed policy for "
        "its minute while tickets signed before and after an epoch or journal-region change arrive at both (design "
        "section 8.1). Size 1 is blocked until this Go-node fault test exists and passes in the gated dispatch.",
        "**Missing and blocking (deployed infrastructure retention and alert-window read):** Design section 8.1 "
        "requires reading deployed infrastructure retention and alert windows in `quill-cloud-proxy` (Spanner table "
        "deletion policies, Pub/Sub topic and subscription retention, and deployed Cloud Monitoring alert policy "
        "windows and thresholds) and holding them to the plan's numbers, not only checking repository Terraform and "
        "schema source files in CI. No reader in the repository makes this deployed read; Size 1 is blocked until it "
        "exists and passes against production.",
        "**Missing and blocking (edge continuing shape-signature counts):** Design section 8.1 requires the edge to "
        "continue counting settle shape signatures in its minute line from step 10 onward so shape-signature coverage "
        "continues once Python no longer answers settles. Go's `fastpath edge settles:` minute line reports only "
        "`wires`, `ends`, and `reasons` (`fastpath/internal/edge/settle.go`), which cannot establish shape-signature "
        "coverage. Size 1 is blocked until the edge emits shape-signature counts and a reader checks them.",
        "**Missing and blocking (installed `fastpath_edge_settles` policy-content reader):** Neither "
        "`edge_policy_publisher.py` (`edge policy published:`) nor `fastpath/internal/edge/policy.go` (`fastpath "
        "edge policy: poll status=200 outcome=installed`) logs the body of `fastpath_edge_settles`, and no reader in "
        "the repository verifies the installed policy's `answer_workspaces`, `answer_percent`, `epoch`, "
        "`journal_region`, and `keys`.",
    ):
        assert sentence in flat, sentence

    blocks = _bash_blocks(prereqs)
    router_blocks = [b for b in blocks if "resolve_active_revision.py" in b]
    assert len(router_blocks) == 1
    for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1"):
        assert f"trusted-router/{region}" in router_blocks[0]
    assert '"TR_FASTPATH_SETTLE_MARK_PERCENT": "100"' in router_blocks[0]
    assert "TR_READ_ONLY" in router_blocks[0]

    poll_blocks = [b for b in blocks if "fastpath edge policy:" in b and "fastpath edge snapshot:" in b]
    assert len(poll_blocks) == 1
    assert 'labels.unit=\\"fastpath.service\\"' in poll_blocks[0]
    assert '--limit=5000' in poll_blocks[0] and 'test "$lines" -lt 5000' in poll_blocks[0]

    observed_blocks = [b for b in blocks if "tests.terminal_corpus.observed" in b]
    assert len(observed_blocks) == 1
    assert 'test "${#SHAPE_FILES[@]}" -ge 7' in observed_blocks[0]
    assert 'test "${#SHAPE_FILES[@]}" -le 30' in observed_blocks[0]
    assert '--check "${SHAPE_FILES[@]}"' in observed_blocks[0]

    guard_blocks = [b for b in blocks if "proofs/code_guards.py" in b]
    assert len(guard_blocks) == 1
    assert "proofs/code_guards.py SettleAnswers" in guard_blocks[0]


def _validate_sizes_and_start(section: str) -> None:
    """Validate size settings, async workspace eligibility, exact reference
    hash, fixed size start S, separate installation evidence, and Monitoring."""
    sizes_part = section.split("**Then answer**", 1)[1].split("### Closing off an answering size, or a day", 1)[0]
    flat = " ".join(sizes_part.split())

    assert 'as "Marking settles" and "Marking heartbeats" choose a first workspace' not in flat
    assert '`sha256("11:" + authorization_id)` mod 100 == 0' not in flat

    for sentence in (
        "only once every prerequisite and every missing-and-blocking item above exists and has passed against "
        "production,",
        'no `"TR Gateway: billing path 5xx"`, `"TR Gateway: settle 503 not marked retryable"`, `"TR Gateway: settle '
        'unavailable surge"`, `"TR Fast path"`, `"TR Fast path control plane"`, or settle follow-up alert is open,',
        'choose one workspace by id (like "Marking heartbeats" chooses a single busy workspace for its first size; '
        '"Marking settles" begins at a tenth; name no real workspace here):',
        "already marked for settles (`TR_FASTPATH_SETTLE_MARK_PERCENT=100`), eligible for async settle "
        "(`TakesSettles` in `fastpath/internal/edge/settle.go` and "
        "`fastpath/internal/routingsnapshot/edgepolicy.go`: covered by `TR_ASYNC_SETTLE_PILOT_WORKSPACES` when "
        "non-empty, and never on `TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES` in all mode, which `TakesSettles` "
        "rejects as `passed.not_taken`), covered by `TR_FASTPATH_EDGE_ASYNC_TICKET_WORKSPACES`, and backed by "
        "observed evidence (from step 10's counted day and `leased_wire` counts) that it receives enough eligible "
        "ticketed leased `async-v1` requests to produce at least `1,000` edge-answered marked `async-v1` settles "
        "(`answered`) and compare at least `10` of its step-11 held-back hundredth on its own",
        'Set `TR_FASTPATH_EDGE_SETTLE_WORKSPACES="WS"` and `TR_FASTPATH_EDGE_SETTLE_PERCENT=0` (or leave '
        "`TR_FASTPATH_EDGE_SETTLE_PERCENT` unset) in `scripts/deploy/rollout.sh`.",
        '**Size 2 (a tenth, `10`):** keep the first workspace in `TR_FASTPATH_EDGE_SETTLE_WORKSPACES="WS"` (so it '
        "stays answering even if its step-11 share is 10 or higher) and set `TR_FASTPATH_EDGE_SETTLE_PERCENT=10` in "
        "`scripts/deploy/rollout.sh`.",
        '**Size 3 (all, `100`):** set `TR_FASTPATH_EDGE_SETTLE_WORKSPACES=""` (or omit it) and set '
        "`TR_FASTPATH_EDGE_SETTLE_PERCENT=100` in `scripts/deploy/rollout.sh`.",
        "one in a hundred is held back by `marks.HeldBack(authorization_id, marks.StepAnswers)`, which takes the "
        'first eight bytes of `sha256("11:" + authorization_id)` as a big-endian unsigned 64-bit integer modulo '
        "`100` and holds the authorization back when the remainder is `0` (`binary.BigEndian.Uint64(sum[:8]) % 100 "
        '== 0` in `fastpath/internal/marks/marks.go`, matching `int.from_bytes(digest[:8], "big") % 100 == 0` in '
        "`fastpath_shares.held_back(authorization_id, 11)` in `src/trusted_router/services/fastpath_shares.py`; in "
        "`fastpath/testdata/settle_marks_v1.json`, `gwa-00000000000000000000000000000042` has step-11 share `0`, not "
        "the full-digest remainder `77`).",
        "Size 2 shares Day 1 only if Size 1 is closed off early enough for Size 2's fixed start `S2` (two minutes "
        "after Size 2's last regional deploy ended) to land at or before `D0 + 12h`, leaving Size 2 at least twelve "
        "hours of Day 1 to reach its own `1,000` answered settles and `10` held-back compared.",
        "Never jump from one workspace straight to all in one day.",
        "without imposing a size's `1,000` answered or `10` held-back traffic minimum on a short transition span.",
        "Any change to compared code or pricing during a day restarts both the synthetic match and the day.",
        "**Fixed size start (`S`):** Define `S` as two minutes after `DEPLOYED` (`DEPLOYED + 2m`), matching "
        '"Marking settles" and "Marking heartbeats". Never let a later installation observation become `S`, because '
        "a delayed observation would slide Day 1's twelve-hour deadline (`D0 + 12h`).",
        "An edge policy lives 60 seconds (`PolicyLifetimeSeconds = 60`, refreshed every 15 seconds in "
        "`fastpath/internal/routingsnapshot/edgepolicy.go`), so policy expiry alone only drops an old copy and cannot "
        "guarantee that every node replaced it with the new revision's policy.",
        "zero `outcome=refused`, `outcome=unavailable`, `outcome=failed` (`fastpath/internal/edge/poll.go`), or "
        "`expired` entries:",
        "Matching `sha256` proves which signed policy arrived on each node, and aggregate `answered > 0` below shows "
        "only that some settle was answered (not which `answer_workspaces` or `answer_percent` values are installed, "
        "so Size 1 traffic alone could appear to confirm Size 2); verifying the installed `fastpath_edge_settles` "
        "contents requires the missing-and-blocking policy-content reader named in prerequisite step 5.",
    ):
        assert sentence in flat, sentence

    blocks = _bash_blocks(sizes_part)
    inst_blocks = [b for b in blocks if "instances_left.py" in b]
    assert len(inst_blocks) == 1
    ib = inst_blocks[0]
    assert ': "${DEPLOYED:?' in ib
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


def _validate_gate(section: str) -> None:
    """Validate gate commands, coverage requirements, transition exemption,
    designed-503 verification, surge alert, and wait past E + 10m."""
    gate = _subsection(section, "Closing off an answering size, or a day")
    flat = " ".join(gate.split())

    for sentence in (
        "Close off each size `[S, E)` and each 24-hour day `[S, S + 24h)` only after at least ten minutes past `E`",
        "Whenever `failed` contains any backend-sent 503, verify against `trusted-router`'s "
        "`async_settle.unavailable` log lines (`src/trusted_router/services/async_settle_handler.py`) that every "
        "exempted 503 actually qualified as a designed retryable response and that none of `\"TR Gateway: billing "
        "path 5xx\"`, `\"TR Gateway: settle 503 not marked retryable\"` "
        "(`scripts/deploy/gateway-alerts/billing-settle-503.yaml`), or `\"TR Gateway: settle unavailable surge\"` "
        "(`scripts/deploy/gateway-alerts/billing-settle-unavailable.yaml`, which fires on more than two "
        "non-`lease_recorded` designed 503s in ten minutes or more than five in an hour) fired.",
        "and `throttled` is `0`.",
        "pages automatically on any difference; manual log inspection cannot replace it.",
        "Any `fastpath.settle_differs` line blocks the next size, restarts the hold, and must be explained and added "
        "to the synthetic match corpus before restarting (design section 8.1).",
        "Because `edge_settle_served.txt` (like step 10's `served.txt`) keeps only a tenth of quick successes under "
        "1 s (`infra/logging_sampling.tf`), a serving node could omit twenty minutes of totals (for example across a "
        "process restart or on an unsampled node) without a sampled request in `edge_settle_served.txt` exposing it.",
        "It exits 0 only when the window is whole with every process counted from zero if it started within `[S, E)` "
        "regardless of what its first line carries, every settle that arrived has its end in the settle vocabulary, "
        "every numbered `fastpath.settle_apart` line reconciles both ways against each process's cumulative `totals` "
        "increase (`had[word] + 1` through `close.totals[word]`, plus any apart line numbered past the last totals "
        "line, because losing the last numbered apart line leaves no visible numbering gap), every missing final "
        "report (`last=0`, at most five) is verified unrelated to settles in its journal and named with "
        "`--explained`, every boundary failure (`differs`, `failed.*`, and `passed.no_rules` between lines straddling "
        "`S` or `E`) is charged against the window while requests in flight at the first in-window line are "
        "subtracted from traffic totals,",
        "at least `1,000` settles were answered by the edge strictly within `[S, E)` after subtracting in-flight "
        "requests at the first in-window line (`served >= 1000`), and step 11's reference hundredth compared at least "
        "`10` settles strictly within `[S, E)` after subtracting those in-flight requests (`held_back_compared >= "
        "10`).",
        "**Transition intervals (`[E1, S2)` and `[D1, S3)`) do not inherit size traffic minimums.** Design section "
        "8.1 applies the `1,000` answered and `10` held-back minimums per size, never to a short deployment "
        "transition interval: a clean twenty-minute transition with thirty answers must pass once both adjacent sizes "
        "independently meet their own minimums.",
        "Check every authorization counted apart in `apart.txt` with `scripts/fastpath/close_off.py` (`settle-apart`).",
        "Every covering window from `floor_10m(S)` through `window_of(R)` must be `complete=true`, with zero "
        "`differing`, zero missing records or rows, zero `over_2m`, zero `untimed`, `python_short` within "
        "`--too-large`, and 99 percent of timed full records (`timed - short_timed` over complete windows inside "
        "`[S, E)`) ready and written under 30 seconds.",
        'None of `"TR Gateway: billing path 5xx"`, `"TR Gateway: settle 503 not marked retryable"`, `"TR Gateway: '
        'settle unavailable surge"`, `"TR Fast path"` alerts (`settle_differs`,',
        "`outcome=refused`, `outcome=unavailable`, `outcome=failed`, or `expired`.",
    ):
        assert sentence in flat, sentence

    gate_blocks = _bash_blocks(gate)
    diff_blocks = [b for b in gate_blocks if "edge_settle_differs.log" in b]
    assert len(diff_blocks) == 1
    assert 'labels.unit=\\"fastpath.service\\"' in diff_blocks[0]
    assert 'jsonPayload.MESSAGE:\\"fastpath.settle_differs \\"' in diff_blocks[0]
    assert "severity>=ERROR" in diff_blocks[0]
    assert "--limit=1000" in diff_blocks[0]
    assert 'test "$lines" -lt 1000' in diff_blocks[0]
    assert 'test "$lines" -eq 0' in diff_blocks[0]

    comp_blocks = [b for b in gate_blocks if "scripts/fastpath/comparison_day.py" in b]
    assert len(comp_blocks) == 3
    assert any("--of settle --size" in b and "--end" not in b for b in comp_blocks)
    assert any("--of settle --size" in b and '--end "$E"' in b for b in comp_blocks)
    assert any("--of settle --size" in b and '--end "$TRANS_END"' in b for b in comp_blocks)

    apart_blocks = [b for b in gate_blocks if "scripts/fastpath/close_off.py settle-apart" in b]
    assert len(apart_blocks) == 2
    assert all("--comparison settle-comparison.json" in b for b in apart_blocks)

    cov_blocks = [b for b in gate_blocks if "continuous 10m coverage ok" in b]
    assert len(cov_blocks) == 1

    rec_blocks = [b for b in gate_blocks if "marked_winners_by_origin" in b]
    assert len(rec_blocks) == 1
    assert ': "${S:?' in rec_blocks[0] and ': "${E:?' in rec_blocks[0] and ': "${T:?' in rec_blocks[0]


def _validate_rollback(section: str) -> None:
    """Validate rollback order, partial vs complete stop checks, complete
    Monitoring pipeline (no standalone instances_left.py), and the step 12
    second-mark reader floor."""
    rollback = _subsection(section, "Stopping edge settle answers, and going back")
    flat = " ".join(rollback.split())

    for sentence in (
        "The way back follows design section 8's order: **the policy's workspaces first, then the route.**",
        "No lease census and no wait for open rows is needed to stop Go from answering settles alone (step 1) or to "
        "set the settle route weight back to `0` (step 2):",
        "to stop Go from answering settles completely in a hurry, clear `TR_FASTPATH_EDGE_SETTLE_WORKSPACES` (set to "
        "`\"\"` or remove it from `ENV_VARS`) and set `TR_FASTPATH_EDGE_SETTLE_PERCENT=0` (or remove it from "
        "`ENV_VARS`) in `scripts/deploy/rollout.sh`,",
        "zero `outcome=refused`, `outcome=unavailable`, `outcome=failed`, or `expired` entries",
        "**Complete stop (`TR_FASTPATH_EDGE_SETTLE_WORKSPACES=\"\"` and `TR_FASTPATH_EDGE_SETTLE_PERCENT=0`):** "
        "Reserve the zero-answers check for a complete stop only, and never accept an idle minute with `arrived=0` "
        "as proof. Over a non-idle window after `STOPPED` (`DEPLOYED + 2m`) where `async_v1` settles actually "
        "arrived on the edge (`arrived > 0`), confirm every serving node's `fastpath edge settles: arrived=` lines "
        "and `metric=edge_settles` deltas show `answered=0`, and confirm zero new marked winners with origin "
        '`"edge"` after `STOPPED`.',
        "With `TR_FASTPATH_EDGE_SETTLES=true` still on and `fastpath_edge_settle_weight = 100`, every settle passes "
        "back to Python while step 10's shadow comparison continues. This is all that is done in a hurry for a fault "
        "in Go's answering path alone.",
        "**Partial rollback (stepping back one size, such as from `10` back to the named workspace `WS`, or from "
        "`100` back to `10`):** Do not require `answered=0`, because the intended remaining cohort should continue "
        "producing `answered` settles. Verify the intended remaining cohort separately:",
        "Follow \"Raising the settle route weight\", step 6: set `fastpath_edge_settle_weight = 0` in "
        "`infra/fastpath_edge_backend.tf`, merge, and apply via `.github/workflows/infra-apply.yml` (`0 to add, 1 to "
        "change, 0 to destroy` on `google_compute_url_map.control`).",
        "Stopping answers alone (step 1) and setting route weight `0` (step 2) remain census-free.",
        "`scripts/deploy/rollout.sh` enables `TR_FASTPATH_MARKED_HEARTBEATS=true`, a Go binary from before "
        "`f2d71bb2e` (`#3802`) refuses both the second-mark policy members (`fastpath_heartbeat_mark_workspaces`, "
        "`fastpath_heartbeat_mark_percent`) and `SettleOf.Endpoint` on `/v1/settle` needed by an open second-marked "
        "stream, and a Python router from before step 12 mishandles open second-marked rows.",
        'Complete the full `TR_FASTPATH_MARKED_HEARTBEATS` rollback sequence in "Marking heartbeats" ("Stopping '
        'heartbeat marks, and going back", steps 1 to 6): clear `TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES=""` and '
        '`TR_FASTPATH_HEARTBEAT_MARK_PERCENT="0"` in `scripts/deploy/fastpath_lists.sh`, deploy every region, and '
        "where any second mark has been active or open second-marked rows may exist, wait an hour after `T`, run "
        "the applied lease census (`-yes`) with `T` until exit `0`, and confirm a fresh `open_second_marked = 0` "
        "check on `tr_gateway_authorization_by_mark` after the census; then set `TR_FASTPATH_MARKED_HEARTBEATS=false`",
        "Never pin any Go node below `6cca24c2e` once `lease_id` has been written (\"Taking a pinned release\"), and "
        "once any settle has been marked, no node or load generator goes back to a release from before the mark "
        "(\"Stopping, and going back\", step 7).",
    ):
        assert sentence in flat, sentence

    pos_policy = flat.index("1. **First: the policy's workspaces and percent")
    pos_route = flat.index("2. **Second: the route")
    pos_further = flat.index("3. **Going further back")
    assert pos_policy < pos_route < pos_further

    # Rollback must include a complete Monitoring pipeline block and no
    # standalone inline instances_left.py invocation lacking piped input.
    rb_blocks = _bash_blocks(rollback)
    inst_blocks = [b for b in rb_blocks if "scripts/fastpath/instances_left.py" in b]
    assert len(inst_blocks) == 1
    assert "monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries" in inst_blocks[0]
    assert "| python3 scripts/fastpath/instances_left.py" in inst_blocks[0]

    prose_only = re.sub(r"^ *```bash\n.*?^ *```$", "", rollback, flags=re.MULTILINE | re.DOTALL)
    assert not re.search(r"instances_left\.py\s+--serving", prose_only), (
        "inline rollback text must not show a standalone instances_left.py command without piped Monitoring input"
    )


def _validate_queries_and_paired_limits(section: str) -> None:
    """Validate every gcloud logging read query's unit, severity, bounds, and
    paired line-count limit check across the entire section."""
    blocks = _bash_blocks(section)
    logging_blocks = [b for b in blocks if "gcloud logging read" in b]
    assert len(logging_blocks) == 5, len(logging_blocks)

    for block in logging_blocks:
        # Pair every gcloud logging read with its redirected file, --limit=N, and test "$var" -lt N.
        reads = list(re.finditer(r"gcloud logging read\s+(.*?)\s+>\s+([A-Za-z0-9_.-]+)", block, re.DOTALL))
        assert reads, block
        for match in reads:
            cmd, outfile = match.group(1), match.group(2)
            lim_match = re.search(r"--limit=(\d+)", cmd)
            assert lim_match is not None, f"missing --limit on {outfile}"
            limit_val = lim_match.group(1)
            wc_match = re.search(rf'([A-Za-z_][A-Za-z0-9_]*)="\$\(wc -l < {re.escape(outfile)}\)"', block)
            assert wc_match is not None, f"missing wc -l check for {outfile}"
            var = wc_match.group(1)
            assert f'test "${var}" -lt {limit_val}' in block or f'test "${{{var}}}" -lt {limit_val}' in block, (
                f"missing paired limit check test \"${var}\" -lt {limit_val} for {outfile}"
            )
            if "fastpath_journal" in cmd:
                assert 'labels.unit=\\"fastpath.service\\"' in cmd, f"missing fastpath.service unit filter for {outfile}"
            assert "timestamp>=" in cmd, f"missing timestamp lower bound for {outfile}"
            if outfile in ("edge_settle_differs.log", "settles.log", "served_raw.txt"):
                assert "timestamp<" in cmd, f"missing timestamp upper bound for {outfile}"
            if outfile == "edge_settle_differs.log":
                assert "severity>=ERROR" in cmd
                assert 'jsonPayload.MESSAGE:\\"fastpath.settle_differs \\"' in cmd
                assert f'test "${var}" -eq 0' in block


def test_answering_settles_placement_style_and_bash_syntax() -> None:
    """Answering settles sits right after Marking settles and its subsections,
    contains no em or en dashes and no real workspace UUIDs, and every bash
    block passes bash -n without errexit-hiding patterns or fixed dates."""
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
    _validate_style_and_bash_hygiene(section)


def test_answering_settles_prerequisites_sizes_gate_and_rollback() -> None:
    """All four parts of Answering settles satisfy design section 8.1 and the
    built step 11 codebase pieces match what the runbook names."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    _validate_prerequisites(section)
    _validate_sizes_and_start(section)
    _validate_gate(section)
    _validate_rollback(section)
    _validate_queries_and_paired_limits(section)

    # Hold the reference hash statement to the real Python and Go implementations.
    auth_id = "gwa-00000000000000000000000000000042"
    digest = hashlib.sha256(f"11:{auth_id}".encode()).digest()
    assert int.from_bytes(digest[:8], "big") % 100 == 0
    assert int.from_bytes(digest, "big") % 100 == 77
    assert fastpath_shares.share(auth_id, 11) == 0
    assert fastpath_shares.held_back(auth_id, 11) is True
    marks_vectors = json.loads((ROOT / "fastpath" / "testdata" / "settle_marks_v1.json").read_text(encoding="utf-8"))
    assert {"id": auth_id, "share": 0, "step": 11} in marks_vectors["shares"]

    # Hold all five built step 11 pieces to the current codebase.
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


@pytest.mark.parametrize(
    ("case", "validator_name", "old", "new"),
    [
        ("f1_drop_size1_block", "prereqs", "**Size 1 does not start until every gate", "**Everything step 11 needs is live before"),
        ("f1_manual_paging", "prereqs", "Manual log inspection cannot satisfy an automatic paging requirement.", "Check logs by hand instead."),
        ("f2_drop_ordering", "prereqs", "ran after the\n   synthetic match passed", "ran before the\n   synthetic match"),
        ("f3_drop_retired_key", "prereqs", "**Missing and blocking (edge retired-key calendar case):**", "Retired key is optional:"),
        ("f3_drop_old_policy", "prereqs", "**Missing and blocking (edge old signed policy kept for a minute", "Old policy is optional:"),
        ("f3_drop_deployed_retention", "prereqs", "**Missing and blocking (deployed infrastructure retention", "Deployed retention is optional:"),
        ("f3_python_55h_claim", "prereqs", "is an operator procedure in `docs/runbooks/fastpath-key-rotation.md`,\n   not a test", "is enforced by CI tests"),
        ("f4_single_shape_file", "prereqs", 'test "${#SHAPE_FILES[@]}" -ge 7', 'test "${#SHAPE_FILES[@]}" -ge 1'),
        ("f4_drop_edge_shapes", "prereqs", "**Missing and blocking (edge continuing shape-signature counts):**", "Edge shape counts are optional:"),
        ("f5_drop_policy_reader", "prereqs", "**Missing and blocking (installed `fastpath_edge_settles` policy-content", "Policy reader is optional:"),
        ("f6_subshell_or_exit", "style", 'mv "$tmp" "$SERVING_FILE"\n   )', 'mv "$tmp" "$SERVING_FILE"\n   ) || exit 1'),
        ("f6_echo_cmd_subst", "style", 'printf \'%s %s %s\\n\' "$at" "$rev" "$summary" >> "$tmp"', 'echo "$at $rev $(cat /dev/null)" >> "$tmp"'),
        ("f7_fixed_date", "style", ': "${DEPLOYED:?set DEPLOYED to the UTC time when the last region deploy ended}"', "DEPLOYED=2026-12-24T10:00:00Z"),
        ("f8_full_digest_hash", "sizes", 'first\neight bytes of `sha256("11:" + authorization_id)`', '`sha256("11:" + authorization_id)`'),
        ("f9_drop_sampling_warning", "gate", "keeps only a tenth of quick successes under 1 s", "records every request"),
        ("f9_drop_apart_reconcile", "gate", "because losing the last numbered apart line leaves no visible\n     numbering gap", "without gaps"),
        ("f10_drop_transition_rule", "gate", "do not inherit size\n     traffic minimums.", "must reach 1,000 answers."),
        ("f11_partial_requires_zero", "rollback", "Do not require\n       `answered=0`,", "Require `answered=0`,"),
        ("f11_allow_idle_minute", "rollback", "never accept an idle minute with\n       `arrived=0` as proof.", "any minute with `answered=0` is proof."),
        ("f11_standalone_instances_left", "rollback", "Repeat the complete Cloud Monitoring pipeline", "Run `scripts/fastpath/instances_left.py --serving edge_settle_serving.txt`"),
        ("f12_drop_second_mark_floor", "rollback", "`TR_FASTPATH_MARKED_HEARTBEATS=true`", "`TR_FASTPATH_MARKED_HEARTBEATS=false`"),
        ("f13_prereq_mark_percent_10", "prereqs", "TR_FASTPATH_SETTLE_MARK_PERCENT=100", "TR_FASTPATH_SETTLE_MARK_PERCENT=10"),
        ("f13_prereq_mark_percent_script_10", "prereqs", '"TR_FASTPATH_SETTLE_MARK_PERCENT": "100"', '"TR_FASTPATH_SETTLE_MARK_PERCENT": "10"'),
        ("f13_gate_answer_count_1", "gate", "served >= 1000", "served >= 1"),
        ("f13_gate_answer_count_prose_1", "gate", "at least `1,000`\n     settles were answered", "at least `1`\n     settles were answered"),
        ("f13_rollback_percent_100", "rollback", "set\n     `TR_FASTPATH_EDGE_SETTLE_PERCENT=0`", "set\n     `TR_FASTPATH_EDGE_SETTLE_PERCENT=100`"),
        ("f13_rollback_complete_stop_percent_100", "rollback", "**Complete stop (`TR_FASTPATH_EDGE_SETTLE_WORKSPACES=\"\"` and\n       `TR_FASTPATH_EDGE_SETTLE_PERCENT=0`):**", "**Complete stop (`TR_FASTPATH_EDGE_SETTLE_WORKSPACES=\"\"` and\n       `TR_FASTPATH_EDGE_SETTLE_PERCENT=100`):**"),
        ("f14_drop_takes_settles", "sizes", "`TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES`", "`TR_ASYNC_SETTLE_SHADOW_WORKSPACES`"),
        ("f14_contradict_step8", "sizes", 'like "Marking\n  heartbeats" chooses a single busy workspace for its first size; "Marking\n  settles" begins at a tenth;', 'as "Marking settles" and "Marking heartbeats" choose a first workspace;'),
        ("f15_ambiguous_start", "sizes", "Define `S` as two minutes after `DEPLOYED`", "Write down the installation time as `S`"),
        ("f15_drop_outcome_failed_prereqs", "prereqs", "zero `outcome=refused`, `outcome=unavailable`, `outcome=failed`\n   (`fastpath/internal/edge/poll.go`), or `expired` entries.", "zero `outcome=refused`, `outcome=unavailable`, or `expired` entries."),
        ("f15_drop_outcome_failed", "gate", "`outcome=refused`, `outcome=unavailable`, `outcome=failed`, or `expired`.", "`outcome=refused`, `outcome=unavailable`, or `expired`."),
        ("f15_drop_outcome_failed_rollback", "rollback", "zero `outcome=refused`, `outcome=unavailable`, `outcome=failed`, or\n       `expired` entries", "zero `outcome=refused`, `outcome=unavailable`, or\n       `expired` entries"),
        ("f16_drop_surge_alert_gate", "gate", '`"TR Gateway: settle unavailable surge"`\n     (`scripts/deploy/gateway-alerts/billing-settle-unavailable.yaml`,', '`"TR Gateway: billing path 5xx"`\n     (`scripts/deploy/gateway-alerts/billing-settle-unavailable.yaml`,'),
        ("f16_drop_surge_alert_ongoing", "gate", '`"TR Gateway: settle unavailable surge"`, `"TR Fast path"`\n  alerts (`settle_differs`,', '`"TR Gateway: billing path 5xx"`, `"TR Fast path"`\n  alerts (`settle_differs`,'),
        ("f17_wrong_journal_unit", "queries", 'labels.unit=\\"fastpath.service\\"\n       AND jsonPayload.MESSAGE:\\"fastpath.settle_differs \\"', 'labels.unit=\\"other.service\\"\n       AND jsonPayload.MESSAGE:\\"fastpath.settle_differs \\"'),
        ("f17_mismatched_limit", "queries", "--limit=1000", "--limit=500"),
        ("read_only_removed", "prereqs", "**Read-only mode (`TR_READ_ONLY=1`).**", "Maintenance mode:"),
    ],
)
def test_mutating_each_requirement_fails_its_validator(
    case: str, validator_name: str, old: str, new: str,
) -> None:
    """Changing any pinned operational requirement, guard, blocker, filter, or
    limit breaks its corresponding validator."""
    validators = {
        "style": _validate_style_and_bash_hygiene,
        "prereqs": _validate_prerequisites,
        "sizes": _validate_sizes_and_start,
        "gate": _validate_gate,
        "rollback": _validate_rollback,
        "queries": _validate_queries_and_paired_limits,
    }
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    assert old in section, f"test fixture {case}: target text not found"
    mutated = section.replace(old, new, 1)
    assert mutated != section, case
    with pytest.raises(AssertionError):
        validators[validator_name](mutated)


def test_revision_check_block_validates_reads_and_settings_atomically(tmp_path: Path) -> None:
    """The four-region revision check writes valid lines accepted by
    instances_left.read_serving and fails without leaving a serving file when
    any gcloud call fails or any required setting is missing or wrong."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    rev_block = next(b for b in _bash_blocks(section) if "resolve_active_revision.py" in b)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_file = tmp_path / "stub_state.json"
    (bin_dir / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "state = json.loads(open(os.environ['STUB_STATE'], encoding='utf-8').read())\n"
        "args = sys.argv[1:]\n"
        "region = next(a.split('=', 1)[1] for a in args if a.startswith('--region='))\n"
        "if args[:3] == ['run', 'services', 'describe']:\n"
        "    if state.get('fail_service') == region:\n"
        "        sys.exit(1)\n"
        "    print(json.dumps({'status': {'traffic': [{'revisionName': f'trusted-router-{region}-001', 'percent': 100}]}}))\n"
        "elif args[:3] == ['run', 'revisions', 'describe']:\n"
        "    if state.get('fail_revision') == region:\n"
        "        sys.exit(1)\n"
        "    env = dict(state['env'])\n"
        "    print(json.dumps({'spec': {'containers': [{'env': [{'name': k, 'value': v} for k, v in env.items()]}]}}))\n"
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    (bin_dir / "gcloud").chmod(0o755)

    good_env = {
        "TR_FASTPATH_FULL_RECORD": "true",
        "TR_FASTPATH_MARKED_SETTLES": "true",
        "TR_FASTPATH_SETTLE_FOLLOWUPS": "true",
        "TR_FASTPATH_SETTLE_MARK_PERCENT": "100",
        "TR_FASTPATH_EDGE_SETTLES": "true",
        "TR_FASTPATH_EDGE_SETTLE_WORKSPACES": "ws-example",
        "TR_FASTPATH_EDGE_SETTLE_PERCENT": "0",
        "TR_ASYNC_SETTLE_ENABLED": "true",
        "TR_ASYNC_SETTLE_PROTECTION": "true",
        "TR_EDGE_POLICY_PUBLISH_ENABLED": "true",
        "TR_FASTPATH_PILOT_ALL": "true",
        "TR_PRIMARY_REGION": "us-central1",
        "TR_ASYNC_SETTLE_AUTHORITY_EPOCH": "1",
        "TR_ASYNC_SETTLE_TICKET_KID": "kid-1",
        "TR_ASYNC_SETTLE_TICKET_ISSUER": "https://api.example",
        "TR_ASYNC_SETTLE_TICKET_AUDIENCE": "router-settlement",
        "TR_ASYNC_SETTLE_TICKET_PRIVATE_KEY_FILE": "/secrets/ticket.pem",
    }

    def run_rev(state: dict[str, object], out_path: Path, expected_ws: str = "ws-example", expected_pct: str = "0") -> subprocess.CompletedProcess[str]:
        state_file.write_text(json.dumps(state), encoding="utf-8")
        return subprocess.run(  # noqa: S603
            [BASH, "-c", rev_block],
            cwd=ROOT,
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "STUB_STATE": str(state_file),
                "SERVING_FILE": str(out_path),
                "EXPECTED_WORKSPACES": expected_ws,
                "EXPECTED_PERCENT": expected_pct,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    ok_out = tmp_path / "serving_ok.txt"
    res = run_rev({"env": good_env}, ok_out)
    assert res.returncode == 0, res.stderr
    lines = ok_out.read_text(encoding="utf-8").splitlines()
    assert len(instances_left.read_serving(lines, expect=4)) == 4

    # A failed revision describe must fail the block and leave no serving file.
    fail_rev_out = tmp_path / "serving_fail_rev.txt"
    assert run_rev({"env": good_env, "fail_revision": "us-east4"}, fail_rev_out).returncode != 0
    assert not fail_rev_out.exists()

    # A failed service describe must also fail without leaving a serving file.
    fail_svc_out = tmp_path / "serving_fail_svc.txt"
    assert run_rev({"env": good_env, "fail_service": "us-central1"}, fail_svc_out).returncode != 0
    assert not fail_svc_out.exists()

    # Read-only enabled or wrong mark percent must fail without leaving a serving file.
    for bad_change in ({"TR_READ_ONLY": "1"}, {"TR_FASTPATH_SETTLE_MARK_PERCENT": "10"}, {"TR_FASTPATH_EDGE_SETTLE_PERCENT": "10"}):
        bad_out = tmp_path / f"serving_bad_{next(iter(bad_change))}.txt"
        assert run_rev({"env": {**good_env, **bad_change}}, bad_out).returncode != 0
        assert not bad_out.exists()


def test_shape_files_block_enforces_seven_to_thirty_daily_exports(tmp_path: Path) -> None:
    """The production settle_shapes check requires 7 to 30 daily files and
    refuses a single daily file."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    obs_block = next(b for b in _bash_blocks(section) if "tests.terminal_corpus.observed" in b)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv_log = tmp_path / "uv_argv.json"
    (bin_dir / "uv").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "open(os.environ['UV_LOG'], 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    (bin_dir / "uv").chmod(0o755)

    def run_with_count(n: int) -> subprocess.CompletedProcess[str]:
        files = " ".join(f"day-{i}.txt" for i in range(1, n + 1))
        script = f"SHAPE_FILES=({files})\n{obs_block}"
        return subprocess.run(  # noqa: S603
            [BASH, "-c", script],
            cwd=tmp_path,
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "UV_LOG": str(argv_log)},
            capture_output=True,
            text=True,
            check=False,
        )

    assert run_with_count(1).returncode != 0
    assert run_with_count(6).returncode != 0
    assert run_with_count(31).returncode != 0
    res = run_with_count(7)
    assert res.returncode == 0, res.stderr
    argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert argv[:4] == ["run", "python", "-m", "tests.terminal_corpus.observed"]
    assert argv[4] == "--check" and len(argv[5:]) == 7


def test_monitoring_instances_left_blocks_pipe_real_reader_for_rollout_and_rollback(tmp_path: Path) -> None:
    """Both Monitoring instances_left.py blocks (rollout and rollback) require
    DEPLOYED, pass piped Cloud Monitoring JSON to the real instances_left.py
    reader, pass when only the four active revisions have instances, and fail
    when an earlier revision still has an instance."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    inst_blocks = [b for b in _bash_blocks(section) if "scripts/fastpath/instances_left.py" in b]
    assert len(inst_blocks) == 2

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "assert sys.argv[1:] == ['auth', 'print-access-token']\n"
        "print('fake-token')\n",
        encoding="utf-8",
    )
    (bin_dir / "gcloud").chmod(0o755)

    # Stub curl synthesizes a valid aligned 10-minute Cloud Monitoring response
    # from the exact interval.startTime and interval.endTime arguments passed by
    # the runbook block, optionally adding a lingering old revision.
    (bin_dir / "curl").write_text(
        "#!/usr/bin/env python3\n"
        "import datetime as dt, json, os, sys\n"
        "args = sys.argv[1:]\n"
        "params = {}\n"
        "for i, a in enumerate(args):\n"
        "    if a == '--data-urlencode' and i + 1 < len(args) and '=' in args[i + 1]:\n"
        "        k, v = args[i + 1].split('=', 1)\n"
        "        params.setdefault(k, []).append(v)\n"
        "end = dt.datetime.strptime(params['interval.endTime'][0], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc)\n"
        "points = [{'interval': {'startTime': (end - dt.timedelta(minutes=k)).strftime('%Y-%m-%dT%H:%M:%SZ'), "
        "'endTime': (end - dt.timedelta(minutes=k)).strftime('%Y-%m-%dT%H:%M:%SZ')}, 'value': {'int64Value': '1'}} for k in range(10)]\n"
        "regions = ('us-central1', 'us-east4', 'europe-west4', 'southamerica-east1')\n"
        "series = [{\n"
        "    'metric': {'type': 'run.googleapis.com/container/instance_count'},\n"
        "    'resource': {'type': 'cloud_run_revision', 'labels': {'project_id': 'quill-cloud-proxy', "
        "'service_name': 'trusted-router', 'location': r, 'revision_name': f'trusted-router-{r}-002'}},\n"
        "    'metricKind': 'GAUGE', 'valueType': 'INT64', 'points': points,\n"
        "} for r in regions]\n"
        "if os.environ.get('STUB_OLD_REV') == '1':\n"
        "    series.append({\n"
        "        'metric': {'type': 'run.googleapis.com/container/instance_count'},\n"
        "        'resource': {'type': 'cloud_run_revision', 'labels': {'project_id': 'quill-cloud-proxy', "
        "'service_name': 'trusted-router', 'location': 'us-central1', 'revision_name': 'trusted-router-us-central1-001'}},\n"
        "        'metricKind': 'GAUGE', 'valueType': 'INT64', 'points': points,\n"
        "    })\n"
        "print(json.dumps({'unit': '1', 'timeSeries': series}))\n",
        encoding="utf-8",
    )
    (bin_dir / "curl").chmod(0o755)

    work = tmp_path / "mon"
    work.mkdir()
    (work / "scripts").symlink_to(ROOT / "scripts")
    (work / "edge_settle_serving.txt").write_text(
        "\n".join(
            f"trusted-router/{r} trusted-router-{r}-002 {{}}"
            for r in ("us-central1", "us-east4", "europe-west4", "southamerica-east1")
        )
        + "\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "DEPLOYED": "2000-01-01T00:00:00Z",
    }

    for idx, block in enumerate(inst_blocks):
        # Missing DEPLOYED fails immediately.
        no_dep = {k: v for k, v in env.items() if k != "DEPLOYED"}
        assert subprocess.run([BASH, "-c", block], cwd=work, env=no_dep, capture_output=True, check=False).returncode != 0, idx  # noqa: S603
        # Clean Monitoring response passes the real instances_left.py reader.
        ok = subprocess.run([BASH, "-c", block], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
        assert ok.returncode == 0, (idx, ok.stderr)
        # Lingering earlier revision fails the real instances_left.py reader.
        bad = subprocess.run(  # noqa: S603
            [BASH, "-c", block], cwd=work, env={**env, "STUB_OLD_REV": "1"},
            capture_output=True, text=True, check=False,
        )
        assert bad.returncode == 1, (idx, bad.returncode, bad.stderr)


def test_actual_log_query_blocks_filters_bounds_limits_and_sampling(tmp_path: Path) -> None:
    """Executing every Cloud Logging bash block against a stub gcloud verifies
    the real filter strings, interval bounds, wait past E + 10m, paired limits,
    and immunity to infra/logging_sampling.tf exclusions."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    blocks = _bash_blocks(section)
    log_blocks = [b for b in blocks if "gcloud logging read" in b]
    assert len(log_blocks) == 5

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_log = tmp_path / "gcloud_calls.jsonl"
    (bin_dir / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['CALLS_LOG'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(args) + '\\n')\n"
        "if args[:3] == ['compute', 'instances', 'list']:\n"
        "    print('10.0.0.1\\ttr-fastpath-1')\n"
        "    sys.exit(0)\n"
        "mode = os.environ.get('STUB_MODE', 'normal')\n"
        "lim = next(int(a.split('=', 1)[1]) for a in args if a.startswith('--limit='))\n"
        "flt = args[2]\n"
        "if mode == 'truncate':\n"
        "    for i in range(lim):\n"
        "        print(f'line-{i}')\n"
        "elif mode == 'diff_hit' and 'settle_differs' in flt:\n"
        "    print('tr-fastpath-1\\t2000-01-02T12:00:00Z\\tfastpath.settle_differs authorization_id=gwa-1')\n"
        "elif 'settle_differs' in flt and 'metric=edge_settles' not in flt:\n"
        "    pass\n"
        "elif 'http_load_balancer' in flt:\n"
        "    print('10.0.0.1\\t2000-01-02T12:00:00Z')\n"
        "else:\n"
        "    print('tr-fastpath-1\\t2000-01-02T12:00:00Z\\tmatched')\n",
        encoding="utf-8",
    )
    (bin_dir / "gcloud").chmod(0o755)

    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CALLS_LOG": str(calls_log),
        "POLL_START": "2000-01-02T10:00:00Z",
        "DEPLOYED": "2000-01-02T10:00:00Z",
        "NEW_US_CENTRAL1_REVISION": "trusted-router-00099-xyz",
        "S": "2000-01-02T10:02:00Z",
        "E": "2000-01-02T16:02:00Z",
    }

    extracted_filters: list[str] = []
    for idx, block in enumerate(log_blocks):
        work = tmp_path / f"run-{idx}"
        work.mkdir()
        calls_log.write_text("", encoding="utf-8")
        res = subprocess.run([BASH, "-c", block], cwd=work, env=base_env, capture_output=True, text=True, check=False)  # noqa: S603
        assert res.returncode == 0, (idx, res.stderr)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line]
        for argv in calls:
            if argv[:2] == ["logging", "read"]:
                extracted_filters.append(argv[2])

        # Every block must fail when its read hits --limit (truncated export).
        trunc_res = subprocess.run(  # noqa: S603
            [BASH, "-c", block], cwd=work, env={**base_env, "STUB_MODE": "truncate"},
            capture_output=True, text=True, check=False,
        )
        assert trunc_res.returncode != 0, f"block {idx} accepted a truncated export"

    # Check future E fails the E + 10m wait guard in both differs and settles export blocks.
    future_env = {**base_env, "S": "2099-01-02T10:02:00Z", "E": "2099-01-02T16:02:00Z"}
    diff_block = next(b for b in log_blocks if "edge_settle_differs.log" in b)
    export_block = next(b for b in log_blocks if "settles.log" in b)
    for b in (diff_block, export_block):
        assert subprocess.run([BASH, "-c", b], cwd=tmp_path, env=future_env, capture_output=True, check=False).returncode != 0  # noqa: S603

    # A single settle_differs hit must fail the differs block.
    assert subprocess.run(  # noqa: S603
        [BASH, "-c", diff_block], cwd=tmp_path, env={**base_env, "STUB_MODE": "diff_hit"},
        capture_output=True, check=False,
    ).returncode != 0

    # Unset required operator variables must fail immediately.
    for var in ("POLL_START", "DEPLOYED", "NEW_US_CENTRAL1_REVISION", "S", "E"):
        stripped = {k: v for k, v in base_env.items() if k != var}
        matching_blocks = [b for b in log_blocks if f': "${{{var}:?' in b]
        assert matching_blocks, var
        for b in matching_blocks:
            assert subprocess.run([BASH, "-c", b], cwd=tmp_path, env=stripped, capture_output=True, check=False).returncode != 0  # noqa: S603

    # Evaluate EVERY actual extracted Cloud Logging filter against real-shaped
    # entries and against every Cloud Logging exclusion in infra/logging_sampling.tf.
    assert len(extracted_filters) == 7, extracted_filters

    def with_ts(entry: dict[str, object], ts: str) -> dict[str, object]:
        return {**entry, "timestamp": ts}

    policy_poll_filter = next(f for f in extracted_filters if "fastpath edge snapshot:" in f)
    pub_filter = next(f for f in extracted_filters if "edge policy published:" in f)
    inst_filter = next(f for f in extracted_filters if "fastpath edge policy:" in f and "snapshot" not in f)
    minute_filter = next(f for f in extracted_filters if "fastpath edge settles: arrived=" in f)
    diff_filter = next(f for f in extracted_filters if "fastpath.settle_differs " in f and "metric=edge_settles" not in f)
    settles_filter = next(f for f in extracted_filters if "metric=edge_settles" in f)
    lb_filter = next(f for f in extracted_filters if "http_load_balancer" in f)

    policy_entry = with_ts(
        journal("2000/01/02 10:05:00 fastpath edge policy: poll status=200 outcome=installed sha256=abc issued_at=1"),
        "2000-01-02T10:05:00Z",
    )
    snap_entry = with_ts(
        journal("2000/01/02 10:05:00 fastpath edge snapshot: poll status=200 outcome=installed sha256=abc"),
        "2000-01-02T10:05:00Z",
    )
    pub_entry = with_ts(
        {
            **run_line("INFO trusted_router.services.edge_policy_publisher edge policy published: sha256=abc size=900 issued_at=1"),
            "resource": {
                "type": "cloud_run_revision",
                "labels": {
                    "service_name": "trusted-router",
                    "location": "us-central1",
                    "revision_name": "trusted-router-00099-xyz",
                },
            },
        },
        "2000-01-02T10:00:30Z",
    )
    minute_entry = with_ts(
        journal('2000/01/02 10:03:00 fastpath edge settles: arrived=10 answered=8 wires={"async_v1":10}'),
        "2000-01-02T10:03:00Z",
    )
    diff_entry = with_ts(
        journal("fastpath.settle_differs authorization_id=gwa-1 what=answer python=200 members=-", severity="ERROR"),
        "2000-01-02T16:05:00Z",
    )
    totals_entry = with_ts(
        journal('fastpath edge settles total: metric=edge_settles process=abcd last=0 at_ms=1 totals={} held_back={}'),
        "2000-01-02T16:05:00Z",
    )
    lb_entry = with_ts(
        {
            **lb(503, "0.200s", "response_sent_by_backend"),
            "httpRequest": {
                "status": 503,
                "latency": "0.200s",
                "requestUrl": "https://control.example/internal/gateway/settle",
                "serverIp": "10.0.0.1",
            },
        },
        "2000-01-02T12:00:00Z",
    )

    assert matches(policy_poll_filter, policy_entry) and matches(policy_poll_filter, snap_entry)
    assert not matches(policy_poll_filter, with_ts(journal("fastpath edge policy: poll", unit="other.service"), "2000-01-02T10:05:00Z"))
    assert matches(pub_filter, pub_entry)
    assert not matches(pub_filter, {**pub_entry, "resource": {"type": "cloud_run_revision", "labels": {"service_name": "trusted-router", "location": "us-central1", "revision_name": "other-rev"}}})
    assert matches(inst_filter, policy_entry)
    assert matches(minute_filter, minute_entry)
    assert not matches(minute_filter, with_ts(minute_entry, "2000-01-02T10:01:00Z"))
    assert matches(diff_filter, diff_entry)
    assert not matches(diff_filter, with_ts(journal("fastpath.settle_differs authorization_id=gwa-1", unit="other.service", severity="ERROR"), "2000-01-02T16:05:00Z"))
    assert not matches(diff_filter, with_ts(journal("fastpath.settle_differs authorization_id=gwa-1", severity="INFO"), "2000-01-02T16:05:00Z"))
    assert not matches(diff_filter, with_ts(diff_entry, "2000-01-02T16:12:00Z"))
    assert matches(settles_filter, totals_entry) and matches(settles_filter, diff_entry)
    assert not matches(settles_filter, with_ts(totals_entry, "2000-01-02T09:50:00Z"))
    assert matches(lb_filter, lb_entry)
    assert not matches(lb_filter, with_ts(lb_entry, "2000-01-02T16:02:00Z"))

    for entry in (policy_entry, snap_entry, pub_entry, minute_entry, diff_entry, totals_entry):
        for exclusion in EXCLUSIONS:
            assert not matches_either_way(_filter(exclusion), entry), (exclusion, entry)


def test_per_node_ten_minute_coverage_block_catches_unsampled_gaps(tmp_path: Path) -> None:
    """The per-node continuous ten-minute coverage check passes when every
    serving node reports every ten minutes and fails on a twenty-minute gap
    even when served.txt has no sampled request during that gap."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    cov_block = next(b for b in _bash_blocks(section) if "continuous 10m coverage ok" in b)

    s_iso = "2026-12-24T10:00:00Z"
    e_iso = "2026-12-24T11:00:00Z"
    start_ms = comparison_day.boundary_milliseconds(s_iso)

    def tot_line(node: str, proc: str, offset_min: int, last: int = 0) -> str:
        at_ms = start_ms + offset_min * 60_000
        ts = comparison_day._iso_ms(at_ms)
        return f"{node} {ts} fastpath edge settles total: metric=edge_settles process={proc} last={last} at_ms={at_ms} totals={{}} held_back={{}}\n"

    work = tmp_path / "cov"
    work.mkdir()
    (work / "scripts").symlink_to(ROOT / "scripts")
    (work / "edge_settle_nodes.txt").write_text("10.0.0.1\ttr-fastpath-1\n10.0.0.2\ttr-fastpath-2\n", encoding="utf-8")

    # Clean: both nodes report every 5 minutes across [S - 5m, E + 5m].
    clean_lines = []
    for m in range(-5, 66, 5):
        clean_lines.append(tot_line("tr-fastpath-1", "aaaa", m))
        clean_lines.append(tot_line("tr-fastpath-2", "bbbb", m))
    (work / "settles.log").write_text("".join(clean_lines), encoding="utf-8")

    env = {**os.environ, "S": s_iso, "E": e_iso}
    res = subprocess.run([BASH, "-c", cov_block], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res.returncode == 0, res.stderr

    # Node 2 exits cleanly at +10m and restarts at +30m (20-minute gap).
    gapped = [tot_line("tr-fastpath-1", "aaaa", m) for m in range(-5, 66, 5)]
    gapped += [tot_line("tr-fastpath-2", "bbbb", m, last=(1 if m == 10 else 0)) for m in (-5, 0, 5, 10)]
    gapped += [tot_line("tr-fastpath-2", "cccc", m) for m in range(30, 66, 5)]
    (work / "settles.log").write_text("".join(gapped), encoding="utf-8")
    res_gap = subprocess.run([BASH, "-c", cov_block], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_gap.returncode != 0 and "tr-fastpath-2" in res_gap.stderr

    # Node 2 writes no totals lines at all (writer never started).
    missing_node = [tot_line("tr-fastpath-1", "aaaa", m) for m in range(-5, 66, 5)]
    (work / "settles.log").write_text("".join(missing_node), encoding="utf-8")
    res_missing = subprocess.run([BASH, "-c", cov_block], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_missing.returncode != 0 and "tr-fastpath-2" in res_missing.stderr


def test_transition_block_allows_clean_low_traffic_and_fails_errors(tmp_path: Path) -> None:
    """A clean twenty-minute transition with thirty answers passes the
    transition check without inheriting size traffic minimums, while any
    difference, failure, or bad served input fails it."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    trans_block = next(b for b in _bash_blocks(section) if "settle-transition.json" in b)

    s_iso = "2026-12-24T16:00:00Z"
    e_iso = "2026-12-24T16:20:00Z"
    start_ms = comparison_day.boundary_milliseconds(s_iso)

    def make_line(offset_min: int, arrived: int, answered: int, differs: int = 0) -> str:
        at_ms = start_ms + offset_min * 60_000
        ts = comparison_day._iso_ms(at_ms)
        totals = {"arrived": arrived, "answered": answered}
        if differs:
            totals["differs"] = differs
        return (
            f"tr-fastpath-1 {ts} fastpath edge settles total: metric=edge_settles "
            f"process=abcd last=0 at_ms={at_ms} totals={json.dumps(totals, separators=(',', ':'))} held_back={{}}\n"
        )

    work = tmp_path / "trans"
    work.mkdir()
    (work / "edge_settle_served.txt").write_text("tr-fastpath-1 2026-12-24T16:05:00Z\ntr-fastpath-1 2026-12-24T16:15:00Z\n", encoding="utf-8")
    clean_log = (
        make_line(-2, 100, 100)
        + make_line(2, 110, 110)
        + make_line(10, 120, 120)
        + make_line(18, 130, 130)
        + make_line(22, 130, 130)
    )
    (work / "settles.log").write_text(clean_log, encoding="utf-8")

    # Symlink scripts so the runbook command runs unmodified from work.
    (work / "scripts").symlink_to(ROOT / "scripts")
    env = {**os.environ, "TRANS_START": s_iso, "TRANS_END": e_iso}

    res = subprocess.run([BASH, "-c", trans_block], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res.returncode == 0, res.stderr
    report = json.loads((work / "settle-transition.json").read_text(encoding="utf-8"))
    assert report["whole"] is True and report["wrong"] == {} and report["served"] == 20 and report["counts"] is False

    # A difference during the transition must fail.
    bad_log = (
        make_line(-2, 100, 100)
        + make_line(2, 110, 110)
        + "tr-fastpath-1 2026-12-24T16:08:00Z fastpath.settle_differs authorization_id=gwa-1\n"
        + make_line(10, 121, 120, differs=1)
        + make_line(18, 131, 130, differs=1)
        + make_line(22, 131, 130, differs=1)
    )
    (work / "settles.log").write_text(bad_log, encoding="utf-8")
    assert subprocess.run([BASH, "-c", trans_block], cwd=work, env=env, capture_output=True, check=False).returncode != 0  # noqa: S603

    # A broken served file (exit 2 from comparison_day.py) must fail.
    (work / "settles.log").write_text(clean_log, encoding="utf-8")
    (work / "edge_settle_served.txt").write_text("not-a-valid-line\n", encoding="utf-8")
    assert subprocess.run([BASH, "-c", trans_block], cwd=work, env=env, capture_output=True, check=False).returncode != 0  # noqa: S603


def test_step_11_origin_reconciliation_counts_edge_and_keeps_all_other_rules(tmp_path: Path) -> None:
    """Step 11's marked-winner origin reconciliation binds S, E, and T, counts
    winning origin edge as the edge's across sub-day sizes and 24-hour days,
    and keeps every other integrity rule from step 10."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")
    gate = _subsection(section, "Closing off an answering size, or a day")
    reconcile_block = next(b for b in _bash_blocks(gate) if "marked_winners_by_origin" in b)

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
        "S": "2026-12-24T10:00:00Z",
        "E": "2026-12-24T16:00:00Z",
        "T": "2026-12-24T16:15:00Z",
    }

    def run_reconcile(data: dict[str, Any], extra_env: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        rec_data.write_text(json.dumps(data), encoding="utf-8")
        rec_sql_log.write_text("", encoding="utf-8")
        res = subprocess.run(  # noqa: S603
            [BASH, "-c", reconcile_block],
            cwd=rec_dir,
            env={**rec_env, **(extra_env or {})},
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode, json.loads(res.stdout)

    # Missing S, E, or T fails immediately without executing SQL.
    for missing in ("S", "E", "T"):
        stripped = {k: v for k, v in rec_env.items() if k != missing}
        assert subprocess.run([BASH, "-c", reconcile_block], cwd=rec_dir, env=stripped, capture_output=True, check=False).returncode != 0  # noqa: S603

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
    day_code, day_out = run_reconcile(
        clean_data,
        {"E": "2026-12-25T10:00:00Z", "T": "2026-12-25T10:15:00Z"},
    )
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

    # Origin mismatch between pack and authorization row fails.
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
    bad_rows["auths"]["rows"][5][4] = ["async_v1"]
    bad_rows["auths"]["rows"][1][2] = False
    bad_rows["auths"]["rows"][4][1] = "hb"
    bad_rows["auths"]["rows"].pop(6)
    code, out = run_reconcile(bad_rows)
    assert code == 1 and out["problem_count"] == 4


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
        "TR_FASTPATH_MARKED_HEARTBEATS",
        "TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES",
        "TR_READ_ONLY",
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
        "fastpath/internal/edge/poll.go",
        "fastpath/internal/edge/policy.go",
        "fastpath/internal/routingsnapshot/edgepolicy.go",
        "src/trusted_router/config.py",
        "src/trusted_router/middleware.py",
        "src/trusted_router/services/edge_policy_publisher.py",
        "scripts/deploy/gateway-alerts/billing-settle-unavailable.yaml",
        "scripts/ci/commit_scope.py",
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


def test_every_named_flag_subcommand_and_reader_invocation_matches_repo() -> None:
    """Every script flag, Go binary flag or subcommand, infra literal, and
    reader invocation in Answering settles matches the real repository code."""
    section = _section(DEPLOY_RUNBOOK.read_text(encoding="utf-8"), "Answering settles")

    inst_flags, _ = _python_cli_flags_and_subcommands(ROOT / "scripts" / "fastpath" / "instances_left.py")
    for flag in ("--serving", "--expect", "--after", "--start", "--end"):
        assert flag in section and flag in inst_flags, flag

    inst_blocks = [b for b in _bash_blocks(section) if "scripts/fastpath/instances_left.py" in b]
    assert len(inst_blocks) == 2
    for block in inst_blocks:
        assert "| python3 scripts/fastpath/instances_left.py" in block
        tokens = shlex.split(block.replace("\\\n", " "))
        idx = tokens.index("scripts/fastpath/instances_left.py")
        cli_flags = [tok for tok in tokens[idx + 1 :] if tok.startswith("--")]
        assert cli_flags and set(cli_flags) <= inst_flags, cli_flags

    comp_flags, _ = _python_cli_flags_and_subcommands(ROOT / "scripts" / "fastpath" / "comparison_day.py")
    for flag in ("--of", "--start", "--end", "--size", "--served", "--apart", "--explained"):
        assert flag in section and flag in comp_flags, flag
    for block in _bash_blocks(section):
        if "scripts/fastpath/comparison_day.py" not in block:
            continue
        tokens = shlex.split(block.replace("\\\n", " "))
        idx = tokens.index("scripts/fastpath/comparison_day.py")
        cli_flags = []
        for tok in tokens[idx + 1 :]:
            if tok in ("||", ">") or tok.startswith("rc="):
                break
            if tok.startswith("--"):
                cli_flags.append(tok)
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

    external_flags = {
        "--data-urlencode",
        "--filter",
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
