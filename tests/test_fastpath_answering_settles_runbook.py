"""Step 11's section of docs/runbooks/fastpath-deploy.md, "Answering settles":
its commands are run here as they are written, over lines of the shapes that
the nodes and the routers have."""

from __future__ import annotations

import importlib.util
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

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


def _env_of(**env: str) -> str:
    listed = [{"name": name, "value": value} for name, value in env.items()]
    listed.append({"name": "TR_SECRET", "valueFrom": {}})  # type: ignore[dict-item]
    return json.dumps({"spec": {"containers": [{"env": listed}]}})


def test_the_look_at_a_router_shows_what_it_publishes() -> None:
    """A read-only router names nobody, so that it is one shows before a size."""
    code = re.search(r"python3 -c '(import json,sys; env=.*?)'\)\"", _block("TR_READ_ONLY"))
    assert code is not None
    before = _run([sys.executable, "-c", code[1]], stdin=_env_of(TR_FASTPATH_EDGE_SETTLES="true"))
    assert before.stdout.strip() == "[None, 'true', None, None]"
    assert f"prints `{before.stdout.strip()}`" in SECTION
    during = _run(
        [sys.executable, "-c", code[1]],
        stdin=_env_of(TR_READ_ONLY="on", TR_FASTPATH_EDGE_SETTLES="true", TR_FASTPATH_EDGE_SETTLE_PERCENT="10"),
    )
    assert during.stdout.strip() == "['on', 'true', None, '10']"


def _settles(at: int, process: str, instance: str, **totals: int) -> str:
    said = json.dumps({"arrived": sum(totals.values()), **totals}, separators=(",", ":"))
    held = json.dumps({"arrived": totals["same"], "same": totals["same"]}, separators=(",", ":"))
    return (
        f"{instance}\t{_iso(at)}\t2026/12/26 14:00:00 fastpath edge settles total: metric=edge_settles "
        f"process={process} last=0 at_ms={at} totals={said} held_back={held}\n"
    )


def _iso(at: int) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(at / 1000, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


MINUTE = 60_000


def _a_day(tmp_path: Path, start: int, end: int, *, answered: int = 1000, more: dict[str, int] | None = None) -> None:
    """What the two exports have of a day in which each of two nodes answered
    `answered` settles and compared ten of the hundredth."""
    lines, served = [], []
    for instance, process in zip(NODES, ("aa11", "bb22"), strict=True):
        lines.append(_settles(start - MINUTE, process, instance, answered=0, same=0))
        lines.append(_settles(start + MINUTE, process, instance, answered=0, same=0))
        for at in range(start + 5 * MINUTE, end + 2 * MINUTE, 5 * MINUTE):
            lines.append(_settles(at, process, instance, answered=answered, same=10, **(more or {})))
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
    ("answered", "more", "code"),
    [(499, {}, 1), (1000, {"passed.no_rules": 1}, 1), (1000, {"asked.refused": 1}, 0)],
)
def test_a_size_fails_and_passes_on_what_the_text_says(
    tmp_path: Path, answered: int, more: dict[str, int], code: int
) -> None:
    _a_day(tmp_path, *_written_day(), answered=answered, more=more)
    got, found = _read_the_size(tmp_path)
    assert got == code, found


def _pass_start(process: str) -> str:
    return (
        f"2026/12/26 14:00:00 fastpath edge settle pass total: process={process} started_ms=1798300000000 "
        'last=0 at_ms=1798300000000 totals={"passes":0}\n'
    )


@pytest.mark.parametrize(
    ("started", "said", "code"),
    [
        (("aa11", "aa11", "bb22"), "", 0),
        # One that ended before its first totals, whatever its node's next process says.
        (("aa11", "cc33", "cc33", "bb22"), "no totals of process=cc33", 1),
        # An export with no line is no evidence.
        ((), "", 1),
    ],
)
def test_a_process_that_ended_before_its_first_totals_is_named(
    tmp_path: Path, started: tuple[str, ...], said: str, code: int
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
    (tmp_path / "passes.log").write_text("".join(map(_pass_start, started)), encoding="utf-8")
    done = subprocess.run(awk, cwd=tmp_path, capture_output=True, text=True, check=False)  # noqa: S603
    assert (done.returncode, " ".join(done.stdout.split())) == (code, said)


def test_the_sizes_are_a_tenth_and_then_all_as_the_design_has_them() -> None:
    text = " ".join(SECTION.split())
    assert "**Then the sizes**: a tenth (`10`), and then all (`100`)" in text
    assert "all is answered only after the tenth's day is closed off" in text
    design = " ".join((ROOT / "docs" / "design" / "fast-admission-terminals.md").read_text(encoding="utf-8").split())
    assert "Go answers settles, 10%, then all (§8: step 11 has no size of one workspace)" in design
    assert "Steps 8 and 11 are the exceptions" in design


def test_the_policies_that_stop_a_size_are_deployed() -> None:
    """A name that no policy has would never be seen to page."""
    policies = (ROOT / "scripts" / "deploy" / "gateway-alerts").glob("*.yaml")
    deployed = "\n".join(path.read_text(encoding="utf-8") for path in policies)
    text = " ".join(SECTION.split())
    for name in (
        "TR Gateway: settle unavailable surge", "TR Gateway: billing path 5xx",
        "TR Gateway: settle 503 not marked retryable",
    ):
        assert f"`{name}`" in text and name in deployed, name


def test_no_workspace_is_named_in_the_section() -> None:
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", SECTION)
