"""Step 17's section of docs/runbooks/fastpath-deploy.md, "Requests that do not
stream": its commands are run here as they are written, over lines of the shapes
that the nodes and the routers have, and its settings, readbacks and step order
are parsed from its own text."""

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
PERCENT = "TR_FASTPATH_NOT_STREAMING_PERCENT"
ANSWERS = "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"
IMAGES = "TR_ASYNC_SETTLE_IMAGE_INPUT"
ON = {"TR_FASTPATH_SETTLE_MARK_PERCENT": "100", "TR_FASTPATH_EDGE_SETTLE_PERCENT": "100"}
PARTS = (
    "**Before the first size**",
    "**Then the sizes**",
    "**A size is closed off**",
    "**Then images**",
    "**Then the answers**",
    "**To stop**",
    "**The releases do not go back.**",
)


def _part(heading: str) -> str:
    idx = PARTS.index(heading)
    after = SECTION.split(heading, 1)[1]
    if idx + 1 < len(PARTS):
        after = after.split(PARTS[idx + 1], 1)[0]
    return after


def _block(starts: str) -> str:
    [found] = [b for b in re.findall(r"^ *```bash\n(.*?)^ *```$", SECTION, flags=re.M | re.S) if starts in b]
    return str(found)


def _words(starts: str) -> list[str]:
    return shlex.split(_block(starts).replace("\\\n", " "))


def _start_settings(monkeypatch: pytest.MonkeyPatch, **values: Any) -> Settings:
    with monkeypatch.context() as patch:
        for name in list(os.environ):
            if name.upper().startswith(("TR_FASTPATH_", "TR_ASYNC_SETTLE_")):
                patch.delenv(name)
        return Settings(**{  # type: ignore[call-arg]
            "_env_file": None,
            "environment": "test",
            "storage_backend": "spanner-clickhouse",
            "fastpath_pilot_all": True,
            "fastpath_full_record": True,
            "fastpath_marked_settles": True,
            "fastpath_settle_followups": True,
            "async_settle_enabled": True,
            "async_settle_protection": True,
            "fastpath_settle_mark_percent": 100,
            "fastpath_edge_settles": True,
            "fastpath_edge_settle_percent": 100,
            **values,
        })


