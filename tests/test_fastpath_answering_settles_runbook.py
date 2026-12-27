"""Step 11's section of docs/runbooks/fastpath-deploy.md, "Answering settles":
its commands are run here as they are written, over lines of the shapes that
the nodes and the routers have."""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

from tests.test_fastpath_lists import env_vars_of

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
SECTION = RUNBOOK.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0]
READER = ROOT / "scripts" / "fastpath" / "comparison_day.py"
_spec = importlib.util.spec_from_file_location("comparison_day_for_answers", READER)
assert _spec and _spec.loader
comparison_day = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = comparison_day
_spec.loader.exec_module(comparison_day)

BASH = shutil.which("bash") or "/bin/bash"
NODES = ("tr-fastpath-19", "tr-fastpath-20")
# What the look at the routers has, and no other block of a section, whichever settings it shows.
LOOK = "resolve_active_revision"


def _block(starts: str) -> str:
    [found] = [b for b in re.findall(r"^ *```bash\n(.*?)^ *```$", SECTION, flags=re.M | re.S) if starts in b]
    return str(found)


def _apart(words: list[str]) -> list[str]:
    """A command's words, a flag's value by itself: `--of=x` is `--of x`."""
    return [part for word in words for part in (word.split("=", 1) if word.startswith("--") else [word])]


def _flags_apart(words: list[str]) -> tuple[list[str], list[str]]:
    """What a gcloud command is of, in its order, and its flags with their values.
    gcloud takes a flag once it has the word that the flag belongs to: its own
    anywhere, a region from the group on, any other after the command itself."""
    of: list[str] = []
    flags: list[str] = []
    given = iter(words)
    for word in given:
        if not word.startswith("--"):
            of.append(word)
            continue
        name = word.partition("=")[0]
        belongs_to = {"--project": (), "--format": (), "--region": ("services", "revisions")}.get(name, ("describe", "update-traffic"))
        if belongs_to and not set(belongs_to) & set(of):
            raise ValueError(f"gcloud does not know {name} there")
        flags.append(word if "=" in word else f"{word}={next(given, '')}")
    return of, sorted(flags)


def _value(words: list[str], flag: str) -> str:
    apart = _apart(words)
    assert apart.count(flag) == 1, words
    return apart[apart.index(flag) + 1]


