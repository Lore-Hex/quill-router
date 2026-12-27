"""Step 17's section of docs/runbooks/fastpath-deploy.md, "Requests that do not
stream": its commands are run here as they are written, over lines of the shapes
that the nodes and the routers have, and its settings, readbacks and step order
are parsed from its own text."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.test_edge_policy_new_members import _wrong
from tests.test_fastpath_answering_settles_runbook import (
    LOOK,
    MINUTE,
    NODES,
    ROOT,
    RUNBOOK,
    SERVES,
    _apart,
    _env_of,
    _iso,
    _look_at_the_routers,
    _pass_total,
    _reads_of,
    _value,
    comparison_day,
)
from tests.test_fastpath_lists import env_vars_of
from trusted_router.config import Settings
from trusted_router.services import edge_policy_publisher
from trusted_router.services.async_settle import Runtime

SECTION = RUNBOOK.split("\n## Requests that do not stream\n", 1)[1].split("\n## ", 1)[0]
TEXT = " ".join(SECTION.split())
PERCENT = "TR_FASTPATH_NOT_STREAMING_PERCENT"
ANSWERS = "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"
IMAGES = "TR_ASYNC_SETTLE_IMAGE_INPUT"
ON = {"TR_FASTPATH_SETTLE_MARK_PERCENT": "100", "TR_FASTPATH_EDGE_SETTLE_PERCENT": "100"}
NAMED = ("TR_READ_ONLY", "TR_FASTPATH_SETTLE_MARK_PERCENT", "TR_FASTPATH_EDGE_SETTLE_PERCENT", PERCENT, ANSWERS, IMAGES)
PARTS = (
    "**Before the first size**",
    "**Then the sizes**",
    "**A size is closed off**",
    "**Then images**",
    "**Then the answers**",
    "**To stop**",
    "**The releases do not go back.**",
)
# What production has once step 11 is done, which every setting here goes on top of.
LIVE = {
    "TR_FASTPATH_PILOT_ALL": "true",
    "TR_FASTPATH_FULL_RECORD": "true",
    "TR_FASTPATH_MARKED_SETTLES": "true",
    "TR_FASTPATH_SETTLE_FOLLOWUPS": "true",
    "TR_FASTPATH_EDGE_SETTLES": "true",
    **ON,
    PERCENT: "0",
    ANSWERS: "false",
}


def _part(heading: str) -> str:
    after = SECTION.split(heading, 1)[1]
    for later in PARTS[PARTS.index(heading) + 1:]:
        after = after.split(later, 1)[0]
    return " ".join(after.split())


def _items(heading: str) -> list[str]:
    """The numbered items of a part, from 1 on."""
    part = SECTION.split(heading, 1)[1].split("\n**", 1)[0]
    numbers, items = zip(*re.findall(r"^(\d+)\. +(.*?)(?=^\d+\. |\Z)", part, flags=re.M | re.S), strict=True)
    assert numbers == tuple(str(n) for n in range(1, len(numbers) + 1))
    return [" ".join(item.split()) for item in items]


def _told(text: str, name: str) -> list[str]:
    """Each value that a text gives a setting, however it says it: `NAME=value`,
    or its name and within a few words the value, both as code."""
    return re.findall(rf"\b{name}(?:=|`(?: [\w,()]+){{1,4}} `)\"?(\w+)\"?`?", text)


def _block(has: str) -> str:
    [found] = [b for b in re.findall(r"^ *```bash\n(.*?)^ *```$", SECTION, flags=re.M | re.S) if has in b]
    return str(found)


def _read_of(*names: str) -> list[str]:
    """The section's one command with these words, as a shell gives them to it."""
    [found] = _reads_of(SECTION, *names)
    return found


def _window_of(words: list[str], start: str = "--start", end: str = "--end") -> tuple[int, int]:
    return comparison_day.milliseconds(_value(words, start)), comparison_day.milliseconds(_value(words, end))


def _with(words: list[str], **flags: str | None) -> list[str]:
    """The command with other values for these flags; one that it has not is added, alone if it is None."""
    words = _apart(words)
    for name, value in flags.items():
        flag = f"--{name}"
        if flag in words:
            words[words.index(flag) + 1] = str(value)
        else:
            words += [flag] if value is None else [flag, value]
    return words


def _start_settings(monkeypatch: pytest.MonkeyPatch, **values: str) -> Settings:
    """A router's settings with these in its environment, as rollout.sh puts them there."""
    with monkeypatch.context() as patch:
        for name in list(os.environ):
            if name.upper().startswith("TR_"):
                patch.delenv(name)
        for name, value in {**LIVE, "TR_ASYNC_SETTLE_ENABLED": "true", "TR_ASYNC_SETTLE_PROTECTION": "true", **values}.items():
            patch.setenv(name, value)
        return Settings(_env_file=None, environment="test", storage_backend="spanner-clickhouse")  # type: ignore[call-arg]


