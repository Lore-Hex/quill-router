"""Step 14's section of docs/runbooks/fastpath-deploy.md, "Answering heartbeats":
its commands are run here as they are written, over lines of the shapes that
the nodes and the routers have."""

from __future__ import annotations

import inspect
import json
import os
import re
import shutil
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
    ROUTERS,
    RUNBOOK,
    _env_of,
    _iso,
    _look_at_the_routers,
    comparison_day,
)
from trusted_router.config import Settings
from trusted_router.services import edge_policy_publisher

BASH = shutil.which("bash") or "/bin/bash"
SECTION = RUNBOOK.split("\n## Answering heartbeats\n", 1)[1].split("\n## ", 1)[0]
SETTLES = RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0]
TEXT = " ".join(SECTION.split())


def _block(starts: str) -> str:
    [found] = [b for b in re.findall(r"^ *```bash\n(.*?)^ *```$", SECTION, flags=re.M | re.S) if starts in b]
    return str(found)


def _apart(words: list[str]) -> list[str]:
    """A command's words, a flag's value by itself: `--of=x` is `--of x`."""
    return [part for word in words for part in (word.split("=", 1) if word.startswith("--") else [word])]


def _value(words: list[str], flag: str) -> str:
    apart = _apart(words)
    assert apart.count(flag) == 1, words
    return apart[apart.index(flag) + 1]


def _reads_of(*names: str) -> list[list[str]]:
    """The section's python3 commands that have these words. A shell runs
    each of its blocks as an operator's does, under no option that the block does
    not set, with stand-ins that tell what they were given, and has no other
    program: a line that lost its end is an error there. A block in which any one
    of its commands fails, fails."""
    commands = []
    for block in re.findall(r"^ *```bash\n(.*?)^ *```$", SECTION, flags=re.M | re.S):
        def run(fails: str, block: str = block) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
            stand_ins = """exec 3>&1 >/dev/null
                python3() { printf '%s\\0' "$#" "$@" >&3; [[ "$*" != "$FAILS" ]] || return 3; }
                gcloud() { :; }
                """
            done = subprocess.run(  # noqa: S603
                [BASH, "-c", stand_ins + block], capture_output=True, text=True, check=False,
                env={"PATH": "/nonexistent", "FAILS": fails})
            said, given = done.stdout.split("\0")[:-1], []
            while said:
                count = int(said.pop(0))
                given.append(said[:count])
                del said[:count]
            return done, given

        done, given = run("none of them")
        assert done.returncode == 0 and not done.stderr, (block, done.stderr)
        for words in given:
            assert run(" ".join(words))[0].returncode != 0, (block, words)
        commands += [["python3", *words] for words in given]
    return [words for words in commands if set(names) <= set(_apart(words))]


def _read_of(*names: str) -> list[str]:
    [found] = _reads_of(*names)
    return found


@pytest.mark.parametrize(("env", "shown"), [
    ({}, "[[], [], [], ['true'], [], []]"),
    ({"TR_READ_ONLY": "on", "tr_max_request_body_bytes": "1", "TR_REQUEST_BODY_READ_TIMEOUT_SECONDS": "2",
      "TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES": "one", "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT": "10"},
     "[['on'], ['1'], ['2'], ['true'], ['one'], ['10']]"),
    # A router reads a name in any case, and takes one of the two.
    *(({name: "0", name.lower(): "100"}, f"[{', '.join(shown)}]") for name, shown in (
        ("TR_READ_ONLY", ("['0', '100']", "[]", "[]", "['true']", "[]", "[]")),
        ("TR_MAX_REQUEST_BODY_BYTES", ("[]", "['0', '100']", "[]", "['true']", "[]", "[]")),
        ("TR_REQUEST_BODY_READ_TIMEOUT_SECONDS", ("[]", "[]", "['0', '100']", "['true']", "[]", "[]")),
        ("TR_FASTPATH_EDGE_HEARTBEATS", ("[]", "[]", "[]", "['0', '100']", "[]", "[]")),
        ("TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES", ("[]", "[]", "[]", "['true']", "['0', '100']", "[]")),
        ("TR_FASTPATH_EDGE_HEARTBEAT_PERCENT", ("[]", "[]", "[]", "['true']", "[]", "['0', '100']")),
    )),
])
def test_the_look_at_the_routers_shows_what_each_publishes(tmp_path: Path, env: dict[str, str], shown: str) -> None:
    done = _look_at_the_routers(
        tmp_path, _env_of(**{"TR_FASTPATH_EDGE_HEARTBEATS": "true", **env}), block=_block("TR_READ_ONLY"))
    assert done.returncode == 0 and not done.stderr, done
    assert done.stdout.splitlines() == [f"{region} {revision} {shown}" for region, revision in ROUTERS.items()]
    if not env:
        assert f"each of the four regions prints `{shown}`" in TEXT


