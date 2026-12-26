"""Step 14's section of docs/runbooks/fastpath-deploy.md, "Answering heartbeats":
its commands are run here as they are written, over lines of the shapes that
the nodes and the routers have."""

from __future__ import annotations

import inspect
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.test_fastpath_answering_settles_runbook import (
    MINUTE,
    NODES,
    READER,
    ROOT,
    RUNBOOK,
    _env_of,
    _iso,
    _look_at_the_routers,
    comparison_day,
)
from trusted_router.services import edge_policy_publisher

SECTION = RUNBOOK.split("\n## Answering heartbeats\n", 1)[1].split("\n## ", 1)[0]
SETTLES = RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0]
TEXT = " ".join(SECTION.split())


def _block(starts: str) -> str:
    [found] = [b for b in re.findall(r"^ *```bash\n(.*?)^ *```$", SECTION, flags=re.M | re.S) if starts in b]
    return str(found)


@pytest.mark.parametrize(("env", "shown"), [
    ({}, "[[], [], [], ['true'], [], []]"),
    ({"TR_READ_ONLY": "on", "tr_max_request_body_bytes": "1", "TR_REQUEST_BODY_READ_TIMEOUT_SECONDS": "2",
      "TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES": "one", "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT": "10"},
     "[['on'], ['1'], ['2'], ['true'], ['one'], ['10']]"),
])
def test_the_look_at_the_routers_shows_what_each_publishes(tmp_path: Path, env: dict[str, str], shown: str) -> None:
    done = _look_at_the_routers(tmp_path, _env_of(TR_FASTPATH_EDGE_HEARTBEATS="true", **env), block=_block("TR_READ_ONLY"))
    assert done.returncode == 0, done
    assert done.stdout.splitlines() == [
        f"{region} trusted-router-00001 {shown}"
        for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1")
    ]
    if not env:
        assert f"each of the four regions prints `{shown}`" in TEXT


def test_the_look_has_each_setting_that_withholds_the_answers() -> None:
    """A router with one of them answers nobody, and only this look tells of it."""
    withholds = {f"TR_{name.removesuffix('_workspace_ids').upper()}" for name in re.findall(
        r"settings\.(\w+)", inspect.getsource(edge_policy_publisher.edge_heartbeats))}
    assert "TR_FASTPATH_EDGE_HEARTBEAT" in withholds
    withholds = withholds - {"TR_FASTPATH_EDGE_HEARTBEAT"} | {"TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES"}
    assert withholds == set(re.findall(r'"(TR_\w+)"', _block("TR_READ_ONLY")))


def test_a_stop_is_seen_by_the_same_look(tmp_path: Path) -> None:
    done = _look_at_the_routers(
        tmp_path, _env_of(TR_FASTPATH_EDGE_HEARTBEATS="true", TR_FASTPATH_EDGE_HEARTBEAT_PERCENT="0"),
        block=_block("TR_READ_ONLY"))
    [shown] = {line.split(" ", 2)[2] for line in done.stdout.splitlines()}
    assert f"prints `{shown}` of each" in TEXT.split("**To stop**", 1)[1]


@pytest.mark.parametrize("fails", ["run services describe", "run revisions describe", "--region=southamerica-east1"])
def test_the_look_at_the_routers_fails_when_a_read_does(tmp_path: Path, fails: str) -> None:
    env = _env_of(TR_FASTPATH_EDGE_HEARTBEATS="true")
    assert _look_at_the_routers(tmp_path, env, fails=fails, block=_block("TR_READ_ONLY")).returncode != 0


def _words() -> list[str]:
    return shlex.split(_block("--of edge_heartbeat --size").replace("\\\n", " "))


def _written_window() -> tuple[int, int]:
    words = _words()
    start, end = (comparison_day.milliseconds(words[words.index(name) + 1]) for name in ("--start", "--end"))
    return start, end


def _a_window(tmp_path: Path, start: int, end: int, *, answered: int, held: int, more: dict[str, int]) -> None:
    """What the exports have of a window in which each of two nodes answered `answered` heartbeats by their
    owner's accept, and compared `held` of the hundredth and 200 of workspaces that it does not answer yet."""
    lines, served, passes = [], [], []

    def line(at: int, process: str, node: str, held_back: dict[str, int], **ends: int) -> str:
        said, held_said = (json.dumps(one, separators=(",", ":")) for one in ({"arrived": sum(ends.values()), **ends}, held_back))
        return (f"{node}\t{_iso(at)}\t2026/12/30 14:00:00 fastpath edge heartbeats total: metric=edge_heartbeats "
                f"process={process} last=0 at_ms={at} totals={said} held_back={held_said}\n")

    for node, process in zip(NODES, ("aa11", "bb22"), strict=True):
        lines += [line(start + at * MINUTE, process, node, {}) for at in (-11, -1, 1)]
        for at in range(start + 5 * MINUTE, end + 11 * MINUTE, 5 * MINUTE):
            lines.append(line(at, process, node, {"same": held}, **{"answered.accepted": answered, "same": held + 200, **more}))
            served += [f"{node} {_iso(at)}\n"] * (at < end)
        passes += [
            f"2026/12/30 14:00:00 fastpath edge heartbeat pass total: process={process} started_ms={start - 60 * MINUTE} "
            f'last=0 at_ms={at} totals={{"passes":0}}\n' for at in range(start - 10 * MINUTE, end + 10 * MINUTE, 5 * MINUTE)]
    for name, text in (("heartbeats.log", lines), ("heartbeat_served.txt", served), ("heartbeat_passes.log", passes)):
        (tmp_path / name).write_text("".join(text), encoding="utf-8")