def _published(settings: Settings) -> dict[str, Any]:
    """What the edge is told of step 17 by a router with these settings that can give tickets."""
    key = SimpleNamespace(aud="aud", iss="iss", kid="kid", public_key_b64url="key")
    runtime = Runtime(cast(Any, SimpleNamespace(trusted=key)), None, "us-central1", 1, journal_region="us-central1")
    assert edge_policy_publisher.ticket_authority(runtime)
    facts = edge_policy_publisher.settings_facts(
        settings, accepted=frozenset(), durable=True, internal=frozenset(), ticket_authority=True, typed_records=True, runtime=runtime)
    of_the_images = {name: said for name, said in facts["async_settle"].items() if name == "image_input"}
    return {name: facts[name] for name in ("fastpath_not_streaming_percent", "fastpath_edge_settle_not_streaming") if name in facts} | of_the_images


def _shown(tmp_path: Path, block: str, env: dict[str, str], **more: Any) -> dict[str, str]:
    """What a look prints of each place, whose revision it has to name."""
    done = _look_at_the_routers(tmp_path, _env_of(**env), block=block, **more)
    assert done.returncode == 0 and not done.stderr, done
    said = [line.split(" ", 2) for line in done.stdout.splitlines()]
    assert [(at, revision) for at, revision, _ in said] == list(SERVES.items())
    return {at: shown for at, _, shown in said}


@pytest.mark.parametrize(("env", "shown"), [
    ({**ON, PERCENT: "0", ANSWERS: "false"}, "[[], ['100'], ['100'], ['0'], ['false'], []]"),
    # The settle drain's, which copies the two marks' and has neither of the edge's.
    ({"TR_FASTPATH_SETTLE_MARK_PERCENT": "100", PERCENT: "0"}, "[[], ['100'], [], ['0'], [], []]"),
    # A revision of a release that does not have them names neither.
    (ON, "[[], ['100'], ['100'], [], [], []]"),
    ({**ON, "TR_READ_ONLY": "on", PERCENT.lower(): "10", ANSWERS: "true", IMAGES: "true"}, "[['on'], ['100'], ['100'], ['10'], ['true'], ['true']]"),
    # A router reads a name in any case, and takes one of the two.
    *(({name: "0", name.lower(): "7"}, str([["0", "7"] if one == name else [] for one in NAMED])) for name in NAMED),
])
def test_the_look_at_the_routers_shows_what_each_has(tmp_path: Path, env: dict[str, str], shown: str) -> None:
    assert _shown(tmp_path, _block(LOOK), env) == dict.fromkeys(SERVES, shown)


def test_the_look_before_the_first_size_is_as_the_text_has_it(tmp_path: Path) -> None:
    """Of the four routers and of the drain, each with its own settings."""
    drain = {"TR_FASTPATH_SETTLE_MARK_PERCENT": "100", PERCENT: "0"}
    shown = _shown(tmp_path, _block(LOOK), {**ON, PERCENT: "0", ANSWERS: "false"},
                   elsewhere={"trusted-router-settle-drain/us-central1": _env_of(**drain)})
    routers, [of_the_drain] = set(list(shown.values())[:4]), list(shown.values())[4:]
    [of_a_router] = routers
    fourth = _items("**Before the first size**")[3]
    # Once for the look, and once for the same after the older revisions have gone.
    assert _lines_in(fourth) == [of_a_router, of_the_drain] * 2
    # Images that were turned off again are as good, and the text says so.
    off = _shown(tmp_path, _block(LOOK), {**ON, PERCENT: "0", ANSWERS: "false", IMAGES: "false"})
    assert set(off.values()) == {of_a_router.removesuffix("[]]") + "['false']]"}
    assert {"['false']", "[]"} <= set(_places_in(fourth))


def _lines_in(text: str) -> list[str]:
    """The whole lines of the look that a text says it prints."""
    return re.findall(r"`(\[\[[^`]*\]\])`", text)


def _places_in(text: str) -> list[str]:
    """What a text says that one place of such a line may have."""
    return re.findall(r"`(\[(?:'\w+')?\])`", text)


def _sentence_of(text: str, *has: str) -> str:
    """The one sentence of a text with these words. Two that a colon or a
    semicolon joins are one, and so is one that a file's name has a dot in."""
    [found] = [one for one in re.split(r"(?<=[.)])\s+(?=[A-Z`])", " ".join(text.split())) if all(word in one for word in has)]
    return found