@pytest.mark.parametrize("name", [
    "TR_READ_ONLY", "TR_MAX_REQUEST_BODY_BYTES", "TR_REQUEST_BODY_READ_TIMEOUT_SECONDS", "TR_FASTPATH_EDGE_HEARTBEATS",
    "TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES", "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT",
])
@pytest.mark.parametrize("literal", [False, True])
def test_the_look_at_the_routers_shows_a_setting_that_is_read_from_a_secret(
    tmp_path: Path, name: str, literal: bool,
) -> None:
    """Its value stands elsewhere. Shown as none, or as a literal alone that is
    there too, the edge would answer unseen, or withhold its answers."""
    done = _look_at_the_routers(
        tmp_path, _env_of(name.lower(), **({name: "0"} if literal else {})), block=_block("TR_READ_ONLY"))
    lines = done.stdout.splitlines()
    assert done.returncode == 0 and len(lines) == len(ROUTERS), done
    shown = f"[{'0'!r}, " if literal else "["
    assert all(shown + "{'secretKeyRef': {'name': 'one', 'key': 'latest'}}]" in line for line in lines), done


@pytest.mark.parametrize("region", ROUTERS)
def test_the_look_shows_the_one_region_that_is_not_as_the_others(tmp_path: Path, region: str) -> None:
    """One that still answers while the others have stopped is no stop."""
    done = _look_at_the_routers(
        tmp_path, _env_of(TR_FASTPATH_EDGE_HEARTBEATS="true", TR_FASTPATH_EDGE_HEARTBEAT_PERCENT="0"),
        elsewhere={f"trusted-router/{region}": _env_of(
            TR_FASTPATH_EDGE_HEARTBEATS="true", TR_FASTPATH_EDGE_HEARTBEAT_PERCENT="100")},
        block=_block("TR_READ_ONLY"))
    assert done.stdout.splitlines() == [
        f"{at} {revision} [[], [], [], ['true'], [], ['{'100' if at == region else '0'}']]" for at, revision in ROUTERS.items()]


def test_the_look_has_each_setting_that_withholds_the_answers() -> None:
    """A router with one of them answers nobody, and only this look tells of it."""
    withholds = {f"TR_{name.removesuffix('_workspace_ids').upper()}" for name in re.findall(
        r"settings\.(\w+)", inspect.getsource(edge_policy_publisher.edge_heartbeats))}
    assert "TR_FASTPATH_EDGE_HEARTBEAT" in withholds
    withholds = withholds - {"TR_FASTPATH_EDGE_HEARTBEAT"} | {"TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES"}
    assert withholds == set(re.findall(r'"(TR_\w+)"', _block("TR_READ_ONLY")))


def _stop_assignment() -> tuple[str, str]:
    """The exact setting and value that the section's To stop paragraph tells
    an operator to set."""
    stop = TEXT.split("**To stop**", 1)[1]
    [(name, value)] = re.findall(r"^,\s*set `([A-Z0-9_]+)` to `([^`]+)`", stop)
    return str(name), str(value)