def _commands_of(section: str) -> list[list[str]]:
    """A section's python3 and gcloud commands. A shell runs each of its blocks
    as an operator's does, under no option that the block does not set, with
    stand-ins that tell what they were given, and has no other program: a line
    that lost its end is an error there. A block in which any one of its commands
    fails, fails. The stand-ins answer nothing, so the look at the routers, which
    reads answers, is run by _look_at_the_routers alone."""
    commands = []
    for block in re.findall(r"^ *```bash\n(.*?)^ *```$", section, flags=re.M | re.S):
        if LOOK in block:
            continue

        def run(fails: str, block: str = block) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
            stand_ins = """exec 3>&1 >/dev/null
                python3() { local IFS=' '; printf '%s\\0' "$(($# + 1))" "$FUNCNAME" "$@" >&3; [[ "$FUNCNAME $*" != "$FAILS" ]] || return 3; }
                gcloud() { local IFS=' '; printf '%s\\0' "$(($# + 1))" "$FUNCNAME" "$@" >&3; [[ "$FUNCNAME $*" != "$FAILS" ]] || return 3; }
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
        commands += given
    return commands


def _reads_of(section: str, *names: str) -> list[list[str]]:
    """Its python3 commands that have these words."""
    return [words for words in _commands_of(section) if words[0] == "python3" and set(names) <= set(_apart(words))]


def _words() -> list[str]:
    """The command that reads a size, as it is written."""
    [words] = _reads_of(SECTION, "--of", "settle", "--size")
    return words


def _run(words: list[str], *, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(words, input=stdin, capture_output=True, text=True, check=False)  # noqa: S603


def _env_of(by_reference: str = "TR_OTHER", **env: str) -> str:
    listed: list[dict[str, object]] = [{"name": name, "value": value} for name, value in env.items()]
    listed.append({"name": by_reference, "valueFrom": {"secretKeyRef": {"name": "one", "key": "latest"}}})
    return json.dumps({"spec": {"containers": [{"env": listed}]}})


# Where each region's router runs, and the settle drain, with the revision that
# serves there: a name that no other place knows.
SERVES = {
    "trusted-router/us-central1": "trusted-router-00011-abc",
    "trusted-router/us-east4": "trusted-router-00012-def",
    "trusted-router/europe-west4": "trusted-router-00013-ghi",
    "trusted-router/southamerica-east1": "trusted-router-00014-jkl",
    "trusted-router-settle-drain/us-central1": "trusted-router-settle-drain-00015-mno",
}
ROUTERS = {at.partition("/")[2]: revision for at, revision in SERVES.items() if at.startswith("trusted-router/")}


def _look_at_the_routers(
    tmp_path: Path, env: str, *, elsewhere: dict[str, str] | None = None, fails: str = "", block: str = "", split: str = "",
) -> subprocess.CompletedProcess[str]:
    """Run the look with a gcloud that answers the ten reads of SERVES, whole, as
    the real one would, and no other: a command, what it is of, and each flag
    once, wherever gcloud takes it, with its value after a `=` or as the next word. Two
    words that the shell gives as one are one word here, and no such read. Each
    revision has the settings `env`, or those that `elsewhere` has for its place.
    Before the one that serves stands one that a tag alone leads to; at the place
    `split` that one has half of the traffic, and the same settings.
    A read whose words have `fails` in them exits 1 after its answer."""
    answers = {}
    for at, revision in SERVES.items():
        service, _, region = at.partition("/")
        before = {"revisionName": f"{service}-00001-old", "tag": "staged-drain"}
        traffic = [{**before, "percent": 50}, {"revisionName": revision, "percent": 50}] if at == split else [
            before, {"revisionName": revision, "percent": 100}]
        for of, name, said in (
            ("services", service, json.dumps({"status": {"traffic": traffic}})),
            *(("revisions", one, (elsewhere or {}).get(at, env)) for one in (revision, f"{service}-00001-old")),
        ):
            answers["run", of, "describe", name, "--format=json", "--project=quill-cloud-proxy", f"--region={region}"] = said
    (tmp_path / "gcloud.py").write_text(f"""import sys
{inspect.getsource(_flags_apart)}
words, flags = _flags_apart(sys.argv[1:])
read = (*words, *flags)
answers = {answers!r}
if read not in answers:
    sys.exit(f"no such read: {{read}}")
print(answers[read])
sys.exit({fails!r} != "" and {fails!r} in " ".join(read))
""", encoding="utf-8")
    gcloud = tmp_path / "gcloud"
    # A `#!` line would end at a blank in the interpreter's own path.
    gcloud.write_text(f"""#!/bin/sh