@pytest.mark.parametrize("name", NAMED)
@pytest.mark.parametrize("literal", [False, True])
def test_a_look_shows_a_setting_that_is_read_from_a_secret(tmp_path: Path, name: str, literal: bool) -> None:
    """Its value stands elsewhere. Shown as none, or as a literal alone that is
    there too, a size or an answer would be on unseen."""
    done = _look_at_the_routers(
        tmp_path, _env_of(name.lower(), **({name: "0"} if literal else {})), block=_block(LOOK))
    lines = done.stdout.splitlines()
    assert done.returncode == 0 and len(lines) == len(SERVES), done
    shown = f"[{'0'!r}, " if literal else "["
    assert all(shown + "{'secretKeyRef': {'name': 'one', 'key': 'latest'}}]" in line for line in lines), done


@pytest.mark.parametrize("name", [PERCENT, ANSWERS, IMAGES])
@pytest.mark.parametrize("at", SERVES)
def test_the_look_shows_the_one_place_that_is_not_as_the_others(tmp_path: Path, at: str, name: str) -> None:
    """One that is still on while the others have stopped is no stop."""
    shown = _shown(tmp_path, _block(LOOK), {name: "off"}, elsewhere={at: _env_of(**{name: "on"})})
    assert shown == {one: str([[said] if of == name else [] for of in NAMED]) for one in SERVES
                     for said in ("on" if one == at else "off",)}


@pytest.mark.parametrize("at", SERVES)
def test_the_look_fails_while_two_revisions_serve(tmp_path: Path, at: str) -> None:
    """One of the two may still have what the other has stopped."""
    done = _look_at_the_routers(tmp_path, _env_of(**ON), split=at, block=_block(LOOK))
    assert done.returncode != 0 and not any(line.startswith(f"{at} ") for line in done.stdout.splitlines())


def test_the_settle_drain_has_what_the_look_shows_of_it() -> None:
    """So a line of its own without the percent is of a release from before it,
    and images stay router-only."""
    spec = importlib.util.spec_from_file_location("settle_drain_config", ROOT / "scripts/deploy/settle_drain_config.py")
    assert spec and spec.loader
    drain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drain)
    of_it = {*drain.PINS, *drain.COPIED, *drain.OPTIONAL_COPIED_BOOLS, *drain.OPTIONAL_COPIED_MARKS}
    assert [name in of_it for name in NAMED] == [False, True, False, True, False, False]


@pytest.mark.parametrize("fails", ["run services describe", "run revisions describe", "--region=southamerica-east1"])
def test_the_look_at_the_routers_fails_when_a_read_does(tmp_path: Path, fails: str) -> None:
    assert _look_at_the_routers(tmp_path, _env_of(**ON), fails=fails, block=_block(LOOK)).returncode != 0