def test_a_stop_is_seen_by_the_same_look(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply the exact assignment written in To stop: the router look prints
    what To stop says, and the real Settings loader stops publishing edge
    heartbeat answers."""
    name, value = _stop_assignment()
    done = _look_at_the_routers(
        tmp_path, _env_of(TR_FASTPATH_EDGE_HEARTBEATS="true", **{name: value}),
        block=_block("TR_READ_ONLY"))
    [shown] = {line.split(" ", 2)[2] for line in done.stdout.splitlines()}
    assert f"prints `{shown}` of each" in TEXT.split("**To stop**", 1)[1]

    for key in list(os.environ):
        if key.upper().startswith("TR_"):
            monkeypatch.delenv(key)
    live = {
        "TR_FASTPATH_PILOT_ALL": "true",
        "TR_FASTPATH_FULL_RECORD": "true",
        "TR_FASTPATH_HEARTBEAT_FIELDS": "true",
        "TR_FASTPATH_HEARTBEAT_RULES": "true",
        "TR_FASTPATH_MARKED_SETTLES": "true",
        "TR_FASTPATH_SETTLE_FOLLOWUPS": "true",
        "TR_FASTPATH_MARKED_HEARTBEATS": "true",
        "TR_FASTPATH_SETTLE_MARK_PERCENT": "100",
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "100",
        "TR_FASTPATH_EDGE_SETTLES": "true",
        "TR_FASTPATH_EDGE_SETTLE_PERCENT": "100",
        "TR_ASYNC_SETTLE_ENABLED": "true",
        "TR_ASYNC_SETTLE_PROTECTION": "true",
        "TR_FASTPATH_EDGE_HEARTBEATS": "true",
        "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT": "100",
    }
    for key, val in {**live, name: value}.items():
        monkeypatch.setenv(key, val)
    settings = Settings(_env_file=None, environment="test", storage_backend="spanner-clickhouse")  # type: ignore[call-arg]
    assert edge_policy_publisher.edge_heartbeats(settings) == {"fastpath_edge_heartbeats": {}}


@pytest.mark.parametrize("fails", ["run services describe", "run revisions describe", "--region=southamerica-east1"])
def test_the_look_at_the_routers_fails_when_a_read_does(tmp_path: Path, fails: str) -> None:
    env = _env_of(TR_FASTPATH_EDGE_HEARTBEATS="true")
    assert _look_at_the_routers(tmp_path, env, fails=fails, block=_block("TR_READ_ONLY")).returncode != 0


def _words() -> list[str]:
    return _read_of("edge_heartbeat", "--size")


def _written_window() -> tuple[int, int]:
    words = _words()
    start, end = (comparison_day.milliseconds(_value(words, name)) for name in ("--start", "--end"))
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
    assert "Steps 8, 11, 12 and 14 each have two sizes, a tenth and then all, with a half between them when" in design
    assert "reads a gate, and a size of step 11, 12 or 14, over four hours or more" in design
    assert '"Marking heartbeats" and "Answering heartbeats").' in design


def test_a_sizes_close_off_reads_pythons_heartbeat_counts_without_minimums(tmp_path: Path) -> None:
    """Step 4 runs comparison_day.py --of heartbeat --size --no-least over the
    size's window, passing when most routers saw no heartbeat and failing on
    any Python failed, differs, or unexplained forced stop."""
    assert "not read again" not in TEXT
    words, *parts = _reads_of("heartbeat", "--size", "--no-least")
    for one in (words, *parts):
        assert one[:2] == ["python3", "scripts/fastpath/comparison_day.py"]
    start, end = (comparison_day.milliseconds(_value(words, flag)) for flag in ("--start", "--end"))
    assert (start, end) == _written_window()

    def write_exports(
        *, quiet_extra: dict[str, int] | None = None, quiet_stop: bool = False, since: int = start + 10 * MINUTE,
        end: int = end,
    ) -> None:
        lines: list[str] = []
        for at in range(start - 15 * MINUTE, end + 16 * MINUTE, 5 * MINUTE):
            marked = 5 if at < start + 5 * MINUTE else 7
            lines.append(
                f"router-1 {_iso(at)} INFO trusted_router.services.shape_counts "
                f"metric=heartbeat_rules process=aa11 last=0 at_ms={at} "
                f'totals={{"arrived":{marked},"heartbeat_marked":{marked}}}\n'
            )
        for idx, proc in enumerate(("bb22", "cc33", "dd44"), start=2):
            stops = start + 30 * MINUTE if (quiet_stop and idx == 2) else end + 16 * MINUTE
            for at in range(start - 15 * MINUTE, stops, 5 * MINUTE):
                totals: dict[str, int] = {}
                if quiet_extra and idx == 2 and at >= since:
                    totals = {"arrived": sum(quiet_extra.values()), **quiet_extra}
                lines.append(
                    f"router-{idx} {_iso(at)} INFO trusted_router.services.shape_counts "
                    f"metric=heartbeat_rules process={proc} last=0 at_ms={at} "
                    f"totals={json.dumps(totals, separators=(',', ':'))}\n"
                )
        (tmp_path / "hb_rules_size.txt").write_text("".join(lines), encoding="utf-8")
        (tmp_path / "hb_served_size.txt").write_text("".join(
            f"router-1 {_iso(at)}\n" for at in range(start + 5 * MINUTE, end, 60 * MINUTE)), encoding="utf-8")

    def run(asked: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [sys.executable, str(READER), *asked], cwd=tmp_path, capture_output=True, text=True, check=False)

    def run_cmd() -> tuple[int, dict[str, Any]]:
        done = run(words[2:])  # as it is written
        return done.returncode, json.loads(done.stdout)

    write_exports()
    code, found = run_cmd()
    assert code == 0 and found["counts"] and found["served"] == 2 and found["served_least"] == 0, found

    write_exports(quiet_extra={"failed": 1})
    code, found = run_cmd()
    assert code == 1 and not found["counts"] and found["wrong"] == {"failed": 1}, found

    write_exports(quiet_extra={"differs": 1})
    code, found = run_cmd()
    assert code == 1 and not found["counts"] and found["wrong"] == {"differs": 1}, found

    write_exports(quiet_stop=True)
    code, found = run_cmd()
    assert code == 1 and not found["counts"] and found["unexplained"] == ["bb22"], found

    # Of a window longer than a day, by the parts that the section has for one:
    # they have every hour of it, so a fault in any is in one's answer.
    times = [[comparison_day.milliseconds(_value(one, flag)) for flag in ("--start", "--end")] for one in parts]
    [of_which] = re.findall(r"Of the 25 hours from `([^`]+)` to `([^`]+)`, they are:", TEXT)
    first, late = map(comparison_day.milliseconds, of_which)
    assert first == start and late - first == 25 * 60 * MINUTE
    assert times[0][0] == first and times[-1][1] == late
    assert all(later[0] <= earlier[1] for earlier, later in zip(times, times[1:], strict=False))
    write_exports(end=late)
    whole = _apart(words[2:])
    whole[whole.index("--end") + 1] = _iso(late)
    assert run(whole).returncode == 2
    assert [run(one[2:]).returncode for one in parts] == [0] * len(parts)
    for hour in (0, 12, 22, (late - start) // (60 * MINUTE) - 1):
        at = start + hour * 60 * MINUTE + 30 * MINUTE
        write_exports(end=late, quiet_extra={"differs": 1}, since=at)
        found_by = [run(one[2:]).returncode for one in parts]
        assert 1 in found_by, hour
        for (first, last), code in zip(times, found_by, strict=True):
            # Of a fault within ten minutes of its ends a part may tell or not.
            if first <= at < last or not first - 10 * MINUTE <= at <= last + 10 * MINUTE:
                assert code == (first <= at < last), (hour, first, last)


def test_the_stop_names_both_files_that_have_the_size() -> None:
    name, value = _stop_assignment()
    assert (name, value) == ("TR_FASTPATH_EDGE_HEARTBEAT_PERCENT", "0")
    said = TEXT.split("**To stop**", 1)[1]
    assert "`scripts/deploy/rollout.sh`" in said and "`tests/test_fastpath_lists.py`" in said
    for path in ("scripts/deploy/rollout.sh", "tests/test_fastpath_lists.py"):
        assert name in (ROOT / path).read_text(encoding="utf-8")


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
