"""Step 17's section of docs/runbooks/fastpath-deploy.md, "Requests that do not
stream": its commands are run here as they are written, over lines of the shapes
that the nodes and the routers have, and its settings, readbacks and step order
are parsed from its own text."""

from __future__ import annotations

import ast
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from markdown_it import MarkdownIt

from tests.test_edge_policy_new_members import _wrong
from tests.test_fastpath_answering_settles_runbook import (
    BASH,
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
from tests.test_fastpath_close_off import _at, _window, _z
from tests.test_fastpath_lists import env_vars_of
from tests.test_fastpath_p1 import _source_at
from tests.test_settle_drain_deploy import router_revision, worker_plan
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


def _first_floor() -> tuple[str, str]:
    """The section without the block of the last part's first item, and that block as
    the page shows it, which is what an operator copies."""
    lines = SECTION.splitlines(keepends=True)
    last = SECTION.split(PARTS[-1], 1)[0].count("\n")
    tokens = [(token, *token.map) for token in MarkdownIt("commonmark").parse(SECTION) if token.map]
    # The numbered items of the page's own list, and not of one within an item.
    [(first, end)] = [(start, end) for token, start, end in tokens if start > last
                      and token.type == "list_item_open" and token.level == 1 and token.info == "1"]
    [found] = [("".join(lines[:start] + lines[stop:]), token.content) for token, start, stop in tokens
               if token.type == "fence" and token.info.strip() == "bash" and first <= start < end]
    return found


def _read_of(*names: str) -> list[str]:
    """The section's one command with these words, as a shell gives them to it. The
    first floor has a test of its own, which runs it."""
    [found] = _reads_of(_first_floor()[0], *names)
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
    """What the edge is told of step 17, and whose settles of step 11's it answers, by a
    router with these settings that can give tickets."""
    key = SimpleNamespace(aud="aud", iss="iss", kid="kid", public_key_b64url="key")
    runtime = Runtime(cast(Any, SimpleNamespace(trusted=key)), None, "us-central1", 1, journal_region="us-central1")
    assert edge_policy_publisher.ticket_authority(runtime)
    facts = edge_policy_publisher.settings_facts(
        settings, accepted=frozenset(), durable=True, internal=frozenset(), ticket_authority=True, typed_records=True, runtime=runtime)
    of_the_images = {name: said for name, said in facts["async_settle"].items() if name == "image_input"}
    of_step_11 = {name: said for name, said in facts["fastpath_edge_settles"].items() if name.startswith("answer_")}
    of_step_17 = {name: facts[name] for name in ("fastpath_not_streaming_percent", "fastpath_edge_settle_not_streaming") if name in facts}
    return of_step_11 | of_step_17 | of_the_images


# What the edge is told while step 11's answers are on for all.
STREAMS = {"answer_percent": 100}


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
    of_a_router, of_the_drain = _lines_of(tmp_path, LIVE)
    # Images that were turned off again are as good.
    images_off, same = _lines_of(tmp_path, {**LIVE, IMAGES: "false"})
    assert same == of_the_drain and images_off == of_a_router.removesuffix("[]]") + "['false']]"
    # The text has these lines and no other, nor a place of one by itself.
    fourth = _items("**Before the first size**")[3]
    assert _lines_in(fourth) == [of_a_router, images_off, of_the_drain] and not _places_in(fourth)


def _lines_in(text: str) -> list[str]:
    """The whole lines of the look that a text says it prints."""
    return re.findall(r"`(\[\[[^`]*\]\])`", text)


def _places_in(text: str) -> list[str]:
    """What a text says that one place of such a line may have."""
    return re.findall(r"`(\[(?:'\w+')?\])`", text)


def _table(heading: str, section: str = SECTION) -> dict[str, dict[str, str]]:
    """A part's one table, or a list item's: what each row has under each column's name, by its first cell."""
    part = re.split(r"\n(?:- )?\*\*", section.split(heading, 1)[1], maxsplit=1)[0]
    head, under, *rows = [[" ".join(cell.split()) for cell in line.strip().strip("|").split("|")]
                          for line in part.splitlines() if line.lstrip().startswith("|")]
    assert all(re.fullmatch(":?-+:?", cell) for cell in under) and all(len(row) == len(head) for row in (under, *rows))
    found = {row[0]: dict(zip(head[1:], row[1:], strict=True)) for row in rows}
    assert len(found) == len(rows)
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


def test_the_settle_drain_has_what_the_look_shows_of_it(tmp_path: Path) -> None:
    """The two marks' percents, each with a value where the router has none: so a
    line of its own without the percent is of a release from before it. Images
    and the edge's answers stay the routers'."""
    assert _lines_of(tmp_path, {})[1] == "[[], ['0'], [], ['0'], [], []]"
    every = dict.fromkeys(NAMED[1:4], "7") | {"TR_READ_ONLY": "true", ANSWERS: "true", IMAGES: "true"}
    assert _lines_of(tmp_path, every)[1] == "[[], ['7'], [], ['7'], [], []]"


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
    """Of each of two nodes, `each` ends of settles that do not stream beside the
    streams' own, and `held` of the former's comparisons of its hundredth."""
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
    if held:
        after_ns["held_back.same"] = held
    after_held = {"same": held + streams["same"] + base_held["same"]}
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
    held = each["same"] - held_short if what == "answered" else 0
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
        _a_window(tmp_path, asked, each={"same": each_same}, streams={"answered": 9000, "same": 300}, held=0)
        done = _run_in(tmp_path, asked)
        found: dict[str, Any] = json.loads(done.stdout)
        assert (done.returncode, found["served"], found["served_least"]) == (code, 2 * each_same, 100 if tenth else 1000), found
    # A shorter one is no tenth.
    short = _with(words, end=_iso(start + comparison_day.DAY_MS - MINUTE), tenth=None)
    assert _run_in(tmp_path, short).returncode == 2


QUIET = "**A tenth that gets next to none**"
FEW_TICKETS = "**A quarter with few tickets.**"


def _routers_said(folder: Path, first: int, until: int, **held: int) -> None:
    """A router's lines every five minutes, and at the end what it held back of the hundredth of `step_17` or `step_15`."""
    hour = _iso(until - 60 * MINUTE)[:13]
    totals = {f"{step.replace('_', '=')} admitted={hour}": n for step, n in held.items()}
    said = [*((at, {}) for at in range(first, until - MINUTE, 5 * MINUTE)), (until - MINUTE, totals)]
    (folder / "held.txt").write_text("".join(
        f"INFO trusted_router.services.shape_counts metric=settle_held_back process={'ab' * 8} last=0 at_ms={at} "
        f"totals={json.dumps(counts, separators=(',', ':'))}\n" for at, counts in said), encoding="utf-8")


def _flags_of(step: int) -> dict[str, str]:
    """By the command of a gate: the flag that step 17's section gives it, and the one to give it for this step."""
    table = _table("**Gate commands.**", RUNBOOK.split("\n## Claude-style requests (/v1/messages)\n", 1)[1].split("\n## ", 1)[0])
    commands = {"comparison_day.py --of settle --size": ("--not-streaming", "compared"), "close_off.py held-back": ("held-back",)}
    assert set(table) == {f"`{command}`" for command in commands}
    for command, names in commands.items():
        assert command.split()[0] in _read_of(*names)[1] and table[f"`{command}`"]["For step 17"].strip("`") in _apart(_read_of(*names))
    return {command.split()[0]: table[f"`{command}`"][f"For step {step}"].strip("`") for command in commands}


@pytest.mark.parametrize("step", [15, 17])
def test_the_windows_of_a_quarter_are_read_by_the_commands_with_what_is_written(tmp_path: Path, step: int) -> None:
    """The tenth got none of the step's: with what its row says the two commands pass it. The
    quarter's row asks a size's numbers, less what Python sent short. Each command takes
    the flag that the step's own section has for it."""
    close, flags, rows = _items("**A size is closed off**"), _flags_of(step), _table(QUIET)
    assert "comparison_day.py" in close[2 - 1] and "close_off.py held-back" in close[4 - 1]
    read, hundredth = ([flag if word == "--not-streaming" else word for word in _apart(_read_of(*names))]
                       for flag, names in ((flags["comparison_day.py"], ("--not-streaming", "compared")), (flags["close_off.py"], ("held-back",))))
    start, _ = _window_of(read)
    until = start + comparison_day.DAY_MS
    read, hundredth = _with(read, end=_iso(until)), _with(hundredth, to=_iso(until))
    member = "messages" if step == 15 else "not_streaming"

    def window(compared: int) -> None:
        _a_window(tmp_path, read, each={"same": compared // 2}, streams={"answered": 9000, "same": 300}, held=0)
        lines = (tmp_path / "settles.log").read_text(encoding="utf-8")
        (tmp_path / "settles.log").write_text(lines.replace(" not_streaming=", f" {member}="), encoding="utf-8")

    def codes(window: str, python_short: int) -> tuple[int, int]:
        row = rows[window]
        of_2, of_4 = (_apart(shlex.split(row[f"{n}'s command also takes"].strip("`"))) for n in (2, 4))
        short = {"`0`": "0", "`python_short`": str(python_short)}[row["4's `--short`"]]
        size, held = _run_in(tmp_path, [*read, *of_2]), _run_in(tmp_path, [*_with(hundredth, short=short), *of_4])
        # Each flag once: of one that is given twice, which counts is not to be read off the page.
        assert "--short" not in of_4 and "--need" not in hundredth
        assert json.loads(size.stdout)[member] == "compared" and json.loads(held.stdout)["of"] == f"step={step}"
        return size.returncode, held.returncode

    # None of the step's, and two others that Python sent short.
    window(0)
    _routers_said(tmp_path, start + 5 * MINUTE, until)
    assert codes("tenth", 2) == (0, 0) and codes("quarter", 2) == (1, 1)
    # A hundred, which a tenth with too few is closed off with after a day: too many for the one, too few for the other.
    window(100)
    assert _run_in(tmp_path, [*read, "--tenth"]).returncode == 0
    assert codes("tenth", 0)[0] == codes("quarter", 0)[0] == 1
    # A size's own numbers: a thousand, and ten of the hundredth when two may be of those sent short.
    window(1000)
    for held, code in ((12, 0), (11, 1)):
        _routers_said(tmp_path, start + 5 * MINUTE, until, **{f"step_{step}": held})
        assert codes("quarter", 2) == (0, code)
    # A router that says nothing for long still fails the tenth's.
    _routers_said(tmp_path, start + 60 * MINUTE, until)
    assert codes("tenth", 0)[1] == 1


@pytest.mark.parametrize("step", [15, 17])
def test_a_quarter_with_few_tickets_is_read_by_the_commands_with_what_is_written(tmp_path: Path, step: int) -> None:
    """With what its row says a quarter counts without its thousand, and not without the ten of
    its hundredth. All after it has a row of its own, by which it is any size."""
    flags, rows = _flags_of(step), _table(FEW_TICKETS)
    assert list(rows) == ["quarter with few tickets", "all after it"]
    text = SECTION.split(FEW_TICKETS, 1)[1].split("\n**", 1)[0]
    assert re.findall(r"\ball \(`(\d+)`\) comes next\b", " ".join(text.split())) == ["100"]
    every = [str(n) for n in range(1, len(_items("**A size is closed off**")) + 1)]
    assert [re.findall(r"\d+", row["Items"]) for row in rows.values()] == [every, every]
    read, hundredth = ([flag if word == "--not-streaming" else word for word in _apart(_read_of(*names))]
                       for flag, names in ((flags["comparison_day.py"], ("--not-streaming", "compared")), (flags["close_off.py"], ("held-back",))))
    start, end = _window_of(read)
    member = "messages" if step == 15 else "not_streaming"

    def codes(window: str, compared: int, held: int, **streams: int) -> tuple[int, int, dict[str, Any]]:
        row = rows[window]
        of_2, of_4 = (_apart(shlex.split(row[f"{n}'s command also takes"].strip("`"))) for n in (2, 4))
        assert row["4's `--short`"] == "`python_short`" and "--short" not in of_4 and "--need" not in hundredth
        _a_window(tmp_path, read, each={"same": compared // 2}, streams={"answered": 9000, "same": 300, **streams}, held=0)
        lines = (tmp_path / "settles.log").read_text(encoding="utf-8")
        (tmp_path / "settles.log").write_text(lines.replace(" not_streaming=", f" {member}="), encoding="utf-8")
        _routers_said(tmp_path, start + 5 * MINUTE, end, **{f"step_{step}": held})
        size, ten = _run_in(tmp_path, [*read, *of_2]), _run_in(tmp_path, [*_with(hundredth, short="2"), *of_4])
        return size.returncode, ten.returncode, json.loads(size.stdout)

    quarter, every_one = rows
    # Of twelve of the hundredth two may be of those that Python sent short.
    for window, compared, held, expected in (
        (quarter, 8, 12, (0, 0)), (quarter, 0, 12, (0, 0)), (quarter, 8, 11, (0, 1)),
        (every_one, 8, 12, (1, 0)), (every_one, 998, 12, (1, 0)), (every_one, 1000, 12, (0, 0)), (every_one, 1000, 11, (0, 1)),
    ):
        *got, found = codes(window, compared, held)
        assert (tuple(got), found["served"]) == (expected, compared), found
    # A settle that ended otherwise is named by what the text says of it, and nothing else is wrong with the window.
    size, _, found = codes(quarter, 8, 12, **{"passed.price": 1})
    assert (size, found["whole"], found["wrong"], found["not_quiet"]) == (1, True, {}, ["passed.price"]), found
    assert "`not_quiet`" in text


def test_a_quarter_takes_a_quiet_tenths_place_and_leaves_no_record_out(monkeypatch: pytest.MonkeyPatch) -> None:
    part = SECTION.split(QUIET, 1)[1].split("\n**", 1)[0]
    first, following = re.findall(r"\(`(\d+)`\)", part)
    assert (first, following) == ("25", "100")
    assert _published(_start_settings(monkeypatch, **{PERCENT: first})) == {**STREAMS, "fastpath_not_streaming_percent": 25}
    # Each window begins where the one before it ends, and each has 3, which closes its records off by every step there is.
    rows = _table(QUIET)
    assert list(rows) == ["tenth", "between", "quarter"]
    tenth, between, quarter = rows.values()
    assert (tenth["S"], quarter["E"]) == ("the tenth's S", "the quarter's E")
    assert (tenth["E"], between["E"]) == (between["S"], quarter["S"]) == ("the tenth's E", "the quarter's S")
    close = _items("**A size is closed off**")
    every = [str(n) for n in range(1, len(close) + 1)]
    assert [re.findall(r"\d+", row["Items"]) for row in rows.values()] == [every, ["3"], every]
    heading = "Closing off a day, or a size"
    steps = re.findall(r"^(\d+)\. ", RUNBOOK.split(f"\n### {heading}\n", 1)[1].split("\n### ", 1)[0], flags=re.M)
    [named] = re.findall(r"\bsteps ((?:\d+(?:,? and |, )?)+)", close[3 - 1])
    assert f'"{heading}"' in close[3 - 1] and re.findall(r"\d+", named) == steps


NONE_TIMED = "nothing to take a hundredth of"


def _records_command(start: str, through: str, end: str) -> list[str]:
    """The command of "Closing off a day, or a size" that reads a window's records, as 3 has it for a size."""
    closing = RUNBOOK.split("\n### Closing off a day, or a size\n", 1)[1].split("\n### ", 1)[0]
    # The reader is the last command of its block, which tests/test_fastpath_close_off.py holds as the shell reads it.
    [block] = [block for block in re.findall(r"^ *```bash\n(.*?)^ *```$", closing, flags=re.M | re.S) if "--day-end" in block]
    command = shlex.split(block.replace("\\\n", " ").rsplit("&&", 1)[1])
    # The two of the reader's flags that 3 names; its third is of the reader of 2.
    [instead] = set(re.findall(r"`(--[a-z-]+)`", _items("**A size is closed off**")[3 - 1])) - {"--day-end", "--tenth"}
    words = [instead if word == "--day-end" else word for word in _apart(command)]
    return _with(words, **{"from": start, "through": through, instead.removeprefix("--"): end})


@pytest.mark.parametrize("window", ["quarter with few tickets", "all after it"])
def test_the_records_of_a_quarter_with_few_tickets_are_asked_for_as_a_sizes(tmp_path: Path, window: str) -> None:
    """Its requests have no ticket and records all the same, so none that was timed is a fault here too."""
    words = [*_records_command(_z(_at(0)), _z(_at(275)), _z(_at(240))), *shlex.split(_table(FEW_TICKETS)[window]["3's `windows` also takes"].strip("`"))]
    for settles, faults in (({}, set()), ({"settles": 0}, {NONE_TIMED}), ({"record_missing": 1, "untimed": 1}, {"record_missing=1", "untimed=1", "explain has 1"})):
        said = [_window(minutes, **settles) if settles.get("settles") == 0 or not minutes else _window(minutes) for minutes in range(0, 290, 10)]
        (tmp_path / "windows.txt").write_text("\n".join(said) + "\n", encoding="utf-8")
        done = _run_in(tmp_path, words)
        found: dict[str, Any] = json.loads(done.stdout)
        assert {fault.split(":", 1)[0] for fault in found["faults"]} == faults and done.returncode == bool(faults), found


@pytest.mark.parametrize(("between", "faults"), [
    ({"settles": 20}, set()),
    # No full record was timed: none at all, or the load generator's short ones alone. Only a size is asked for one.
    ({"settles": 0}, set()),
    ({"settles": 120, "short": 120, "short_load": 120, "short_timed": 120}, set()),
    # What else can be wrong with it still is, however many were timed in the tenth.
    ({"settles": 20, "over_30s": 1}, {"late is 1 over the windows"}),
    ({"settles": 1, "record_missing": 1, "untimed": 1}, {"record_missing=1", "untimed=1", "explain has 1"}),
    ({"settles": 0, "complete": False}, {"1 windows have no complete line"}),
])
def test_the_records_of_each_window_of_a_quarter_are_closed_off_by_its_row(
    tmp_path: Path, between: dict[str, Any], faults: set[str],
) -> None:
    """By the command of "Closing off a day, or a size", with the flag that 3 has in place of its `--day-end`."""
    # Twelve hours of the tenth, the hour until the quarter's deploy was over, and four of the quarter.
    at = {"the tenth's S": 0, "the tenth's E": 720, "the quarter's S": 780, "the quarter's E": 1020}

    def closed(window: str, *others: str) -> set[str]:
        (tmp_path / "windows.txt").write_text("\n".join([*others, *(
            _window(minutes) for minutes in range(0, 1060, 10) if not any(f"window_start={_z(_at(minutes))} " in line for line in others)
        )]) + "\n", encoding="utf-8")
        row = _table(QUIET)[window]
        start, end = (_z(_at(at[row[name]])) for name in ("S", "E"))
        words = _records_command(start, _z(_at(at[row["E"]] + 35)), end)
        done = _run_in(tmp_path, [*words, *shlex.split(row["3's `windows` also takes"].strip("`"))])
        found: dict[str, Any] = json.loads(done.stdout)
        assert (found["size_from"], found["size_end"], done.returncode) == (start, end, bool(found["faults"])), done
        return {fault.split(":", 1)[0] for fault in found["faults"]}

    hour = [_window(720, **between), *(_window(minutes, settles=0) for minutes in range(730, 780, 10))]
    assert closed("between", *hour) == faults and closed("quarter", *hour) == set()
    # A size, the first one or the next, does not close off with none.
    for window, first, until in (("tenth", 0, 720), ("quarter", 780, 1020)):
        assert closed(window) == set()
        assert closed(window, *(_window(minutes, settles=0) for minutes in range(first, until, 10))) == {NONE_TIMED}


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


def test_each_setting_is_told_with_its_file_in_the_order_of_the_design(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    assert _published(_start_settings(monkeypatch)) == STREAMS
    sizes = re.findall(r"\(`(\d+)`\)", _part("**Then the sizes**").split(f"`{PERCENT}`", 1)[0])
    assert sizes == ["10", "100", "50"]
    for size in sizes:
        assert _published(_start_settings(monkeypatch, **{PERCENT: size})) == {**STREAMS, "fastpath_not_streaming_percent": int(size)}

    # Images, with every workspace marked. The reader of rollout.sh finds the line that the
    # text adds, which goes where the text says; it is there already once this was done.
    images = _part("**Then images**")
    assert _told(images.split("```", 1)[0], PERCENT) == ["100"]
    shown = {"TR_FASTPATH_SETTLE_MARK_PERCENT": "100", PERCENT: "100"}
    assert _lines_in(images) == _lines_of(tmp_path, {**LIVE, **shown, IMAGES: "true"}) and not _places_in(images)
    [line] = re.findall(r"^```text\n(.*?)^```$", SECTION, flags=re.M | re.S)
    deployed = "".join(one for one in rollout.read_text(encoding="utf-8").splitlines(keepends=True) if IMAGES not in one)
    beside = '"TR_ASYNC_SETTLE_DECIDE_ROUTE=true"'
    assert f"`{beside}`" in images and deployed.count(beside) == 1
    added = dict(env_vars_of(deployed.replace(beside, f"{beside}\n{line}")))
    assert added == {**dict(env_vars_of(deployed)), IMAGES: "true"}
    marked = {PERCENT: "100", IMAGES: added[IMAGES]}
    assert _published(_start_settings(monkeypatch, **marked)) == {**STREAMS, "fastpath_not_streaming_percent": 100, "image_input": True}

    # And the answers, on top of both.
    answers = _part("**Then the answers**")
    assert _told(answers, ANSWERS) == ["true"] and "`scripts/deploy/rollout.sh`" in answers and "`tests/test_fastpath_lists.py`" in answers
    assert _published(_start_settings(monkeypatch, **marked, **{ANSWERS: "true"})) == {
        **STREAMS, "fastpath_not_streaming_percent": 100, "image_input": True, "fastpath_edge_settle_not_streaming": True}


ALL_ON = {PERCENT: "100", IMAGES: "true", ANSWERS: "true"}
# What each stop sets, of a setting whose place in the look its table gives. Images may have no line as well.
STREAMS_PERCENT = "TR_FASTPATH_EDGE_SETTLE_PERCENT"
STEP_11_STOPPED = {STREAMS_PERCENT: "0", ANSWERS: "false"}
STOPS: dict[str, dict[str, str]] = {
    "images": {IMAGES: "false"},
    "answers": {ANSWERS: "false"},
    "full": {PERCENT: "0", ANSWERS: "false", IMAGES: "false"},
    "step 11's": STEP_11_STOPPED,
}


def _lines_of(tmp_path: Path, settings: dict[str, str]) -> list[str]:
    """What the look prints of a router that has these, and of the settle drain
    that is deployed from it."""
    router = router_revision()
    router["spec"]["containers"][0]["env"] += [{"name": name, "value": value} for name, value in settings.items()]
    drain = _env_of(**worker_plan(router)["env"])
    shown = _shown(tmp_path, _block(LOOK), settings, elsewhere={"trusted-router-settle-drain/us-central1": drain})
    [of_a_router] = set(list(shown.values())[:4])
    return [of_a_router, *list(shown.values())[4:]]


def _ci_refuses(settings: dict[str, str]) -> list[str]:
    """What CI says of a deploy with these, of whose nodes each reads every member."""
    rollout = "".join(f'  "{name}={settings[name]}"\n' for name in (ANSWERS, IMAGES) if name in settings)
    return _wrong(f"ENV_VARS=(\n{rollout})\n", f'{PERCENT}="{settings[PERCENT]}"\n',
                  (ROOT / "fastpath/internal/routingsnapshot/edgepolicy.go").read_text(encoding="utf-8"))


def test_the_table_of_the_stops_is_what_each_sets() -> None:
    """Cell by cell, for each is a rule. The text around the table is free, and
    says of no place what a look shows there."""
    table = _table("**To stop**")
    assert {stop: (row["For a fault in"], row["Made by"]) for stop, row in table.items()} == {
        "images": ("the tickets of requests with an image", "this section"),
        "answers": ("the edge's answers to requests that do not stream", "this section"),
        "full": ("the marks, or what reads them", "this section"),
        "step 11's": ("the edge's answers to streams, with an image or without", '"To stop" in "Answering settles"'),
    }
    shown = {IMAGES: "`['false']`, or `[]` with its line out", ANSWERS: "`['false']`", PERCENT: "`['0']`", STREAMS_PERCENT: "`['0']`"}
    assert {stop: {name: row[f"`{name}`"] for name in shown} for stop, row in table.items()} == {
        stop: {name: shown[name] if name in values else "as it was" for name in shown} for stop, values in STOPS.items()}
    prose = SECTION.split("**To stop**", 1)[1].split("**The releases do not go back.**", 1)[0]
    prose = "\n".join(line for line in prose.splitlines() if not line.startswith("|"))
    spans, words = re.findall(r"`([^`]*)`", prose), re.sub(r"`[^`]*`", " ", prose)
    assert not [span for span in spans if "[" in span] and "[]" not in words and "['" not in words


@pytest.mark.parametrize("before", [
    {}, STOPS["images"], STOPS["answers"], {**STOPS["images"], **STOPS["answers"]}, STEP_11_STOPPED, {**STEP_11_STOPPED, **STOPS["images"]},
    STOPS["full"],
], ids=["all-on", "images-off", "answers-off", "both-off", "step-11-stopped", "step-11-stopped-and-images-off", "full"])
@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("line_out", [False, True], ids=["images-false", "images-no-line"])
def test_a_stop_ends_as_its_table_has_it_whatever_was_stopped_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str, before: dict[str, str], line_out: bool,
) -> None:
    """Its values are put on routers that have the rest on, or some of it off
    already. A router starts with them, CI takes them, the edge is told of what is
    left alone, and the look shows the table's values in their places and the
    other places as they were. Images are off as "false", or without their line."""
    was = {**LIVE, **ALL_ON, **before}
    now = {**was, **STOPS[stop]}
    if line_out:
        was, now = ({name: value for name, value in one.items() if (name, value) != (IMAGES, "false")} for one in (was, now))
    _start_settings(monkeypatch, **was)
    published = _published(_start_settings(monkeypatch, **now))
    assert not _ci_refuses(was) and not _ci_refuses(now)
    assert published == {member: value for member, value, on in (
        ("answer_percent", 100, now[STREAMS_PERCENT] == "100"),
        ("fastpath_not_streaming_percent", 100, now[PERCENT] == "100"),
        ("image_input", True, now.get(IMAGES) == "true"),
        ("fastpath_edge_settle_not_streaming", True, now[ANSWERS] == "true"),
    ) if on}
    (router, drain), (router_was, drain_was) = (map(ast.literal_eval, _lines_of(tmp_path, one)) for one in (now, was))
    row = _table("**To stop**")[stop]
    for name, shown, shown_was in zip(NAMED, router, router_was, strict=True):
        said = _places_in(row.get(f"`{name}`", ""))
        if name in STOPS[stop]:
            assert str(shown) in said and shown == ([now[name]] if name in now else []), name
        else:
            assert not said and shown == shown_was, name
    percent = NAMED.index(PERCENT)
    assert drain[percent] == router[percent] and [*drain[:percent], *drain[percent + 1:]] == [*drain_was[:percent], *drain_was[percent + 1:]]


def test_ci_refuses_a_full_stop_that_has_images_on_with_the_marks_off() -> None:
    """Of all orders in which a full stop could be more than one deploy."""
    for first in itertools.permutations(STOPS["full"]):
        settings, refused = {**ALL_ON}, []
        for name in first:
            settings[name] = STOPS["full"][name]
            refused += _ci_refuses(settings)
        assert refused == ["some workspace is not marked"] * (first.index(PERCENT) < first.index(IMAGES)) * (
            first.index(IMAGES) - first.index(PERCENT)), first


def test_the_older_steps_stops_name_what_a_router_would_not_start_with(monkeypatch: pytest.MonkeyPatch) -> None:
    """Steps 8 and 11 are stopped with these settings off, and each says so."""
    with pytest.raises(ValueError, match="requires fastpath_settle_mark_percent of 100"):
        _start_settings(monkeypatch, **{PERCENT: "100", "TR_FASTPATH_SETTLE_MARK_PERCENT": "0", "TR_FASTPATH_EDGE_SETTLE_PERCENT": "0"})
    with pytest.raises(ValueError, match="fastpath_edge_settle_percent of 100"):
        _start_settings(monkeypatch, **{PERCENT: "100", ANSWERS: "true", "TR_FASTPATH_EDGE_SETTLE_PERCENT": "0"})
    marks = " ".join(RUNBOOK.split("\n### Stopping, and going back\n", 1)[1].split("\n1. ", 1)[0].split())
    settles = RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0].split("**To stop**", 1)[1]
    # With all three on, each says what goes off with it, a router starts with that,
    # and the edge is told of nothing that needs what was stopped. The settles of
    # streams that are marked by then it goes on answering.
    stopped = {name: _told(marks, name) for name in ALL_ON}
    assert stopped == {PERCENT: ["0"], IMAGES: ["false"], ANSWERS: ["false"]}
    assert _published(_start_settings(monkeypatch, **{
        **ALL_ON, "TR_FASTPATH_SETTLE_MARK_PERCENT": "0", **{name: said for name, [said] in stopped.items()}})) == STREAMS
    # Step 11's is one change of all, as rollout.sh has them, whatever this step has on,
    # and step 15, whose answers are a setting of its own beside this one's.
    [lines] = re.findall(r"^```text\n(.*?)^```$", settles, flags=re.M | re.S)
    said = env_vars_of(f"ENV_VARS=(\n{lines})\n")
    step_11_stopped = {**STEP_11_STOPPED, "TR_FASTPATH_EDGE_SETTLE_MESSAGES": "false"}
    assert sorted(said) == sorted(step_11_stopped.items())
    deployed = dict(env_vars_of((ROOT / "scripts/deploy/rollout.sh").read_text(encoding="utf-8")))
    assert step_11_stopped.keys() <= deployed.keys()
    assert _published(_start_settings(monkeypatch, **{**ALL_ON, **step_11_stopped})) == {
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


def test_the_older_ways_back_point_to_this_steps_release_floors() -> None:
    """A row of this step's outlives the setting, and an older step's stop leaves
    this one's settings on, so each older way back that ends with an older release
    points to the table here."""
    heartbeats = RUNBOOK.split("\n### Stopping heartbeat marks, and going back\n", 1)[1].split("\n## ", 1)[0]
    route = RUNBOOK.split("\n### 6. The way back\n", 1)[1].split("\n### ", 1)[0].split("\n## ", 1)[0]
    settles = RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0].split("**To stop**", 1)[1]
    [sixth] = re.findall(r"^6\. (.*?)(?=^\d+\. |\Z)", heartbeats, flags=re.M | re.S)
    for text in (sixth, route, settles):
        text = " ".join(text.split())
        assert '"The releases do not go back"' in text and '"Requests that do not stream"' in text, text
    # And before the release is pinned, for whoever reads no further.
    route = " ".join(route.split())
    assert route.index("The releases do not go back") < route.index('("Pinning a release")')


def test_step_15s_section_has_its_own_floors_and_commands(tmp_path: Path) -> None:
    """The floors here point to it, and each of its two commands says of a release
    whether it reads what it has to: the source here does, and one that lacks a
    single member of it does not."""
    heading = "Claude-style requests (/v1/messages)"
    floors = " ".join(SECTION.split("**The releases do not go back.**", 1)[1].split())
    assert f'"Stopping and release floors" in "{heading}"' in floors
    section = RUNBOOK.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    assert "**Stopping and release floors.**" in " ".join(section.split())
    commands = [textwrap.dedent(block) for block in re.findall(r"^ *```bash\n(.*?)^ *```$", section, flags=re.M | re.S)]
    policy, python, go = ("fastpath/internal/routingsnapshot/edgepolicy.go", "src/trusted_router/stage_d.py",
                          "fastpath/internal/gwauth/stage_d.go")
    whole = {name: (ROOT / name).read_text(encoding="utf-8") for name in (policy, python, go)}
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*argv: str) -> str:
        return subprocess.run(["git", *argv], cwd=tmp_path, env=env, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603, S607

    git("init", "-q")
    for reads, needs in ((policy, [(policy, "fastpath_messages_percent"), (policy, "fastpath_edge_settle_messages")]),
                         ("stage_d", [(python, "leased_messages"), (go, "leased_messages")])):
        [command] = [one for one in commands if reads in one]
        for lacks in (None, *needs):
            for name, text in whole.items():
                (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
                (tmp_path / name).write_text(
                    text.replace(lacks[1], f"{lacks[1]}_yet") if lacks and lacks[0] == name else text, encoding="utf-8")
            git("add", "-A")
            git("-c", "user.name=one", "-c", "user.email=one@example.com", "commit", "-q", "--allow-empty", "-m", "one")
            done = subprocess.run(["bash", "-c", command], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)  # noqa: S603, S607
            assert (done.returncode == 0) is (lacks is None), (lacks, done)


RUN = "Before an older release is deployed or pinned, this exits 0 with that release in place of `HEAD`"


def test_the_table_of_the_floors_is_what_each_asks() -> None:
    """Cell by cell, for each is a rule: of what, from when, to when, and which
    command is run, of what and before what. The tests here run the commands so.
    The words around the table are free."""
    assert _table("**The releases do not go back.**") == {
        "1. The rows": {
            "Of": "every router, every node and the settle drain",
            "From": f"the first deploy with `{PERCENT}` above `0`",
            "To": "no end",
            RUN: "the command of 1 below",
        },
        "2. The policy": {
            "Of": "every node",
            "From": "the first deploy with any one of this step's three settings on",
            "To": "the full stop with its look, and then in the log of every node `outcome=installed` with an `issued_at` "
                  "later than the end of that stop's last deploy",
            RUN: 'the command of 3 of "Before the first size"',
        },
    }


def test_a_release_goes_back_only_to_one_that_reads_the_rows(tmp_path: Path) -> None:
    """The first floor is its command, run here as it is written: a release that
    holds the change since which this step's rows are read in both languages, one
    whose route was held in the meantime among them, and no other. The second is
    the command of the first size, for whatever a stop leaves the edge told of."""
    assert len(_items("**The releases do not go back.**")) == 2
    assert _items("**Before the first size**")[2].count("git grep") == 1
    _, block = _first_floor()
    floor = "c0505f352e8698b284cef81f134d6a1139d0e1bc"
    assert floor in block

    # That change (#4050), and an earlier one, which reads all but a held route's.
    reason = "leased_not_streaming"
    readers = ("src/trusted_router/stage_d.py", "fastpath/internal/gwauth/stage_d.go")
    router = "src/trusted_router/routes/internal/gateway.py"
    held = "recorded is None and authorization.stage_d_reason != NOT_STREAMING_SNAPSHOT_REASON and"
    for commit, reads_held in ((floor, True), ("ac7c7f38a0938cb587ac0e2db56defb4b82ba9ef", False)):
        assert all(reason in _source_at(commit, name) for name in readers), commit
        assert (held in " ".join(_source_at(commit, router).split())) is reads_held, commit

    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*argv: str) -> str:
        return subprocess.run(["git", *argv], cwd=tmp_path, env=env, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603, S607

    def commit_of(words: str) -> str:
        git("-c", "user.name=one", "-c", "user.email=one@example.com", "commit", "-q", "--allow-empty", "-m", words)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    releases = {name: commit_of(name) for name in ("before", "floor", "after")}
    git("checkout", "-q", "--detach", releases["before"])
    releases["beside"] = commit_of("beside")

    def goes(release: str) -> bool:
        script = re.sub(r"\bHEAD\b", release, block.replace(floor, releases["floor"]))
        return subprocess.run([BASH, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, check=False).returncode == 0  # noqa: S603

    assert {name: goes(release) for name, release in releases.items()} == {"before": False, "floor": True, "after": True, "beside": False}


def test_a_stop_of_step_11_leaves_the_edge_told_of_this_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """Which is why the second floor has a stop of its own first."""
    assert _published(_start_settings(monkeypatch, **ALL_ON | STEP_11_STOPPED)) == {"fastpath_not_streaming_percent": 100, "image_input": True}


def test_no_workspace_is_named_in_the_section() -> None:
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", SECTION)