def test_a_release_that_reads_the_settings_is_told_by_its_source(tmp_path: Path) -> None:
    """The commit in place of HEAD, and not what is checked out, has all three members of the policy."""
    words = _read_of("git", "grep", "-l")
    where = "fastpath/internal/routingsnapshot/edgepolicy.go"
    assert words.count("HEAD") == 1
    whole = (ROOT / where).read_text(encoding="utf-8")
    live = subprocess.run(words, cwd=ROOT, capture_output=True, text=True, check=False)  # noqa: S603
    assert live.returncode == 0 and where in live.stdout, live

    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*argv: str) -> str:
        return subprocess.run(["git", *argv], cwd=tmp_path, env=env, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603, S607

    git("init", "-q")
    (tmp_path / where).parent.mkdir(parents=True)
    commits = {}
    members = ("fastpath_not_streaming_percent", "fastpath_edge_settle_not_streaming", "image_input")
    texts = {None: whole} | {
        without: "".join(line for line in whole.splitlines(keepends=True) if without not in line) for without in (*members, "json:")
    } | {f"{member}s": whole.replace(f'json:"{member}', f'json:"{member}s') for member in members}
    for without, text in texts.items():
        assert without is None or text != whole
        (tmp_path / where).write_text(text, encoding="utf-8")
        # Another file that has all of them is no reader, wherever it is.
        for folder in (tmp_path, *(tmp_path / where).parents[:3]):
            (folder / "notes.go").write_text(whole, encoding="utf-8")
        git("add", "-A")
        git("-c", "user.name=one", "-c", "user.email=one@example.com", "commit", "-q", "-m", "one")
        commits[without] = git("rev-parse", "HEAD")
    for without, commit in commits.items():
        done = subprocess.run(  # noqa: S603
            [commit if word == "HEAD" else word for word in words], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
        assert (done.returncode, where in done.stdout) == ((0, True) if without is None else (1, False)), (without, done)


def _a_window(
    tmp_path: Path, words: list[str], *, each: dict[str, int], streams: dict[str, int], held: int,
) -> None:
    """Of each of two nodes, `each` ends of settles that do not stream beside the streams' own."""
    start, end = _window_of(words)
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
    words = _read_of("scripts/fastpath/comparison_day.py", "--not-streaming", what)
    start, end = _window_of(words)
    assert end - start >= comparison_day.WINDOW_MS
    held = 300 + (each["same"] - held_short if what == "answered" else 0)
    _a_window(tmp_path, words, each=each, streams={"answered": 9000, "same": 300}, held=held)
    done = _run_in(tmp_path, words)
    found: dict[str, Any] = json.loads(done.stdout)
    assert done.returncode == code, found
    assert found["served"] == 2 * each["same" if what == "compared" else "answered"]
    for name in ("served", "held_back_compared", "not_streaming_ends", "ends"):
        assert f"`{name}`" in SECTION and name in found
    if held_short:
        assert "compared_beside_the_hundredth" in found["wrong"] and "`compared_beside_the_hundredth`" in SECTION
    if what == "compared" and "answered" in each:
        assert "not_streaming.answered" in found["wrong"] and "`not_streaming.answered`" in SECTION
    assert (tmp_path / "apart.txt").exists()


def _run_in(folder: Path, words: list[str]) -> subprocess.CompletedProcess[str]:
    """A command of this repository's, whose files are in `folder`."""
    assert words[0] == "python3" and words[1].startswith("scripts/fastpath/")
    return subprocess.run(  # noqa: S603
        [sys.executable, str(ROOT / words[1]), *words[2:]], cwd=folder, capture_output=True, text=True, check=False)


def test_the_tenth_command_accepts_a_hundred_after_a_day(tmp_path: Path) -> None:
    """With --tenth after a full day, 100 compared non-streaming settles pass and 99 fail; without it none of either."""
    words = _read_of("--not-streaming", "compared")
    start, _ = _window_of(words)
    day = {"end": _iso(start + comparison_day.DAY_MS)}
    for each_same, tenth, code in ((50, True, 0), (49, True, 1), (50, False, 1)):
        asked = _with(words, **day, **({"tenth": None} if tenth else {}))
        _a_window(tmp_path, asked, each={"same": each_same}, streams={"answered": 9000, "same": 300}, held=300)
        done = _run_in(tmp_path, asked)
        found: dict[str, Any] = json.loads(done.stdout)
        assert (done.returncode, found["served"], found["served_least"]) == (code, 2 * each_same, 100 if tenth else 1000), found
    # A shorter one is no tenth.
    short = _with(words, end=_iso(start + comparison_day.DAY_MS - MINUTE), tenth=None)
    assert _run_in(tmp_path, short).returncode == 2


def test_the_hundredth_is_read_by_the_command_as_it_is_written(tmp_path: Path) -> None:
    words = _read_of("held-back")
    start, end = _window_of(words, "--from", "--to")
    assert (start, end) == _window_of(_read_of("--not-streaming", "compared"))
    hour = _iso(end - 60 * MINUTE)[:13]

    def read(*said: tuple[int, dict[str, int]], short: str = "0") -> tuple[int, dict[str, Any]]:
        (tmp_path / "held.txt").write_text("".join(
            f"INFO trusted_router.services.shape_counts metric=settle_held_back process={'ab' * 8} last=0 at_ms={at} "
            f"totals={json.dumps(totals, separators=(',', ':'))}\n" for at, totals in said), encoding="utf-8")
        done = _run_in(tmp_path, _with(words, short=short))
        return done.returncode, json.loads(done.stdout)

    quiet = [(at, {}) for at in range(start + 5 * MINUTE, end - MINUTE, 5 * MINUTE)]
    for step_8, step_17, short, code in ((50, 9, "0", 1), (1, 10, "0", 0), (50, 11, "2", 1), (1, 12, "2", 0)):
        totals = {f"step=17 admitted={hour}": step_17, f"step=8 admitted={hour}": step_8}
        assert _value(words, "--short") == "0"
        got, found = read(*quiet, (end - MINUTE, totals), short=short)
        assert (got, found["compared_at_least"]) == (code, step_17 - int(short)), found
    # A router that says nothing for long fails the read, by the words that the text has for it.
    enough = (end - MINUTE, {f"step=17 admitted={hour}": 10})
    fourth = _items("**A size is closed off**")[3]
    marking = " ".join(RUNBOOK.split("\n## Marking settles\n", 1)[1].split("\n### Closing off", 1)[0].split())
    for silent, why in (([(start + 5 * MINUTE, {}), enough], "says nothing from"), ([enough], "no process reports from")):
        got, found = read(*silent)
        assert got == 1 and any(why in fault for fault in found["faults"]), found
        assert f"`{why}`" in fourth and f"`{why}`" in marking


def test_each_setting_is_told_with_its_file_in_the_order_of_the_design(monkeypatch: pytest.MonkeyPatch) -> None:
    """The percent, then images, then the answers; and each part turns on its own
    alone, on top of what is on by then, as settings that a router starts with
    and that tell the edge what the part says."""
    positions = [SECTION.index(heading) for heading in PARTS]
    assert positions == sorted(positions)
    intro = " ".join(SECTION.split(PARTS[0], 1)[0].split())
    lists, rollout = (ROOT / "scripts/deploy" / name for name in ("fastpath_lists.sh", "rollout.sh"))
    told = re.findall(r"\d\. `(TR_\w+)`(.*?)(?=\d\. `TR_|\Z)", intro)
    assert [(name, [f"`scripts/deploy/{file.name}`" in text for file in (lists, rollout)]) for name, text in told] == [
        (PERCENT, [True, False]), (IMAGES, [False, True]), (ANSWERS, [False, True])]
    assert re.search(rf'^{PERCENT}="\d+"', lists.read_text(encoding="utf-8"), re.M)

    # Before the first size nothing of it is published; then each percent is, and no more.
    assert _published(_start_settings(monkeypatch)) == {}
    sizes = re.findall(r"\(`(\d+)`\)", _part("**Then the sizes**").split(f"`{PERCENT}`", 1)[0])
    assert sizes == ["10", "100", "50"]
    for size in sizes:
        assert _published(_start_settings(monkeypatch, **{PERCENT: size})) == {"fastpath_not_streaming_percent": int(size)}

    # Images, with every workspace marked. The reader of rollout.sh finds the line that the
    # text adds, which goes where the text says; it is there already once this was done.
    images = _part("**Then images**")
    assert _told(images.split("```", 1)[0], PERCENT) == ["100"]
    [line] = re.findall(r"^```text\n(.*?)^```$", SECTION, flags=re.M | re.S)
    deployed = "".join(one for one in rollout.read_text(encoding="utf-8").splitlines(keepends=True) if IMAGES not in one)
    beside = '"TR_ASYNC_SETTLE_DECIDE_ROUTE=true"'
    assert f"`{beside}`" in images and deployed.count(beside) == 1
    added = dict(env_vars_of(deployed.replace(beside, f"{beside}\n{line}")))
    assert added == {**dict(env_vars_of(deployed)), IMAGES: "true"}
    marked = {PERCENT: "100", IMAGES: added[IMAGES]}
    assert _published(_start_settings(monkeypatch, **marked)) == {"fastpath_not_streaming_percent": 100, "image_input": True}

    # And the answers, on top of both.
    answers = _part("**Then the answers**")
    assert _told(answers, ANSWERS) == ["true"] and "`scripts/deploy/rollout.sh`" in answers and "`tests/test_fastpath_lists.py`" in answers
    assert _published(_start_settings(monkeypatch, **marked, **{ANSWERS: "true"})) == {
        "fastpath_not_streaming_percent": 100, "image_input": True, "fastpath_edge_settle_not_streaming": True}


ALL_ON = {PERCENT: "100", IMAGES: "true", ANSWERS: "true"}


def _stops() -> dict[str, str]:
    said = dict(re.findall(r"- \*\*([\w-]+) stop\*\*(.*?)(?=- \*\*|\Z)", _part("**To stop**")))
    assert list(said) == ["Answers-only", "Full"]
    return {**said, "Images": _part("**Then images**").split("To turn images back off", 1)[1]}


STOPS = {
    "Images": {IMAGES: "false"},
    "Answers-only": {PERCENT: "100", ANSWERS: "false"},
    "Full": {PERCENT: "0", IMAGES: "false", ANSWERS: "false"},
}


def _lines_of(tmp_path: Path, settings: dict[str, str]) -> list[str]:
    """What the look prints of a router and of the settle drain that have these."""
    drain = _env_of(**{name: settings[name] for name in ("TR_FASTPATH_SETTLE_MARK_PERCENT", PERCENT)})
    shown = _shown(tmp_path, _block(LOOK), settings, elsewhere={"trusted-router-settle-drain/us-central1": drain})
    [of_a_router] = set(list(shown.values())[:4])
    return [of_a_router, *list(shown.values())[4:]]


def _ci_refuses(settings: dict[str, str]) -> list[str]:
    """What CI says of a deploy with these, of whose nodes each reads every member."""
    rollout = "".join(f'  "{name}={settings[name]}"\n' for name in (ANSWERS, IMAGES) if name in settings)
    return _wrong(f"ENV_VARS=(\n{rollout})\n", f'{PERCENT}="{settings[PERCENT]}"\n',
                  (ROOT / "fastpath/internal/routingsnapshot/edgepolicy.go").read_text(encoding="utf-8"))


@pytest.mark.parametrize(("which", "left"), [
    ("Images", {"fastpath_not_streaming_percent": 100, "fastpath_edge_settle_not_streaming": True}),
    ("Answers-only", {"fastpath_not_streaming_percent": 100, "image_input": True}),
    ("Full", {}),
])
def test_a_stop_as_it_is_written_is_seen_by_the_looks_and_by_the_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str, left: dict[str, Any],
) -> None:
    """Its settings are taken from its text, put on routers that have all three
    on, and read back by the looks, whose words the text has."""
    text, values = _stops()[which], STOPS[which]
    told = {name: _told(text, name) for name in ALL_ON}
    assert {name: said[0] for name, said in told.items() if said} == values
    assert all(len(set(said)) <= 1 for said in told.values()), told
    settings = {**LIVE, **ALL_ON, **values}
    assert _published(_start_settings(monkeypatch, **settings)) == left and not _ci_refuses(settings)

    # Its line may be taken out as well, which is the same to a router.
    without = {name: value for name, value in settings.items() if name != IMAGES}
    if which == "Images":
        # Of the sixth place alone, for the answers may be on or off by then.
        assert set(_places_in(_sentence_of(text, "sixth"))) == {"['false']", "[]"}
        assert not _lines_in(text)
    else:
        assert _lines_in(text) == _lines_of(tmp_path, settings)
        assert "`scripts/deploy/rollout.sh`" in text and "`tests/test_fastpath_lists.py`" in text
    if IMAGES in values:
        assert _published(_start_settings(monkeypatch, **without)) == left and not _ci_refuses(without)
        assert _lines_of(tmp_path, without)[0] == _lines_of(tmp_path, settings)[0].removesuffix("['false']]") + "[]]"
        assert "[]" in _places_in(_sentence_of(text, "sixth"))
    if which == "Answers-only":
        # Images are as they were, which may be off, by a line or by none.
        assert set(_places_in(_sentence_of(text, "sixth"))) == {"['false']", "[]"}
        for off in ({**settings, IMAGES: "false"}, without):
            assert _lines_of(tmp_path, off)[0].endswith(f"['false'], {'[]' if off is without else str(['false'])}]")
            assert _published(_start_settings(monkeypatch, **off)) == {"fastpath_not_streaming_percent": 100}
    if which == "Full":
        assert "`scripts/deploy/fastpath_lists.sh`" in text


def test_the_full_stop_is_one_deploy_from_whatever_was_stopped_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """All three settings are in one change, so that no deploy has images on
    with the marks off, which CI refuses; and it ends the same after each other
    stop, step 11's among them, whose own setting it leaves off."""
    text = _stops()["Full"]
    change, after = text.split("Deploy every region.", 1)
    assert "one change" in change and all(name in change and name not in after for name in ALL_ON)
    assert not re.search(r"\bdeploy (?:every|each|all)", change)
    assert _ci_refuses({**ALL_ON, PERCENT: "0", ANSWERS: "false"}) == ["some workspace is not marked"]

    step_11 = {"TR_FASTPATH_EDGE_SETTLE_PERCENT": "0", ANSWERS: "false"}
    whole = _lines_in(text)[0]
    [third] = _places_in(_sentence_of(text, "third"))
    for before in ({}, STOPS["Images"], STOPS["Answers-only"], step_11, {**step_11, **STOPS["Images"]}):
        settings = {**LIVE, **ALL_ON, **before}
        _start_settings(monkeypatch, **settings)
        assert not _ci_refuses(settings), before
        settings |= STOPS["Full"]
        assert _published(_start_settings(monkeypatch, **settings)) == {} and not _ci_refuses(settings), before
        shown = whole
        if "TR_FASTPATH_EDGE_SETTLE_PERCENT" in before:
            head, marks, _, rest = whole.split(", ", 3)
            shown = ", ".join([head, marks, third, rest])
        assert _lines_of(tmp_path, settings) == [shown, _lines_in(text)[1]], before


def test_the_older_steps_stops_name_what_a_router_would_not_start_with(monkeypatch: pytest.MonkeyPatch) -> None:
    """Steps 8 and 11 are stopped with these settings off, and each says so."""
    with pytest.raises(ValueError, match="requires fastpath_settle_mark_percent of 100"):
        _start_settings(monkeypatch, **{PERCENT: "100", "TR_FASTPATH_SETTLE_MARK_PERCENT": "0", "TR_FASTPATH_EDGE_SETTLE_PERCENT": "0"})
    with pytest.raises(ValueError, match="fastpath_edge_settle_percent of 100"):
        _start_settings(monkeypatch, **{PERCENT: "100", ANSWERS: "true", "TR_FASTPATH_EDGE_SETTLE_PERCENT": "0"})
    marks = " ".join(RUNBOOK.split("\n### Stopping, and going back\n", 1)[1].split("\n1. ", 1)[0].split())
    settles = " ".join(RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0].split("**To stop**", 1)[1].split())
    # With all three on, each says what goes off with it, a router starts with that,
    # and the edge is told of nothing that needs what was stopped.
    stopped = {name: _told(marks, name) for name in ALL_ON}
    assert stopped == {PERCENT: ["0"], IMAGES: ["false"], ANSWERS: ["false"]}
    assert _published(_start_settings(monkeypatch, **{
        **ALL_ON, "TR_FASTPATH_SETTLE_MARK_PERCENT": "0", **{name: said for name, [said] in stopped.items()}})) == {}
    assert _told(settles, "TR_FASTPATH_EDGE_SETTLE_PERCENT") == ["0"]
    there = _sentence_of(settles, f"`{ANSWERS}`")
    on, answers = re.findall(r"`(true|false)`", there)
    assert (on, answers) == ("true", "false") and "same change" in there
    assert _published(_start_settings(monkeypatch, **{**ALL_ON, "TR_FASTPATH_EDGE_SETTLE_PERCENT": "0", ANSWERS: answers})) == {
        "fastpath_not_streaming_percent": 100, "image_input": True}