exec {shlex.quote(sys.executable)} -IS {shlex.quote(str(tmp_path / "gcloud.py"))} "$@"
""", encoding="utf-8")
    gcloud.chmod(0o755)
    path = os.pathsep.join([str(tmp_path), str(Path(sys.executable).parent), "/usr/bin", "/bin"])
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", block or _block(LOOK)],
        cwd=ROOT, env={"PATH": path}, capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize(
    ("env", "shown"),
    [
        ({}, "[[], ['true'], [], []]"),
        ({"TR_READ_ONLY": "on", "TR_FASTPATH_EDGE_SETTLE_PERCENT": "10"}, "[['on'], ['true'], [], ['10']]"),
        # A router's settings read a name in any case.
        ({"tr_fastpath_edge_settle_workspaces": "one"}, "[[], ['true'], ['one'], []]"),
        *(({name: "0", name.lower(): "10"}, f"[{', '.join(shown)}]") for name, shown in (
            ("TR_READ_ONLY", ("['0', '10']", "['true']", "[]", "[]")),
            ("TR_FASTPATH_EDGE_SETTLES", ("[]", "['0', '10']", "[]", "[]")),
            ("TR_FASTPATH_EDGE_SETTLE_WORKSPACES", ("[]", "['true']", "['0', '10']", "[]")),
            ("TR_FASTPATH_EDGE_SETTLE_PERCENT", ("[]", "['true']", "[]", "['0', '10']")),
        )),
    ],
)
def test_the_look_at_the_routers_shows_what_each_publishes(tmp_path: Path, env: dict[str, str], shown: str) -> None:
    """A read-only router names nobody, so that it is one shows before a size."""
    done = _look_at_the_routers(tmp_path, _env_of(**{"TR_FASTPATH_EDGE_SETTLES": "true", **env}))
    assert done.returncode == 0 and not done.stderr, done
    assert done.stdout.splitlines() == [f"{region} {revision} {shown}" for region, revision in ROUTERS.items()]
    if not env:
        assert f"prints `{shown}`" in SECTION


@pytest.mark.parametrize("region", ROUTERS)
def test_the_look_shows_the_one_region_that_is_not_as_the_others(tmp_path: Path, region: str) -> None:
    done = _look_at_the_routers(
        tmp_path, _env_of(TR_FASTPATH_EDGE_SETTLES="true", TR_FASTPATH_EDGE_SETTLE_PERCENT="0"),
        elsewhere={f"trusted-router/{region}": _env_of(TR_FASTPATH_EDGE_SETTLES="true", TR_FASTPATH_EDGE_SETTLE_PERCENT="10")})
    assert done.stdout.splitlines() == [
        f"{at} {revision} [[], ['true'], [], ['{'10' if at == region else '0'}']]" for at, revision in ROUTERS.items()]


@pytest.mark.parametrize("name", [
    "TR_READ_ONLY", "TR_FASTPATH_EDGE_SETTLES", "TR_FASTPATH_EDGE_SETTLE_WORKSPACES", "TR_FASTPATH_EDGE_SETTLE_PERCENT",
])
@pytest.mark.parametrize("literal", [False, True])
def test_the_look_at_the_routers_shows_a_setting_that_is_read_from_a_secret(
    tmp_path: Path, name: str, literal: bool,
) -> None:
    """Its value stands elsewhere. Shown as none, or as a literal alone that is
    there too, it would name workspaces unseen."""
    done = _look_at_the_routers(tmp_path, _env_of(name.lower(), **({name: "0"} if literal else {})))
    lines = done.stdout.splitlines()
    assert done.returncode == 0 and len(lines) == len(ROUTERS), done
    shown = f"[{'0'!r}, " if literal else "["
    assert all(shown + "{'secretKeyRef': {'name': 'one', 'key': 'latest'}}]" in line for line in lines), done


@pytest.mark.parametrize("written", [
    '--region="$region" --project=quill-cloud-proxy', "--region $region --project quill-cloud-proxy",
    '--project=quill-cloud-proxy --region="$region"',
])
def test_a_read_may_have_its_flags_in_any_order_and_no_other_place(tmp_path: Path, written: str) -> None:
    """How the stand-in for gcloud reads a command: what it asks and of what, not how that is written."""
    def read(flags: str) -> subprocess.CompletedProcess[str]:
        return _look_at_the_routers(tmp_path, "the settings", block=(
            f"region=us-east4; gcloud run revisions {flags} describe trusted-router-00012-def --format json"))

    done = read(written)
    assert (done.returncode, done.stdout) == (0, "the settings\n"), done
    for elsewhere in ("quill-cloud-proxy2", "quill-cloud-proxy --region=us-central1", "quill-cloud-proxy --quiet"):
        assert read(written.replace("quill-cloud-proxy", elsewhere)).returncode != 0


def test_a_stop_is_seen_by_the_same_look(tmp_path: Path) -> None:
    done = _look_at_the_routers(
        tmp_path, _env_of(TR_FASTPATH_EDGE_SETTLES="true", TR_FASTPATH_EDGE_SETTLE_PERCENT="0"))
    [shown] = {line.split(" ", 2)[2] for line in done.stdout.splitlines()}
    assert f"prints `{shown}` of each" in " ".join(SECTION.split("**To stop**", 1)[1].split())


@pytest.mark.parametrize("region", ROUTERS)
def test_the_look_at_the_routers_fails_while_two_revisions_serve(tmp_path: Path, region: str) -> None:
    """One of the two may still publish what the other has stopped."""
    done = _look_at_the_routers(tmp_path, _env_of(TR_FASTPATH_EDGE_SETTLES="true"), split=f"trusted-router/{region}")
    assert done.returncode != 0 and f"{region} " not in done.stdout


@pytest.mark.parametrize("fails", ["run services describe", "run revisions describe", "--region=southamerica-east1"])
def test_the_look_at_the_routers_fails_when_a_read_does(tmp_path: Path, fails: str) -> None:
    """Whatever was printed before it did: a whole line is no sign of a whole read."""
    assert _look_at_the_routers(tmp_path, _env_of(TR_FASTPATH_EDGE_SETTLES="true"), fails=fails).returncode != 0


@pytest.mark.parametrize("fails", ["", "run services describe", "run revisions describe", "--region=southamerica-east1"])
@pytest.mark.parametrize("name", ["TR_FASTPATH_FULL_RECORD", "TR_FASTPATH_MARKED_HEARTBEATS"])
def test_the_lists_that_the_looks_for_an_instance_left_need_are_of_whole_reads(
    tmp_path: Path, name: str, fails: str
) -> None:
    """Taken before the look and after it, two lists of failed reads would agree."""
    [block] = [textwrap.dedent(one) for one in re.findall(r"```bash\n(.*?)```", RUNBOOK, re.S)
               if f'v["name"]=="{name}"' in one]
    read = [at for at in SERVES if at.startswith("trusted-router/") or name == "TR_FASTPATH_FULL_RECORD"]
    for odd in read:
        done = _look_at_the_routers(
            tmp_path, _env_of(**{name: "true"}), elsewhere={odd: _env_of(**{name: "false"})}, fails=fails, block=block)
        assert (done.returncode == 0) is (not fails), done
        if not fails:
            assert done.stdout.splitlines() == [f"{at} {SERVES[at]} ['{'false' if at == odd else 'true'}']" for at in read]
            # Nor is a list whole that has one of two revisions that serve.
            assert _look_at_the_routers(tmp_path, _env_of(**{name: "true"}), split=odd, block=block).returncode != 0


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


def _a_window(
    tmp_path: Path, start: int, end: int, *, answered: int = 1000, held: int = 10, more: dict[str, int] | None = None
) -> None:
    """What the two exports have of a window in which each of two nodes answered
    `answered` settles, and compared `held` of the hundredth and 200 others."""
    lines, served = [], []
    for instance, process in zip(NODES, ("aa11", "bb22"), strict=True):
        lines.append(_settles(start - 11 * MINUTE, process, instance, answered=0, same=0))
        lines.append(_settles(start - MINUTE, process, instance, answered=0, same=0))
        lines.append(_settles(start + MINUTE, process, instance, answered=0, same=0))
        for at in range(start + 5 * MINUTE, end + 11 * MINUTE, 5 * MINUTE):
            lines.append(_settles(at, process, instance, held=held, answered=answered, same=held + 200, **(more or {})))
            if at < end:
                served.append(f"{instance} {_iso(at)}\n")
    (tmp_path / "settles.log").write_text("".join(lines), encoding="utf-8")
    (tmp_path / "served.txt").write_text("".join(served), encoding="utf-8")
    passes = [
        _pass_total(process, start - 60 * MINUTE, at)
        for at in range(start - 10 * MINUTE, end + 10 * MINUTE, 5 * MINUTE) for process in ("aa11", "bb22")
    ]
    (tmp_path / "passes.log").write_text("".join(passes), encoding="utf-8")


def _read_the_size(tmp_path: Path) -> tuple[int, dict[str, object]]:
    words = _words()
    assert words[:2] == ["python3", "scripts/fastpath/comparison_day.py"]
    start, end = (comparison_day.milliseconds(_value(words, name)) for name in ("--start", "--end"))
    assert end - start == 240 * MINUTE  # what the design asks of a window
    names = [word for word in _apart(words) if word.endswith((".log", ".txt"))]
    assert names == ["served.txt", "passes.log", "apart.txt", "settles.log"]
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(READER), *words[2:]], cwd=tmp_path, capture_output=True, text=True, check=False)
    return done.returncode, json.loads(done.stdout)


def _written_window() -> tuple[int, int]:
    words = _words()
    return tuple(comparison_day.milliseconds(_value(words, name)) for name in ("--start", "--end"))  # type: ignore[return-value]


def test_a_size_is_read_by_the_command_as_it_is_written(tmp_path: Path) -> None:
    _a_window(tmp_path, *_written_window())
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
    _a_window(tmp_path, *_written_window(), answered=answered, held=held, more=more)
    got, found = _read_the_size(tmp_path)
    assert got == code, found


def _pass_total(process: str, started: int, at: int) -> str:
    return (
        f"2026/12/26 14:00:00 fastpath edge settle pass total: process={process} started_ms={started} "
        f'last=0 at_ms={at} totals={{"passes":0}}\n'
    )


def test_a_process_that_ended_before_its_first_totals_fails_the_size(tmp_path: Path) -> None:
    """Its passes' first line is all that there is of it."""
    start, end = _written_window()
    _a_window(tmp_path, start, end)
    with (tmp_path / "passes.log").open("a", encoding="utf-8") as passes:
        passes.write(_pass_total("cc33", start + 20 * MINUTE, start + 20 * MINUTE))
    code, found = _read_the_size(tmp_path)
    assert code == 1
    assert found["first_of_them"] == [
        f"process cc33 has no totals within ten minutes of {start + 20 * MINUTE}"
    ]


