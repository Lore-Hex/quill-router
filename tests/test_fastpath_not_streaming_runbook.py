"""Step 17's section of docs/runbooks/fastpath-deploy.md, "Requests that do not
stream": its commands are run here as they are written, over lines of the shapes
that the nodes and the routers have."""

from __future__ import annotations

import importlib.util
import json
import os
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
    ROOT,
    RUNBOOK,
    _env_of,
    _iso,
    _look_at_the_routers,
    _pass_total,
    comparison_day,
)
from trusted_router.config import Settings

SECTION = RUNBOOK.split("\n## Requests that do not stream\n", 1)[1].split("\n## ", 1)[0]
TEXT = " ".join(SECTION.split())
PERCENT, ANSWERS = "TR_FASTPATH_NOT_STREAMING_PERCENT", "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"
ON = {"TR_FASTPATH_SETTLE_MARK_PERCENT": "100", "TR_FASTPATH_EDGE_SETTLE_PERCENT": "100"}


def _block(starts: str) -> str:
    [found] = [b for b in re.findall(r"^ *```bash\n(.*?)^ *```$", SECTION, flags=re.M | re.S) if starts in b]
    return str(found)


def _words(starts: str) -> list[str]:
    return shlex.split(_block(starts).replace("\\\n", " "))


@pytest.mark.parametrize(("env", "shown"), [
    ({**ON, PERCENT: "0", ANSWERS: "false"}, "[[], ['100'], ['100'], ['0'], ['false']]"),
    # The settle drain's, which copies the two marks' and has neither of the edge's.
    ({"TR_FASTPATH_SETTLE_MARK_PERCENT": "100", PERCENT: "0"}, "[[], ['100'], [], ['0'], []]"),
    # A revision of a release that does not have them names neither.
    (ON, "[[], ['100'], ['100'], [], []]"),
    ({**ON, "TR_READ_ONLY": "on", PERCENT.lower(): "10", ANSWERS: "true"}, "[['on'], ['100'], ['100'], ['10'], ['true']]"),
])
def test_the_look_at_the_routers_shows_what_each_has(tmp_path: Path, env: dict[str, str], shown: str) -> None:
    done = _look_at_the_routers(tmp_path, _env_of(**env), block=_block("TR_READ_ONLY"))
    assert done.returncode == 0, done
    assert done.stdout.splitlines() == [
        f"{at} trusted-router-00001 {shown}"
        for at in ("trusted-router/us-central1", "trusted-router/us-east4", "trusted-router/europe-west4",
                   "trusted-router/southamerica-east1", "trusted-router-settle-drain/us-central1")
    ]
    if env.get(PERCENT) == "0":
        said = "Each of the four regions prints" if ANSWERS in env else "the settle drain, which has neither of the edge's two,"
        assert f"{said} `{shown}`" in TEXT
        # What a stop is seen by, in the places that the look has them.
        assert ("prints `['false']` in the fifth place of each router, and with the percent `['0']` in the fourth of all five"
                in TEXT)


def test_the_settle_drain_has_what_the_look_shows_of_it() -> None:
    """So a line of its own without the percent is of a release from before it."""
    spec = importlib.util.spec_from_file_location("settle_drain_config", ROOT / "scripts/deploy/settle_drain_config.py")
    assert spec and spec.loader
    drain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drain)
    of_it = {*drain.PINS, *drain.COPIED, *drain.OPTIONAL_COPIED_BOOLS, *drain.OPTIONAL_COPIED_MARKS}
    names = re.findall(r'"(TR_[A-Z_]+)"', _block("TR_READ_ONLY"))
    assert [name in of_it for name in names] == [False, True, False, True, False]


@pytest.mark.parametrize("fails", ["run services describe", "run revisions describe", "--region=southamerica-east1"])
def test_the_look_at_the_routers_fails_when_a_read_does(tmp_path: Path, fails: str) -> None:
    assert _look_at_the_routers(tmp_path, _env_of(**ON), fails=fails, block=_block("TR_READ_ONLY")).returncode != 0