def test_the_older_revisions_have_gone_by_the_same_look_twice() -> None:
    """Step 4 runs the gate of "Stopping, and going back" between two of its own
    looks, and the gate's own files and program are there under those names."""
    fourth = _items("**Before the first size**")[3]
    names = ["`serving.txt`", "`DEPLOYED`", "`instances_left.py`", "`serving-after.txt`", "`cmp serving.txt serving-after.txt`"]
    places = [fourth.index(name) for name in names]
    assert places == sorted(places)
    back = RUNBOOK.split("\n### Stopping, and going back\n", 1)[1].split("\n## ", 1)[0]
    [sixth] = re.findall(r"^6\. (.*?)(?=^\d+\. |\Z)", back, flags=re.M | re.S)
    for name in ("serving.txt", "DEPLOYED", "instances_left.py", "instance_count", "serving-after.txt"):
        assert name in sixth, name
    assert "TR_FASTPATH_MARKED_SETTLES" not in fourth


def test_what_the_section_points_to_is_there() -> None:
    for name, of in ((PERCENT, "scripts/deploy/fastpath_lists.sh"), (ANSWERS, "scripts/deploy/rollout.sh"),
                     (ANSWERS, "tests/test_fastpath_lists.py")):
        assert f"`{of}`" in SECTION and name in (ROOT / of).read_text(encoding="utf-8")
    for heading in ("## Marking settles", "## Answering settles", "## Taking a pinned release",
                    "## Raising the settle route weight", "### Closing off a day, or a size", "### Stopping, and going back"):
        assert f"\n{heading}\n" in RUNBOOK and f'"{heading.lstrip("# ")}"' in TEXT
    marking = RUNBOOK.split("\n## Marking settles\n", 1)[1].split("\n## ", 1)[0]
    for bold in ("**A size has its numbers**", "**While any row is marked**"):
        assert f"\n{bold}" in marking and f'"{bold.strip("*")}"' in TEXT
    design = (ROOT / "docs" / "design" / "fast-admission-not-streaming.md").read_text(encoding="utf-8")
    for heading in ("5. Order", "7. The way back"):
        assert f"\n## {heading}\n" in design and f"section {heading[0]} of the design" in TEXT
    # What a tenth with too few is, wherever a part of the close-off depends on it.
    terminals = (ROOT / "docs" / "design" / "fast-admission-terminals.md").read_text(encoding="utf-8")
    assert "\n#### The standing comparison\n" in terminals.split("\n### 8.1 ", 1)[1].split("\n## ", 1)[0].split("\n### ", 1)[0]
    close = _items("**A size is closed off**")
    for text in (_part("**Then the sizes**"), close[1]):
        assert "`--tenth`" in text and "section 8.1" in text and "`docs/design/fast-admission-terminals.md`" in text
    assert "`--tenth`" in close[2]
    # The nodes' own line for a policy that has come, with the time that it is of.
    poll = "fastpath edge policy: poll status=200 outcome=installed"
    assert f"`{poll}`" in _part("**Then images**") and "`issued_at`" in _part("**Then images**")
    [written] = [line for line in (ROOT / "fastpath/internal/edge/policy.go").read_text(encoding="utf-8").splitlines() if poll in line]
    assert "issued_at=%d" in written