def test_a_sizes_reads_are_those_of_a_gates_window() -> None:
    """One text for both, whose times and limits tests/test_fastpath_comparison_day.py holds."""
    [text] = [part for part in re.split(r"\n(?=\d\. )", SECTION) if part.startswith("1. Take ")]
    said = " ".join(text.split())
    assert said.startswith(
        "1. Take `settles.log`, `passes.log`, `nodes.txt` and `served.txt` by the reads of \"Raising the settle "
        "route weight\", step 5, with this window's times, and hold each to its limit as there.")
    step5 = RUNBOOK.split("\n## Raising the settle route weight\n", 1)[1].split("\n## ", 1)[0].split("\n### 5. ", 1)[1].split("\n### ", 1)[0]
    for name in re.findall(r"`(\w+\.\w+)`", said.split(" by the reads of ")[0]):
        assert re.search(rf" > {re.escape(name)}\b", step5), name
    assert "logging read" not in SECTION


def test_a_deploy_that_ended_on_the_way_is_undone_before_its_lock_is() -> None:
    """The next deploy refuses while the lock, two revisions or the drain's tag is
    there, and the lock is what keeps another deploy off until the rest is done."""
    said = SECTION.split("**A deploy that ended on the way**", 1)[1].split("\n**", 1)[0]
    steps = re.split(r"\n(?=\d\. )", said)
    order = [next(n for n, step in enumerate(steps) if word in step) for word in (
        'goes to weight `0`', "See that the run is over", "--to-revisions", "--remove-tags", "Recover the lock")]
    assert order == [0, 1, 2, 3, 4] and "deploy again" in steps[5]
    script = (ROOT / "scripts" / "deploy" / "staged_traffic.sh").read_text(encoding="utf-8")
    [tag] = re.findall(r'^DRAIN_TAG="(.+)"$', script, flags=re.M)
    assert f"`{tag}`" in steps[0]
    # Each step's commands, whole: what each is of, and each of its flags once, in whatever order.
    region = ["--project=quill-cloud-proxy", "--region=REGION"]
    of = ["gcloud", "run", "services", "update-traffic", "trusted-router"]
    assert [[_flags_apart(words) for words in _commands_of(step)] for step in steps] == [
        [], [],
        [([*of[:3], "describe", "trusted-router"], sorted([*region, "--format=yaml(status.traffic)"])),
         (of, sorted([*region, "--to-revisions=REVISION=100"]))],
        [(of, sorted([*region, f"--remove-tags={tag}"]))],
        [], [],
    ]
    # At the first two stages there is no tag yet, and the run's log alone names the one that served before.
    assert script.index("\nshift_and_watch 50\n") < script.index("\nif ! prepare_revision_drain; then")
    assert 'log() { echo "[staged-traffic ${REGION}] $*"; }' in script
    assert 'log "shifting traffic: ${new_pct}% ${NEW_REV} / ${old_pct}% ${OLD_REV}"' in script
    assert "`[staged-traffic REGION] shifting traffic: N% NEW / M% OLD`" in steps[2]