def test_a_release_that_reads_the_settings_is_told_by_its_source(tmp_path: Path) -> None:
    """The command names the file that a node reads the policy with, and that file has both."""
    words = _words("git grep")
    assert words[:3] == ["git", "grep", "-l"] and words[4:6] == ["HEAD", "--"]
    said = (ROOT / words[6]).read_text(encoding="utf-8")
    assert words[3] == "fastpath_not_streaming_percent"
    assert all(f'json:"{name}' in said for name in (words[3], "fastpath_edge_settle_not_streaming"))
    # In a repository of its own: with the name it exits 0, and without it 1.
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    (tmp_path / words[6]).parent.mkdir(parents=True)
    for text, code in (("package routingsnapshot\n", 1), (said, 0)):
        (tmp_path / words[6]).write_text(text, encoding="utf-8")
        for argv in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=one", "-c", "user.email=one@example.com", "commit", "-q", "-m", "one"]):
            subprocess.run(["git", *argv], cwd=tmp_path, env=env, check=True)  # noqa: S603, S607
        done = subprocess.run(words, cwd=tmp_path, env=env, capture_output=True, text=True, check=False)  # noqa: S603
        assert (done.returncode, words[6] in done.stdout) == (code, code == 0), done


def _a_window(tmp_path: Path, words: list[str], *, each: dict[str, int], streams: dict[str, int], held: int) -> None:
    """Of each of two nodes, `each` ends of settles that do not stream beside the streams' own."""
    start, end = (comparison_day.milliseconds(words[words.index(name) + 1]) for name in ("--start", "--end"))
    assert end - start == comparison_day.WINDOW_MS
    lines, served, passes = [], [], []

    def line(at: int, process: str, node: str, ends: dict[str, int], held_back: dict[str, int], ns: dict[str, int]) -> str:
        said = [json.dumps(one, separators=(",", ":")) for one in ({"arrived": sum(ends.values()), **ends}, held_back, ns)]
        return (f"{node}\t{_iso(at)}\t2026/12/28 14:00:00 fastpath edge settles total: metric=edge_settles process={process} "
                f"last=0 at_ms={at} totals={said[0]} held_back={said[1]}" + (f" not_streaming={said[2]}" if ns else "") + "\n")

    total = {word: streams.get(word, 0) + each.get(word, 0) for word in {**streams, **each}}
    for node, process in zip(NODES, ("aa11", "bb22"), strict=True):
        lines += [line(start + at * MINUTE, process, node, {}, {}, {}) for at in (-11, -1, 1)]
        for at in range(start + 5 * MINUTE, end + 11 * MINUTE, 5 * MINUTE):
            lines.append(line(at, process, node, total, {"same": held} if held else {}, each))
            served += [f"{node} {_iso(at)}\n"] * (at < end)
        passes += [_pass_total(process, start - 60 * MINUTE, at)
                   for at in range(start - 10 * MINUTE, end + 10 * MINUTE, 5 * MINUTE)]
    for name, text in (("settles.log", lines), ("served.txt", served), ("passes.log", passes)):
        (tmp_path / name).write_text("".join(text), encoding="utf-8")


@pytest.mark.parametrize(("what", "each", "code"), [
    ("compared", {"same": 500}, 0),
    ("compared", {"same": 499}, 1),
    ("compared", {"same": 500, "answered": 1}, 1),
    ("answered", {"answered": 500, "same": 5}, 0),
    ("answered", {"answered": 499, "same": 5}, 1),
    ("answered", {"answered": 500, "same": 4}, 1),
    ("answered", {"answered": 500, "same": 5, "asked.refused": 1}, 0),
])
def test_a_size_is_read_by_the_command_as_it_is_written(tmp_path: Path, what: str, each: dict[str, int], code: int) -> None:
    """The streams beside them, of which there are enough of everything, fill no size of these."""
    words = _words(f"--not-streaming {what}")
    assert words[:2] == ["python3", "scripts/fastpath/comparison_day.py"]
    assert [word for word in words if word.endswith((".log", ".txt"))] == ["served.txt", "passes.log", "apart.txt", "settles.log"]
    held = 300 + (each["same"] if what == "answered" else 0)
    _a_window(tmp_path, words, each=each, streams={"answered": 9000, "same": 300}, held=held)
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(ROOT / words[1]), *words[2:]], cwd=tmp_path, capture_output=True, text=True, check=False)
    found: dict[str, Any] = json.loads(done.stdout)
    assert done.returncode == code, found
    assert found["served"] == 2 * each["same" if what == "compared" else "answered"]
    for name in ("served", "held_back_compared", "not_streaming_ends"):
        assert re.search(rf"`{name}`", SECTION) and name in found