def _floor_of(text: str) -> tuple[str | None, set[str]]:
    """The percent above which a text's floor holds, and what it is a floor of."""
    above = re.search(rf"`{PERCENT}` has been above `(\d+)`", text)
    return above and above[1], {part for part in ("router", "node", "drain") if re.search(rf"\b{part}s?\b", text)}


def test_the_older_ways_back_have_this_steps_release_floors() -> None:
    """A row of this step's outlives the setting, and an older step's stop leaves
    this one's settings on, so each older way back that ends with an older release
    points here."""
    heartbeats = RUNBOOK.split("\n### Stopping heartbeat marks, and going back\n", 1)[1].split("\n## ", 1)[0]
    route = RUNBOOK.split("\n### 6. The way back\n", 1)[1].split("\n### ", 1)[0].split("\n## ", 1)[0]
    settles = RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0].split("**To stop**", 1)[1]
    [sixth] = re.findall(r"^6\. (.*?)(?=^\d+\. |\Z)", heartbeats, flags=re.M | re.S)
    for text in (sixth, route, settles):
        there = _sentence_of(text, '"The releases do not go back" in "Requests that do not stream"')
        assert _floor_of(there) == ("0", {"router", "node", "drain"}), there
        # The second floor has a stop of its own, which a reader of these has not made.
        assert "second" in there and "stop of its own first" in there, there
    # And before the release is pinned, for whoever reads no further.
    route = " ".join(route.split())
    assert route.index("The releases do not go back") < route.index('("Pinning a release")')