@pytest.mark.parametrize(("env", "shown"), [
    ({**ON, PERCENT: "0", ANSWERS: "false"}, "[[], ['100'], ['100'], ['0'], ['false']]"),
    # The settle drain's, which copies the two marks' and has neither of the edge's.
    ({"TR_FASTPATH_SETTLE_MARK_PERCENT": "100", PERCENT: "0"}, "[[], ['100'], [], ['0'], []]"),
    # A revision of a release that does not have them names neither.
    (ON, "[[], ['100'], ['100'], [], []]"),
    ({**ON, "TR_READ_ONLY": "on", PERCENT.lower(): "10", ANSWERS: "true"}, "[['on'], ['100'], ['100'], ['10'], ['true']]"),
    # Answers-only stop leaves the fourth field at 100 and sets the fifth to false.
    ({**ON, PERCENT: "100", ANSWERS: "false"}, "[[], ['100'], ['100'], ['100'], ['false']]"),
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


@pytest.mark.parametrize(("env", "shown"), [
    ({IMAGES: "true"}, "['true']"),
    ({IMAGES.lower(): "true"}, "['true']"),
    ({IMAGES: "false"}, "['false']"),
    ({}, "[]"),
])
def test_the_images_look_shows_what_each_router_has(tmp_path: Path, env: dict[str, str], shown: str) -> None:
    done = _look_at_the_routers(tmp_path, _env_of(**env), block=_block(IMAGES))
    assert done.returncode == 0, done
    assert done.stdout.splitlines() == [
        f"{region} trusted-router-00001 {shown}"
        for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1")
    ]
    images_text = " ".join(_part("**Then images**").split())
    if env.get(IMAGES) == "true":
        assert f"each of the four regions prints `{shown}`" in images_text
    elif env.get(IMAGES) == "false" or not env:
        assert f"`{shown}`" in images_text


def test_the_settle_drain_has_what_the_look_shows_of_it() -> None:
    """So a line of its own without the percent is of a release from before it,
    and images stay router-only."""
    spec = importlib.util.spec_from_file_location("settle_drain_config", ROOT / "scripts/deploy/settle_drain_config.py")
    assert spec and spec.loader
    drain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drain)
    of_it = {*drain.PINS, *drain.COPIED, *drain.OPTIONAL_COPIED_BOOLS, *drain.OPTIONAL_COPIED_MARKS}
    names = re.findall(r'"(TR_[A-Z_]+)"', _block("TR_READ_ONLY"))
    assert [name in of_it for name in names] == [False, True, False, True, False]
    assert IMAGES not in of_it


@pytest.mark.parametrize("marker", ["TR_READ_ONLY", IMAGES])
@pytest.mark.parametrize("fails", ["run services describe", "run revisions describe", "--region=southamerica-east1"])
def test_the_look_at_the_routers_fails_when_a_read_does(tmp_path: Path, marker: str, fails: str) -> None:
    assert _look_at_the_routers(tmp_path, _env_of(**ON), fails=fails, block=_block(marker)).returncode != 0


def test_a_release_that_reads_the_settings_is_told_by_its_source(tmp_path: Path) -> None:
    """The pin check requires all three edge policy members, including image_input."""
    words = _words("git grep")
    assert words[:4] == ["git", "grep", "-l", "--all-match"]
    sep = words.index("--")
    assert words[sep - 1] == "HEAD"
    target_path = words[sep + 1]
    said = (ROOT / target_path).read_text(encoding="utf-8")
    required = ("fastpath_not_streaming_percent", "fastpath_edge_settle_not_streaming", "image_input")
    patterns = [words[i + 1] for i in range(4, sep - 1) if words[i] == "-e"]
    assert len(patterns) == len(required)
    for member in required:
        assert any(member in pat for pat in patterns), (member, patterns)
        assert f'json:"{member}' in said

    # On the real repo HEAD, the command exits 0 and names edgepolicy.go.
    live = subprocess.run(words, cwd=ROOT, capture_output=True, text=True, check=False)  # noqa: S603
    assert live.returncode == 0 and target_path in live.stdout, live

    # In a temp repo: full file exits 0; missing any one member (such as image_input) exits 1.
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    (tmp_path / target_path).parent.mkdir(parents=True)
    cases = [
        ("package routingsnapshot\n", 1),
        *(("\n".join(line for line in said.splitlines() if f'json:"{member}' not in line) + "\n", 1)
          for member in required),
        (said, 0),
    ]
    for text, code in cases:
        (tmp_path / target_path).write_text(text, encoding="utf-8")
        for argv in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=one", "-c", "user.email=one@example.com", "commit", "-q", "-m", "one"]):
            subprocess.run(["git", *argv], cwd=tmp_path, env=env, check=True)  # noqa: S603, S607
        done = subprocess.run(words, cwd=tmp_path, env=env, capture_output=True, text=True, check=False)  # noqa: S603
        assert (done.returncode, target_path in done.stdout) == (code, code == 0), done


def _a_window(
    tmp_path: Path, words: list[str], *, each: dict[str, int], streams: dict[str, int], held: int,
    duration_ms: int = comparison_day.WINDOW_MS,
) -> None:
    """Of each of two nodes, `each` ends of settles that do not stream beside the streams' own."""
    start, end = (comparison_day.milliseconds(words[words.index(name) + 1]) for name in ("--start", "--end"))
    assert end - start == duration_ms
    lines, served, passes = [], [], []

    def line(at: int, process: str, node: str, ends: dict[str, int], held_back: dict[str, int], ns: dict[str, int]) -> str:
        said = [json.dumps(one, separators=(",", ":")) for one in ({"arrived": sum(ends.values()), **ends}, held_back, ns)]
        return (f"{node}\t{_iso(at)}\t2026/12/28 14:00:00 fastpath edge settles total: metric=edge_settles process={process} "
                f"last=0 at_ms={at} totals={said[0]} held_back={said[1]} not_streaming={said[2]}\n")

    # Baseline counts carried from before the window so the first in-window line carries not_streaming=.
    base_ns = {"same": 1}
    base_held = {"same": 1}
    total = {word: streams.get(word, 0) + each.get(word, 0) + base_ns.get(word, 0) for word in {**streams, **each, **base_ns}}
    after_ns = {word: each.get(word, 0) + base_ns.get(word, 0) for word in {**each, **base_ns}}
    after_held = {"same": held + base_held["same"]}
    for node, process in zip(NODES, ("aa11", "bb22"), strict=True):
        lines += [line(start + at * MINUTE, process, node, base_ns, base_held, base_ns) for at in (-11, -1, 1)]
        for at in range(start + 5 * MINUTE, end + 11 * MINUTE, 5 * MINUTE):
            lines.append(line(at, process, node, total, after_held, after_ns))
            served += [f"{node} {_iso(at)}\n"] * (at < end)
        passes += [_pass_total(process, start - 60 * MINUTE, at)
                   for at in range(start - 10 * MINUTE, end + 10 * MINUTE, 5 * MINUTE)]
    for name, text in (("settles.log", lines), ("served.txt", served), ("passes.log", passes)):
        (tmp_path / name).write_text("".join(text), encoding="utf-8")


@pytest.mark.parametrize(("what", "each", "held_short", "code"), [
    ("compared", {"same": 500}, 0, 0),
    ("compared", {"same": 499}, 0, 1),
    ("compared", {"same": 500, "answered": 1}, 0, 1),
    ("answered", {"answered": 500, "same": 5}, 0, 0),
    ("answered", {"answered": 499, "same": 5}, 0, 1),
    ("answered", {"answered": 500, "same": 4}, 0, 1),
    ("answered", {"answered": 500, "same": 5}, 1, 1),
    ("answered", {"answered": 500, "same": 5, "asked.refused": 1}, 0, 0),
])
def test_a_size_is_read_by_the_command_as_it_is_written(
    tmp_path: Path, what: str, each: dict[str, int], held_short: int, code: int,
) -> None:
    """The streams beside them, of which there are enough of everything, fill no size of these."""
    words = _words(f"--not-streaming {what}")
    assert words[:2] == ["python3", "scripts/fastpath/comparison_day.py"]
    assert [word for word in words if word.endswith((".log", ".txt"))] == ["served.txt", "passes.log", "apart.txt", "settles.log"]
    held = 300 + (each["same"] - held_short if what == "answered" else 0)
    _a_window(tmp_path, words, each=each, streams={"answered": 9000, "same": 300}, held=held)
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(ROOT / words[1]), *words[2:]], cwd=tmp_path, capture_output=True, text=True, check=False)
    found: dict[str, Any] = json.loads(done.stdout)
    assert done.returncode == code, found
    assert found["served"] == 2 * each["same" if what == "compared" else "answered"]
    for name in ("served", "held_back_compared", "not_streaming_ends"):
        assert re.search(rf"`{name}`", SECTION) and name in found
    if held_short:
        assert "compared_beside_the_hundredth" in found["wrong"] and "`compared_beside_the_hundredth`" in SECTION
    if what == "compared" and "answered" in each:
        assert "not_streaming.answered" in found["wrong"] and "`not_streaming.answered`" in SECTION