def test_the_hundredth_is_read_by_the_command_as_it_is_written(tmp_path: Path) -> None:
    words = _words("held-back")
    assert words[:4] == ["python3", "scripts/fastpath/close_off.py", "held-back", "--not-streaming"]
    end = comparison_day.milliseconds(words[words.index("--to") + 1])
    hour = _iso(end - 60 * MINUTE)[:13]
    for step_8, step_17, code in ((50, 9, 1), (1, 10, 0)):
        names = json.dumps({f"step=17 admitted={hour}": step_17, f"step=8 admitted={hour}": step_8}, separators=(",", ":"))
        (tmp_path / "held.txt").write_text(
            f"INFO trusted_router.services.shape_counts metric=settle_held_back process={'ab' * 8} last=0 "
            f"at_ms={end - MINUTE} totals={names}\n", encoding="utf-8")
        done = subprocess.run(  # noqa: S603
            [sys.executable, str(ROOT / words[1]), *words[2:]], cwd=tmp_path, capture_output=True, text=True, check=False)
        assert done.returncode == code, done
        assert json.loads(done.stdout)["compared_at_least"] == step_17


def test_the_sizes_and_the_stop_name_what_a_router_starts_with(monkeypatch: pytest.MonkeyPatch) -> None:
    """In the order that the section has them, and back."""
    assert "**Then the sizes**: a tenth (`10`), and then all (`100`), with a half (`50`) between them when" in TEXT
    assert TEXT.index("**Then the sizes**") < TEXT.index("**Then the answers**") < TEXT.index("**To stop**")
    assert TEXT.index("TR_ASYNC_SETTLE_IMAGE_INPUT") > TEXT.index("**Then the answers**")
    for name in list(os.environ):
        if name.upper().startswith(("TR_FASTPATH_", "TR_ASYNC_SETTLE_")):
            monkeypatch.delenv(name)

    def start(**values: Any) -> Settings:
        of_step_11 = {"fastpath_edge_settles": True, "fastpath_edge_settle_percent": 100}
        return Settings(**{  # type: ignore[call-arg]
            "_env_file": None, "environment": "test", "storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True,
            "fastpath_full_record": True, "fastpath_marked_settles": True, "fastpath_settle_followups": True,
            "async_settle_admission_enabled": True, "async_settle_enabled": True, "async_settle_protection": True,
            "fastpath_settle_mark_percent": 100, **of_step_11, **values})

    percent, answers = (name.removeprefix("TR_").lower() for name in (PERCENT, ANSWERS))
    for values in ({percent: 10}, {percent: 50}, {percent: 100}, {percent: 100, answers: True},
                   {percent: 100, answers: False}, {percent: 0, answers: False}):
        start(**values)
    # What the two stops of steps 8 and 11 say that a router does not start with.
    with pytest.raises(ValueError, match="requires fastpath_settle_mark_percent of 100"):
        start(**{percent: 100, "fastpath_settle_mark_percent": 0})
    with pytest.raises(ValueError, match="fastpath_edge_settle_percent of 100"):
        start(**{answers: True, "fastpath_edge_settle_percent": 0})
    marking = " ".join(RUNBOOK.split("\n### Stopping, and going back\n", 1)[1].split("\n1. ", 1)[0].split())
    assert f"`{PERCENT}` to `\"0\"`" in marking
    settles = RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0].split("**To stop**", 1)[1]
    assert f"`{ANSWERS}` is `true` there" in " ".join(settles.split())


def test_what_the_section_points_to_is_there() -> None:
    for name, of in ((PERCENT, "scripts/deploy/fastpath_lists.sh"), (ANSWERS, "scripts/deploy/rollout.sh"),
                     (ANSWERS, "tests/test_fastpath_lists.py")):
        assert f"`{of}`" in SECTION and name in (ROOT / of).read_text(encoding="utf-8")
    for heading in ("## Marking settles", "## Answering settles", "## Taking a pinned release",
                    "## Raising the settle route weight", "### Closing off a day, or a size"):
        assert f"\n{heading}\n" in RUNBOOK and f'"{heading.lstrip("# ")}"' in TEXT
    marking = RUNBOOK.split("\n## Marking settles\n", 1)[1].split("\n## ", 1)[0]
    for bold in ("**A size has its numbers**", "**While any row is marked**"):
        assert f"\n{bold}" in marking and f'"{bold.strip("*")}"' in TEXT
    design = (ROOT / "docs" / "design" / "fast-admission-not-streaming.md").read_text(encoding="utf-8")
    for heading in ("5. Order", "7. The way back"):
        assert f"\n## {heading}\n" in design and f"section {heading[0]} of the design" in TEXT


def test_no_workspace_is_named_in_the_section() -> None:
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", SECTION)