def test_a_release_goes_back_only_by_what_its_source_reads(tmp_path: Path) -> None:
    """The first floor is its command, run here as it is written: a release that
    reads this step's rows in both languages, and no other. The second is the
    command of the first size, for whatever a stop leaves the edge told of."""
    first, second = _items("**The releases do not go back.**")
    # What each is of, and when, stands before its colon. The first has no end.
    of, _ = first.split(":", 1)
    assert _floor_of(of) == ("0", {"router", "node", "drain"})
    assert not re.search(r"\b(?:until|while|hours?|days?|weeks?|months?)\b", of), of
    of, asks = second.split(":", 1)
    assert _floor_of(of) == (None, {"node"}) and re.search(r"\b(?:any|one)\b[^,]* three settings\b", of), of
    assert '3 of "Before the first size"' in asks
    # An older release is pinned after the stop, and after every node has the policy of it.
    places = [asks.index(one) for one in ("full stop", "`outcome=installed`", '"Pinning a release"')]
    assert places == sorted(places) and [asks.count(one) for one in ("full stop", "`outcome=installed`", '"Pinning a release"')] == [1, 1, 1]
    assert _items("**Before the first size**")[2].count("git grep") == 1
    command = _block("leased_not_streaming")
    files = ("src/trusted_router/stage_d.py", "fastpath/internal/gwauth/stage_d.go")
    whole = {name: (ROOT / name).read_text(encoding="utf-8") for name in files}

    def reads(folder: Path, commit: str) -> bool:
        assert command.count(" HEAD ") == 2
        done = subprocess.run(  # noqa: S603
            ["bash", "-c", command.replace(" HEAD ", f" {commit} ")], cwd=folder, env=env, capture_output=True, text=True, check=False)  # noqa: S607
        assert not done.stderr, done
        return done.returncode == 0

    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    assert reads(ROOT, "HEAD")

    def git(*argv: str) -> str:
        return subprocess.run(["git", *argv], cwd=tmp_path, env=env, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603, S607

    git("init", "-q")
    commits = {}
    for older in ((), *((name,) for name in files), files, *(("longer", name) for name in files)):
        # One of a longer name is another reason.
        other = "leased_not_streaming_yet" if "longer" in older else "x"
        for name, text in whole.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text.replace("leased_not_streaming", other) if name in older else text, encoding="utf-8")
        (tmp_path / "notes.md").write_text(f"leased_not_streaming {older}", encoding="utf-8")
        git("add", "-A")
        git("-c", "user.name=one", "-c", "user.email=one@example.com", "commit", "-q", "-m", "one")
        commits[older] = git("rev-parse", "HEAD")
    assert {older: reads(tmp_path, commit) for older, commit in commits.items()} == {older: not older for older in commits}


def test_a_stop_of_step_11_leaves_the_edge_told_of_this_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """Which is why the second floor has a stop of its own first."""
    stopped = {**ALL_ON, "TR_FASTPATH_EDGE_SETTLE_PERCENT": "0", ANSWERS: "false"}
    assert _published(_start_settings(monkeypatch, **stopped)) == {"fastpath_not_streaming_percent": 100, "image_input": True}


def test_no_workspace_is_named_in_the_section() -> None:
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", SECTION)