def test_the_tenth_command_accepts_a_hundred_after_a_day(tmp_path: Path) -> None:
    """With --tenth after a full day, 100 compared non-streaming settles pass and 99 fail."""
    words = _words("--not-streaming compared")
    start = comparison_day.milliseconds(words[words.index("--start") + 1])
    day_end = start + comparison_day.DAY_MS
    tenth_words = list(words)
    tenth_words[tenth_words.index("--end") + 1] = _iso(day_end)
    tenth_words.insert(tenth_words.index("--size") + 1, "--tenth")
    for each_same, code in ((50, 0), (49, 1)):
        _a_window(
            tmp_path, tenth_words, each={"same": each_same}, streams={"answered": 9000, "same": 300},
            held=300, duration_ms=comparison_day.DAY_MS,
        )
        done = subprocess.run(  # noqa: S603
            [sys.executable, str(ROOT / tenth_words[1]), *tenth_words[2:]],
            cwd=tmp_path, capture_output=True, text=True, check=False,
        )
        found: dict[str, Any] = json.loads(done.stdout)
        assert (done.returncode, found["served"], found["served_least"]) == (code, 2 * each_same, 100), found


def test_the_hundredth_is_read_by_the_command_as_it_is_written(tmp_path: Path) -> None:
    words = _words("held-back")
    assert words[:4] == ["python3", "scripts/fastpath/close_off.py", "held-back", "--not-streaming"]
    start = comparison_day.milliseconds(words[words.index("--from") + 1])
    end = comparison_day.milliseconds(words[words.index("--to") + 1])
    hour = _iso(end - 60 * MINUTE)[:13]
    proc = "ab" * 8
    for step_8, step_17, code in ((50, 9, 1), (1, 10, 0)):
        names = json.dumps({f"step=17 admitted={hour}": step_17, f"step=8 admitted={hour}": step_8}, separators=(",", ":"))
        lines = [
            f"INFO trusted_router.services.shape_counts metric=settle_held_back process={proc} last=0 at_ms={at} totals={{}}\n"
            for at in range(start + 5 * MINUTE, end - MINUTE, 5 * MINUTE)
        ]
        lines.append(
            f"INFO trusted_router.services.shape_counts metric=settle_held_back process={proc} last=0 "
            f"at_ms={end - MINUTE} totals={names}\n"
        )
        (tmp_path / "held.txt").write_text("".join(lines), encoding="utf-8")
        done = subprocess.run(  # noqa: S603
            [sys.executable, str(ROOT / words[1]), *words[2:]], cwd=tmp_path, capture_output=True, text=True, check=False)
        assert done.returncode == code, done
        assert json.loads(done.stdout)["compared_at_least"] == step_17

    # Missing reporting intervals (a 234-minute gap, or a single final report) fail the read.
    names_10 = json.dumps({f"step=17 admitted={hour}": 10}, separators=(",", ":"))
    for bad_lines in (
        [
            f"INFO trusted_router.services.shape_counts metric=settle_held_back process={proc} last=0 at_ms={start + 5 * MINUTE} totals={{}}\n",
            f"INFO trusted_router.services.shape_counts metric=settle_held_back process={proc} last=0 at_ms={end - MINUTE} totals={names_10}\n",
        ],
        [
            f"INFO trusted_router.services.shape_counts metric=settle_held_back process={proc} last=0 at_ms={end - MINUTE} totals={names_10}\n",
        ],
    ):
        (tmp_path / "held.txt").write_text("".join(bad_lines), encoding="utf-8")
        bad = subprocess.run(  # noqa: S603
            [sys.executable, str(ROOT / words[1]), *words[2:]], cwd=tmp_path, capture_output=True, text=True, check=False)
        assert bad.returncode == 1 and json.loads(bad.stdout)["faults"], bad


