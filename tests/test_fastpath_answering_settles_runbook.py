"""Step 11's section of docs/runbooks/fastpath-deploy.md, "Answering settles":
its commands are run here as they are written, over lines of the shapes that
the nodes and the routers have."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
SECTION = RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0]
READER = ROOT / "scripts" / "fastpath" / "comparison_day.py"
_spec = importlib.util.spec_from_file_location("comparison_day_for_answers", READER)
assert _spec and _spec.loader
comparison_day = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = comparison_day
_spec.loader.exec_module(comparison_day)

NODES = ("tr-fastpath-19", "tr-fastpath-20")


def _block(starts: str) -> str:
    [found] = [b for b in re.findall(r"^ *```bash\n(.*?)^ *```$", SECTION, flags=re.M | re.S) if starts in b]
    return str(found)


def _run(words: list[str], *, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(words, input=stdin, capture_output=True, text=True, check=False)  # noqa: S603


def _env_of(by_reference: str = "TR_OTHER", **env: str) -> str:
    listed: list[dict[str, object]] = [{"name": name, "value": value} for name, value in env.items()]
    listed.append({"name": by_reference, "valueFrom": {"secretKeyRef": {"name": "one", "key": "latest"}}})
    return json.dumps({"spec": {"containers": [{"env": listed}]}})


def _look_at_the_routers(tmp_path: Path, env: str, *, fails: str = "") -> subprocess.CompletedProcess[str]:
    """Run the look with a gcloud that prints what the real one would, and that
    exits 1 after it when its words have `fails` in them."""
    (tmp_path / "service.json").write_text(
        json.dumps({"status": {"traffic": [{"revisionName": "trusted-router-00001", "percent": 100}]}}),
        encoding="utf-8",
    )
    (tmp_path / "revision.json").write_text(env, encoding="utf-8")
    gcloud = tmp_path / "gcloud"
    gcloud.write_text(
        "#!/bin/sh\n"
        f'case "$*" in "run services "*) cat {tmp_path}/service.json;; "run revisions "*) cat {tmp_path}/revision.json;; esac\n'
        + (f'case "$*" in *"{fails}"*) exit 1;; esac\n' if fails else ""),
        encoding="utf-8",
    )
    gcloud.chmod(0o755)
    path = os.pathsep.join([str(tmp_path), str(Path(sys.executable).parent), "/usr/bin", "/bin"])
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", _block("TR_READ_ONLY")],
        cwd=ROOT, env={"PATH": path}, capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize(
    ("env", "shown"),
    [
        ({}, "[None, 'true', None, None]"),
        ({"TR_READ_ONLY": "on", "TR_FASTPATH_EDGE_SETTLE_PERCENT": "10"}, "['on', 'true', None, '10']"),
    ],
)
def test_the_look_at_the_routers_shows_what_each_publishes(tmp_path: Path, env: dict[str, str], shown: str) -> None:
    """A read-only router names nobody, so that it is one shows before a size."""
    done = _look_at_the_routers(tmp_path, _env_of(TR_FASTPATH_EDGE_SETTLES="true", **env))
    assert done.returncode == 0, done
    assert done.stdout.splitlines() == [
        f"{region} trusted-router-00001 {shown}"
        for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1")
    ]
    if not env:
        assert f"prints `{shown}`" in SECTION


@pytest.mark.parametrize("name", ["TR_READ_ONLY", "TR_FASTPATH_EDGE_SETTLE_WORKSPACES"])
def test_the_look_at_the_routers_shows_a_setting_that_is_read_from_a_secret(tmp_path: Path, name: str) -> None:
    """Its value stands elsewhere. Shown as none, it would name workspaces unseen."""
    done = _look_at_the_routers(tmp_path, _env_of(name, TR_FASTPATH_EDGE_SETTLES="true"))
    assert done.returncode == 0 and all("secretKeyRef" in line for line in done.stdout.splitlines()), done


def test_a_stop_is_seen_by_the_same_look(tmp_path: Path) -> None:
    done = _look_at_the_routers(
        tmp_path, _env_of(TR_FASTPATH_EDGE_SETTLES="true", TR_FASTPATH_EDGE_SETTLE_PERCENT="0"))
    [shown] = {line.split(" ", 2)[2] for line in done.stdout.splitlines()}
    assert f"prints `{shown}` of each" in " ".join(SECTION.split("**To stop**", 1)[1].split())


@pytest.mark.parametrize("fails", ["run services describe", "run revisions describe", "--region=southamerica-east1"])
def test_the_look_at_the_routers_fails_when_a_read_does(tmp_path: Path, fails: str) -> None:
    """Whatever was printed before it did: a whole line is no sign of a whole read."""
    assert _look_at_the_routers(tmp_path, _env_of(TR_FASTPATH_EDGE_SETTLES="true"), fails=fails).returncode != 0


def _settles(at: int, process: str, instance: str, *, held: int = 0, **totals: int) -> str:
    """`held` of the `same` are of the hundredth, the others of workspaces that
    the edge does not answer yet."""
    said = json.dumps({"arrived": sum(totals.values()), **totals}, separators=(",", ":"))
    held_back = json.dumps({"same": held} if held else {}, separators=(",", ":"))
    return (
        f"{instance}\t{_iso(at)}\t2026/12/26 14:00:00 fastpath edge settles total: metric=edge_settles "
        f"process={process} last=0 at_ms={at} totals={said} held_back={held_back}\n"
    )


def _iso(at: int) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(at / 1000, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


MINUTE = 60_000


def _a_day(
    tmp_path: Path, start: int, end: int, *, answered: int = 1000, held: int = 10, more: dict[str, int] | None = None
) -> None:
    """What the two exports have of a day in which each of two nodes answered
    `answered` settles, and compared `held` of the hundredth and 200 others."""
    lines, served = [], []
    for instance, process in zip(NODES, ("aa11", "bb22"), strict=True):
        lines.append(_settles(start - MINUTE, process, instance, answered=0, same=0))
        lines.append(_settles(start + MINUTE, process, instance, answered=0, same=0))
        for at in range(start + 5 * MINUTE, end + 2 * MINUTE, 5 * MINUTE):
            lines.append(_settles(at, process, instance, held=held, answered=answered, same=held + 200, **(more or {})))
            if at < end:
                served.append(f"{instance} {_iso(at)}\n")
    (tmp_path / "settles.log").write_text("".join(lines), encoding="utf-8")
    (tmp_path / "served.txt").write_text("".join(served), encoding="utf-8")


def _read_the_size(tmp_path: Path) -> tuple[int, dict[str, object]]:
    words = shlex.split(_block("--of settle --size").replace("\\\n", " "))
    assert words[:2] == ["python3", "scripts/fastpath/comparison_day.py"]
    start, end = (comparison_day.milliseconds(words[words.index(name) + 1]) for name in ("--start", "--end"))
    assert end - start == comparison_day.DAY_MS
    names = [word for word in words if word.endswith((".log", ".txt"))]
    assert names == ["served.txt", "apart.txt", "settles.log"]
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(READER), *words[2:]], cwd=tmp_path, capture_output=True, text=True, check=False)
    return done.returncode, json.loads(done.stdout)


def _written_day() -> tuple[int, int]:
    words = shlex.split(_block("--of settle --size").replace("\\\n", " "))
    return tuple(comparison_day.milliseconds(words[words.index(name) + 1]) for name in ("--start", "--end"))  # type: ignore[return-value]


def test_a_size_is_read_by_the_command_as_it_is_written(tmp_path: Path) -> None:
    _a_day(tmp_path, *_written_day())
    code, found = _read_the_size(tmp_path)
    assert code == 0, found
    # The names that the text tells an operator to look at.
    for name in ("served", "held_back_compared"):
        assert f"(`{name}`)" in SECTION and name in found
    assert (found["served"], found["held_back_compared"]) == (2000, 20)


@pytest.mark.parametrize(
    ("answered", "held", "more", "code"),
    [
        (499, 10, {}, 1),
        # Eight and ten compared of the hundredth, and four hundred that are none of it.
        (1000, 4, {}, 1),
        (1000, 5, {}, 0),
        (1000, 10, {"passed.no_rules": 1}, 1),
        (1000, 10, {"asked.refused": 1}, 0),
    ],
)
def test_a_size_fails_and_passes_on_what_the_text_says(
    tmp_path: Path, answered: int, held: int, more: dict[str, int], code: int
) -> None:
    _a_day(tmp_path, *_written_day(), answered=answered, held=held, more=more)
    got, found = _read_the_size(tmp_path)
    assert got == code, found


def _pass_total(process: str, *, last: int = 0) -> str:
    return (
        f"2026/12/26 14:00:00 fastpath edge settle pass total: process={process} started_ms=1798300000000 "
        f'last={last} at_ms=1798300000000 totals={{"passes":0}}\n'
    )


@pytest.mark.parametrize(
    ("passes", "said", "code"),
    [
        ([_pass_total("aa11"), _pass_total("aa11"), _pass_total("bb22")], "", 0),
        # One that ended before its first totals, whatever its node's next process says.
        ([_pass_total("aa11"), _pass_total("cc33"), _pass_total("bb22")], "no totals of process=cc33", 1),
        # A line that was cut off may be the only one of such a process.
        (["fastpath edge settle pass total: pro\n", _pass_total("aa11")], "a line names no process", 1),
        (["fastpath edge settle pass total: process=cc\n", _pass_total("aa11")], "a line names no process", 1),
        # An export with no line is no evidence.
        ([], "", 1),
    ],
)
def test_a_process_that_ended_before_its_first_totals_is_named(
    tmp_path: Path, passes: list[str], said: str, code: int
) -> None:
    block = _block("fastpath edge settle pass total: ")
    awk = shlex.split(block[block.index("awk '") :])
    assert awk[0] == "awk" and awk[2:] == ["settles.log", "passes.log"]
    # An apart line has a process's id too, and is no totals line.
    (tmp_path / "settles.log").write_text(
        _settles(MINUTE, "aa11", NODES[0], answered=0, same=0)
        + _settles(MINUTE, "bb22", NODES[1], answered=0, same=0)
        + f"{NODES[0]}\t{_iso(MINUTE)}\t2026/12/26 14:00:00 fastpath.settle_apart process=cc33 end=lost number=1 authorization_id=gwa-1\n",
        encoding="utf-8",
    )
    (tmp_path / "passes.log").write_text("".join(passes), encoding="utf-8")
    done = subprocess.run(awk, cwd=tmp_path, capture_output=True, text=True, check=False)  # noqa: S603
    assert (done.returncode, " ".join(done.stdout.split())) == (code, said)


def test_the_processes_are_read_from_before_the_size_and_whole() -> None:
    """One that served at S may have ended before its next line. A read that
    reached its limit has only the newest of its lines."""
    block = _block("fastpath edge settle pass total: ")
    [first] = re.findall(r'timestamp>="([^"]+)"', block)
    [limit] = re.findall(r"--limit=(\d+)", block)
    start, _ = _written_day()
    assert comparison_day.milliseconds(first) == start - 10 * MINUTE
    assert f'test "$(wc -l < passes.log)" -lt {limit} || exit 1' in block


def test_the_sizes_are_a_tenth_and_then_all_as_the_design_has_them() -> None:
    text = " ".join(SECTION.split())
    assert "**Then the sizes**: a tenth (`10`), and then all (`100`)" in text
    assert "all is answered only after the tenth's day is closed off" in text
    design = " ".join((ROOT / "docs" / "design" / "fast-admission-terminals.md").read_text(encoding="utf-8").split())
    assert "Go answers settles, 10%, then all (§8: step 11 has no size of one workspace)" in design
    assert "Steps 8 and 11 are the exceptions" in design


def test_the_policies_that_stop_a_size_are_deployed() -> None:
    """A name that no policy has would never be seen to page."""
    policies = [
        yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in (ROOT / "scripts" / "deploy" / "gateway-alerts").glob("*.yaml")
    ]
    deployed = {policy["displayName"] for policy in policies if policy["enabled"]}
    text = " ".join(SECTION.split())
    for name in (
        "TR Gateway: settle unavailable surge", "TR Gateway: billing path 5xx",
        "TR Gateway: settle 503 not marked retryable",
    ):
        assert f"`{name}`" in text and name in deployed, name


def test_no_workspace_is_named_in_the_section() -> None:
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", SECTION)