def test_the_stop_names_both_files_that_have_the_size() -> None:
    said = " ".join(SECTION.split("**To stop**", 1)[1].split("\n\n", 1)[0].split())
    # So does the route's way back, which stops the answers too.
    back = " ".join(RUNBOOK.split("To stop routing settles through the edge at any point:", 1)[1].split("\n2. ", 1)[0].split())
    for text in (said, back):
        assert "`scripts/deploy/rollout.sh`" in text and "`tests/test_fastpath_lists.py`" in text
    name = "TR_FASTPATH_EDGE_SETTLE_PERCENT"
    assert name in dict(env_vars_of((ROOT / "scripts/deploy/rollout.sh").read_text(encoding="utf-8")))
    assert name in (ROOT / "tests/test_fastpath_lists.py").read_text(encoding="utf-8")


@pytest.mark.parametrize(("flag", "refused"), [("--day-end", True), ("--size-end", False)])
def test_a_window_is_closed_off_by_the_flag_that_takes_one(tmp_path: Path, flag: str, refused: bool) -> None:
    """`--day-end` refuses four hours, which is why the text names the other."""
    start, end = (_iso(at) for at in _written_window())
    (tmp_path / "windows.txt").write_text("", encoding="utf-8")
    done = _run([sys.executable, str(READER.with_name("close_off.py")), "windows", "--from", start, "--through", end,
                 flag, end, str(tmp_path / "windows.txt")])
    # With the right flag all that is wrong is that no window has a line.
    assert done.returncode != 0
    assert ("is not 24 hours after" in done.stderr) is refused, done
    assert refused or json.loads(done.stdout)["missing"][0] == start, done