def test_step_order_prerequisites_and_instance_drain_are_enforced_from_the_text() -> None:
    """Order matches design section 5; step 11 closure is mandatory; the
    instance-drain prerequisite repeats this section's five-service loop."""
    positions = [SECTION.index(heading) for heading in PARTS]
    assert positions == sorted(positions), positions

    intro = " ".join(SECTION.split("**Before the first size**", 1)[0].split())
    assert intro.index(PERCENT) < intro.index(IMAGES) < intro.index(ANSWERS)

    # Prerequisite 1 requires step 11's last size (every workspace) to be closed off, never optional.
    prereqs = _part("**Before the first size**")
    [step1] = re.findall(r"^1\.\s+(.*?)(?=\n2\.\s+)", prereqs, flags=re.M | re.S)
    step1_flat = " ".join(step1.split())
    assert re.search(r"step 11\b.*\bevery workspace\b.*\bis closed off\b", step1_flat, re.I), step1_flat
    assert '"Answering settles"' in step1_flat
    assert not re.search(
        r"\b(?:optional|optionally|need not|not required|may|might|skip|skipped|if desired|unless|later)\b",
        step1_flat,
        re.I,
    ), step1_flat

    # Prerequisite 4 spells out the instance-drain check with this section's five-service loop and expected values.
    [step4] = re.findall(r"^4\.\s+(.*?)(?=\n5\.\s+)", prereqs, flags=re.M | re.S)
    step4_flat = " ".join(step4.split())
    assert "`serving.txt`" in step4_flat and "`instances_left.py`" in step4_flat
    after_drain = step4_flat.split("`instances_left.py`", 1)[1]
    for required in (
        "`serving-after.txt`",
        "`cmp serving.txt serving-after.txt`",
        "`[[], ['100'], ['100'], ['0'], ['false']]`",
        "`[[], ['100'], [], ['0'], []]`",
    ):
        assert required in after_drain, required
    assert "TR_FASTPATH_MARKED_SETTLES=false" not in step4_flat