@pytest.mark.parametrize(("answered", "held", "more", "code"), [
    (1000, 10, {}, 0),
    (500, 5, {"asked.retry": 1, "unwritten": 1}, 0),
    (499, 10, {}, 1),
    # What it refused by itself is no verdict of an owner's.
    (499, 10, {"answered.usage_exceeds_cap": 1000}, 1),
    # Eight compared of the hundredth, and four hundred that are none of it.
    (1000, 4, {}, 1),
    (1000, 10, {"passed.no_rules": 1}, 1),
    *((1000, 10, {f"asked.{one}": 1}, 1) for one in ("accepted", "stale", "rejected", "invalid")),
])
def test_a_size_is_read_by_the_command_as_it_is_written(
    tmp_path: Path, answered: int, held: int, more: dict[str, int], code: int
) -> None:
    start, end = _written_window()
    assert end - start == comparison_day.WINDOW_MS
    _a_window(tmp_path, start, end, answered=answered, held=held, more=more)
    words = _words()
    assert words[:2] == ["python3", "scripts/fastpath/comparison_day.py"]
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(READER), *words[2:]], cwd=tmp_path, capture_output=True, text=True, check=False)
    found: dict[str, Any] = json.loads(done.stdout)
    assert done.returncode == code, found
    for name in ("served", "held_back_compared"):
        assert f"(`{name}`)" in SECTION and name in found
    assert (found["served"], found["held_back_compared"]) == (2 * answered, 2 * held)
    for word in more:
        if word.startswith("asked.") and code:
            assert f"`{word}`" in SECTION


def test_a_sizes_reads_are_those_of_the_routes_own_steps(tmp_path: Path) -> None:
    """The file that they are in is made by the route's section, from the settle route's page."""
    [make] = [b for b in re.findall(r"^```bash\n(.*?)^```$", RUNBOOK, flags=re.M | re.S) if "steps.md.tmp" in b]
    done = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", make], cwd=ROOT, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, check=False)
    assert done.returncode == 0, done
    steps = (tmp_path / ".tr-heartbeat-weight" / "steps.md").read_text(encoding="utf-8")
    [said] = [part for part in re.split(r"\n(?=\d\. )", SECTION) if part.startswith("1. Take ")]
    names = re.findall(r"`(\w+\.\w+)`", said.split(" by the reads of ")[0])
    assert names == ["heartbeats.log", "heartbeat_passes.log", "heartbeat_nodes.txt", "heartbeat_served.txt"]
    for name in names:
        assert re.search(rf" > {re.escape(name)}\b", steps), name
    assert set(names) - {"heartbeat_nodes.txt"} == {word for word in _words() if word.endswith((".log", ".txt"))}
    assert "logging read" not in SECTION
    # Its way back, whose second step is the route's.
    back = steps.split("### 6. The way back", 1)[1]
    assert re.search(r"^2\. Set `fastpath_edge_heartbeat_weight = 0` ", back, re.M)
    # What it says is answered then is this step, by its name.
    assert "step 14 has already enabled Go heartbeat answers" in back


def test_the_sizes_are_as_the_design_and_the_settles_section_have_them() -> None:
    assert "**Then the sizes**: a tenth (`10`), and then all (`100`), with a half (`50`) between them when" in TEXT
    assert "no size begins before the window of the one before it is closed off" in TEXT
    assert 'S and E, and what a tenth with too few is, are as "Answering settles" has them' in TEXT
    for bold in ("**A size starts at S.**", "**A tenth with too few.**", "**A deploy that ended on the way**"):
        assert bold in SETTLES
    design = " ".join((ROOT / "docs" / "design" / "fast-admission-terminals.md").read_text(encoding="utf-8").split())
    assert "Steps 8, 11, 12, 14 and 17 each have two sizes, a tenth and then all, with a half between them when" in design
    assert "reads a gate, and a size of step 11, 12, 14 or 17, over four hours or more" in design
    assert '"Marking heartbeats" and "Answering heartbeats").' in design


def test_the_stop_names_both_files_that_have_the_size() -> None:
    said = TEXT.split("**To stop**", 1)[1]
    assert "`scripts/deploy/rollout.sh`" in said and "`tests/test_fastpath_lists.py`" in said
    for name in ("scripts/deploy/rollout.sh", "tests/test_fastpath_lists.py"):
        assert "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT" in (ROOT / name).read_text(encoding="utf-8")


def test_what_the_section_points_to_is_there() -> None:
    """The policies page, the list and the steps have the names that it gives them."""
    alerts = (ROOT / "infra" / "fastpath_alerts.tf").read_text(encoding="utf-8")
    assert "heartbeat_differs" in alerts and 'display_name = "TR Fast path: ' in alerts
    billing = (ROOT / "scripts" / "deploy" / "gateway-alerts" / "billing-5xx.yaml").read_text(encoding="utf-8")
    assert "TR Gateway: billing path 5xx" in billing and "`TR Gateway: billing path 5xx`" in TEXT
    marking = RUNBOOK.split("\n## Marking heartbeats\n", 1)[1].split("\n## ", 1)[0]
    assert "\n**While any stream is second-marked**" in marking and '"While any stream is second-marked"' in TEXT
    closing = marking.split("\n### Closing off a heartbeat gate day, or a size\n", 1)[1]
    assert re.search(r"^4\. \*\*Check section 4\.6 latency bounds", closing, re.M)
    assert 'by step 4 of "Closing off a heartbeat gate day, or a size"' in TEXT
    route = " ".join(RUNBOOK.split("\n## Raising the heartbeat route weight\n", 1)[1].split("\n## ", 1)[0].split())
    asked = route[route.index("The comparison's window for step 14 is one at weight `100`") :]
    assert asked.endswith('("Answering heartbeats").') and "Go on to step 14 " in asked


def test_no_workspace_is_named_in_the_section() -> None:
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", SECTION)