@pytest.mark.parametrize("failing", [None, "gcloud", "python3", "curl"])
@pytest.mark.parametrize("reader", ["close_off.py age", "--serving serving.txt", "--serving hb-serving.txt"])
def test_a_metric_is_read_only_after_whole_answers(tmp_path: Path, reader: str, failing: str | None) -> None:
    """A login or a clock that prints something and then fails is no answer:
    of the oldest record's age, and of the two looks for an instance left."""
    [block] = [one for one in re.findall(r"```bash\n(.*?)```", RUNBOOK, re.S) if f"{reader} " in one and "curl " in one]
    assert "monitoring.googleapis.com" in block
    for name in ("gcloud", "curl", "python3"):
        stub = tmp_path / name
        # python3 is the clock and the reader both, and the reader leaves a mark.
        said = 'case "$1" in scripts/*) echo read > read.txt; exit 0;; esac\n' if name == "python3" else ""
        stub.write_text(f"#!/bin/sh\n{said}echo {name}\nexit {int(name == failing)}\n", encoding="utf-8")
        stub.chmod(0o755)
    path = os.pathsep.join([str(tmp_path), "/usr/bin", "/bin"])
    done = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", textwrap.dedent(block)], cwd=tmp_path, env={"PATH": path}, capture_output=True, check=False)
    assert (done.returncode == 0) is (failing is None)
    assert (tmp_path / "read.txt").exists() is (failing is None)


def test_the_sizes_are_a_tenth_and_then_all_as_the_design_has_them() -> None:
    text = " ".join(SECTION.split())
    assert "**Then the sizes**: a tenth (`10`), and then all (`100`), with a half (`50`) between them when" in text
    assert "no size begins before the window of the one before it is closed off" in text
    assert "has had a day or more is then read with `--size --tenth` in 2 below" in text
    assert "The next size is a half, and not all, and is read without `--tenth`" in text
    assert "E is a tenth minute four hours or more after S" in text
    assert "`--size-end` with E in place of `--day-end`" in text
    design = " ".join((ROOT / "docs" / "design" / "fast-admission-terminals.md").read_text(encoding="utf-8").split())
    assert "Go answers settles, 10%, then all (§8: step 11 has no size of one workspace)" in design
    assert "Steps 8, 11, 12 and 14 each have two sizes, a tenth and then all, with a half between them when" in design
    assert "The size after it is then a half and not all, and the half needs the numbers of a size" in design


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