def test_the_settings_and_stops_parsed_from_the_text_start_a_router(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every setting change in the sizes, images, answers and stop instructions is
    parsed from the runbook text itself and validated against Settings."""
    # 1. Sizes parsed from **Then the sizes**.
    sizes_text = " ".join(_part("**Then the sizes**").split())
    assert f"`{PERCENT}`" in sizes_text
    size_percents = re.findall(r"\(`(\d+)`\)", sizes_text.split("each by a change of", 1)[0])
    assert size_percents == ["10", "100", "50"]
    for pct in size_percents:
        cfg = _start_settings(monkeypatch, fastpath_not_streaming_percent=int(pct))
        assert cfg.fastpath_not_streaming_percent == int(pct) and not cfg.fastpath_edge_settle_not_streaming

    # 2. Images deployment parsed from **Then images** (must come before **Then the answers**).
    images_part = _part("**Then images**")
    images_text = " ".join(images_part.split())
    assert f'`{PERCENT}="100"`' in images_text and "before the answers" in images_text
    # The setting is absent from rollout.sh today; the runbook gives the exact line to add.
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text(encoding="utf-8")
    assert IMAGES not in rollout
    [added_block] = re.findall(r"^```text\n(.*?)^```$", images_part, flags=re.M | re.S)
    added_line = added_block.strip()
    m_add = re.fullmatch(r'"([A-Z0-9_]+)=(true|false)"', added_line)
    assert m_add and m_add.group(1) == IMAGES and m_add.group(2) == "true", added_line
    assert '"TR_ASYNC_SETTLE_DECIDE_ROUTE=true"' in rollout and '"TR_ASYNC_SETTLE_DECIDE_ROUTE=true"' in images_text
    cfg_img = _start_settings(
        monkeypatch, fastpath_not_streaming_percent=100, async_settle_image_input=(m_add.group(2) == "true"),
    )
    assert cfg_img.async_settle_image_input is True
    # Images' own way back turns it off.
    m_img_off = re.search(rf'"({IMAGES})=(true|false)"', images_text.split("To turn images back off", 1)[1])
    assert m_img_off and m_img_off.group(2) == "false"
    cfg_img_off = _start_settings(
        monkeypatch, fastpath_not_streaming_percent=100, async_settle_image_input=(m_img_off.group(2) == "true"),
    )
    assert cfg_img_off.async_settle_image_input is False

    # 3. Answers deployment parsed from **Then the answers**.
    answers_text = " ".join(_part("**Then the answers**").split())
    assert "images are live" in answers_text
    m_ans = re.search(rf"`{ANSWERS}` goes to `(true|false)`", answers_text)
    assert m_ans and m_ans.group(1) == "true"
    cfg_ans = _start_settings(
        monkeypatch, fastpath_not_streaming_percent=100, async_settle_image_input=True,
        fastpath_edge_settle_not_streaming=(m_ans.group(1) == "true"),
    )
    assert cfg_ans.fastpath_edge_settle_not_streaming is True

    # 4. Both stops parsed from **To stop**, plus policy installation/expiry verification.
    stop_part = _part("**To stop**")
    stop_text = " ".join(stop_part.split())
    [ans_stop_bullet] = re.findall(r"^- \*\*Answers-only stop\*\*(.*?)(?=\n- \*\*Full stop\*\*)", stop_part, flags=re.M | re.S)
    [full_stop_bullet] = re.findall(r"^- \*\*Full stop\*\*(.*?)(?=\n\n)", stop_part, flags=re.M | re.S)
    ans_stop_flat, full_stop_flat = " ".join(ans_stop_bullet.split()), " ".join(full_stop_bullet.split())

    m_stop_ans = re.search(rf"set `{ANSWERS}` to `(true|false)`", ans_stop_flat)
    m_stop_ans_pct = re.search(rf"leaving `{PERCENT}` at `\"(\d+)\"`", ans_stop_flat)
    assert m_stop_ans and m_stop_ans.group(1) == "false", ans_stop_flat
    assert m_stop_ans_pct and m_stop_ans_pct.group(1) == "100", ans_stop_flat
    assert "`['100']` in the fourth place" in ans_stop_flat and "`['false']` in the fifth place" in ans_stop_flat
    cfg_ans_stop = _start_settings(
        monkeypatch,
        fastpath_not_streaming_percent=int(m_stop_ans_pct.group(1)),
        async_settle_image_input=True,
        fastpath_edge_settle_not_streaming=(m_stop_ans.group(1) == "true"),
    )
    assert cfg_ans_stop.fastpath_not_streaming_percent == 100 and not cfg_ans_stop.fastpath_edge_settle_not_streaming

    m_full_img = re.search(rf"`\"{IMAGES}=(true|false)\"`", full_stop_flat)
    m_full_pct = re.search(rf"setting `{PERCENT}` to `\"(\d+)\"`", full_stop_flat)
    m_full_ans = re.search(rf"`{ANSWERS}` set to `(true|false)`", full_stop_flat)
    assert m_full_img and m_full_img.group(1) == "false", full_stop_flat
    assert m_full_pct and m_full_pct.group(1) == "0", full_stop_flat
    assert m_full_ans and m_full_ans.group(1) == "false", full_stop_flat
    assert "before or in the same change" in full_stop_flat
    assert "`['0']` in the fourth place" in full_stop_flat and "`['false']` in the fifth place" in full_stop_flat
    assert "`['false']` (or `[]`)" in full_stop_flat
    cfg_full_stop = _start_settings(
        monkeypatch,
        fastpath_not_streaming_percent=int(m_full_pct.group(1)),
        async_settle_image_input=(m_full_img.group(1) == "true"),
        fastpath_edge_settle_not_streaming=(m_full_ans.group(1) == "true"),
    )
    assert (
        cfg_full_stop.fastpath_not_streaming_percent == 0
        and not cfg_full_stop.fastpath_edge_settle_not_streaming
        and not cfg_full_stop.async_settle_image_input
    )

    # Policy install-or-expiry check is required before saying Python answers every settle.
    assert "installed a policy from after the last region's deploy" in stop_text
    assert "two minutes after that deploy" in stop_text and "expired" in stop_text
    assert (
        stop_text.index("installed a policy from after the last region's deploy")
        < stop_text.index("expired")
        < stop_text.index("Python answers every settle")
        < stop_text.index("Nothing else moves:")
    )

    # 5. What the two stops of steps 8 and 11 say that a router does not start with.
    with pytest.raises(ValueError, match="requires fastpath_settle_mark_percent of 100"):
        _start_settings(monkeypatch, fastpath_not_streaming_percent=100, fastpath_settle_mark_percent=0)
    with pytest.raises(ValueError, match="fastpath_edge_settle_percent of 100"):
        _start_settings(monkeypatch, fastpath_edge_settle_not_streaming=True, fastpath_edge_settle_percent=0)
    marking = " ".join(RUNBOOK.split("\n### Stopping, and going back\n", 1)[1].split("\n1. ", 1)[0].split())
    assert f"`{PERCENT}` to `\"0\"`" in marking
    settles = RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0].split("**To stop**", 1)[1]
    assert f"`{ANSWERS}` is `true` there" in " ".join(settles.split())


def test_rollback_floor_is_permanent_and_heartbeat_rollback_points_to_it() -> None:
    """Once step 17's percent has been above 0, neither routers, drain nor nodes
    may roll back below the step 17 readers, and the older heartbeat rollback
    enforces the same floor by pointing here."""
    no_back = " ".join(_part("**The releases do not go back.**").split())
    assert "Once a percent has been above `0`, no router, settle drain or node goes back below" in no_back
    assert "`leased_not_streaming`" in no_back and "cannot read such a row" in no_back
    assert not re.search(r"\b(?:may|can|allowed to|safe to) (?:go|roll) back below\b", no_back, re.I)
    assert not re.search(r"\b(?:once|after)\b.*\b(?:drained|empty|stopped|off)\b.*\b(?:go|roll) back\b", no_back, re.I)

    hb_rollback = RUNBOOK.split("\n### Stopping heartbeat marks, and going back\n", 1)[1].split("\n## ", 1)[0]
    [step6] = re.findall(r"^6\.\s+(.*)", hb_rollback, flags=re.M | re.S)
    step6_flat = " ".join(step6.split())
    assert f"once `{PERCENT}` has been above `0`" in step6_flat
    assert "no router, settle drain or node goes back below" in step6_flat
    assert '"The releases do not go back" in "Requests that do not stream"' in step6_flat


def test_tenth_and_held_back_gap_guidance_match_the_code() -> None:
    """--tenth accepts 100 non-streaming comparisons after a day and references
    design section 8.1 rather than Answering settles; held-back gap faults are
    documented in both Marking settles and Requests that do not stream."""
    sizes_text = " ".join(_part("**Then the sizes**").split())
    close_part = _part("**A size is closed off**")
    [item2] = re.findall(r"^2\.\s+(.*?)(?=\n3\.\s+)", close_part, flags=re.M | re.S)
    [item3] = re.findall(r"^3\.\s+(.*?)(?=\n4\.\s+)", close_part, flags=re.M | re.S)
    [item4] = re.findall(r"^4\.\s+(.*?)(?=\n5\.\s+)", close_part, flags=re.M | re.S)
    item2_flat, item3_flat, item4_flat = (" ".join(part.split()) for part in (item2, item3, item4))

    assert "section 8.1" in sizes_text and "docs/design/fast-admission-terminals.md" in sizes_text
    assert "`--tenth`" in sizes_text and re.search(r"\b(?:hundred|100)\b", sizes_text, re.I)
    assert re.search(r"\b(?:day|24 hours)\b", sizes_text, re.I)
    assert 'what a tenth with too few is, and when to stop at once are as "Answering settles"' not in sizes_text

    assert "`--tenth`" in item2_flat and re.search(r"\b(?:hundred|100)\b", item2_flat, re.I)
    assert "section 8.1" in item2_flat and "docs/design/fast-admission-terminals.md" in item2_flat
    assert "`--tenth`" in item3_flat and re.search(r"\b(?:hundred|100)\b", item3_flat, re.I)
    assert "2 has shown that a thousand of them do not stream" not in item3_flat

    assert "`says nothing from`" in item4_flat and "`no process reports from`" in item4_flat
    assert "new window" in item4_flat

    marking = " ".join(RUNBOOK.split("\n## Marking settles\n", 1)[1].split("\n### Closing off", 1)[0].split())
    assert "`says nothing from`" in marking and "`no process reports from`" in marking and "new window" in marking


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
    terminals = (ROOT / "docs" / "design" / "fast-admission-terminals.md").read_text(encoding="utf-8")
    assert "\n#### The standing comparison\n" in terminals


def test_no_workspace_is_named_in_the_section() -> None:
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", SECTION)
