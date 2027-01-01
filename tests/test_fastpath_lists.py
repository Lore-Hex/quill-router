"""scripts/deploy/fastpath_lists.sh holds the fast path's workspace lists for
every deploy that reads them (docs/design/fast-admission-widening.md section
5.7): each script that sources it renders each list from its variable, and
never writes a list of its own."""

from __future__ import annotations

import functools
import inspect
import json
import os
import re
import runpy
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, cast

import pytest

from trusted_router.config import Settings
from trusted_router.services import edge_policy_publisher

ROOT = Path(__file__).resolve().parents[1]
LISTS = ROOT / "scripts" / "deploy" / "fastpath_lists.sh"
ROLLOUT = ROOT / "scripts" / "deploy" / "rollout.sh"
JOB = ROOT / "scripts" / "deploy" / "fastpath_enabler_job.sh"
# The variables and the Settings field each one sets.
FIELDS = {
    "TR_FASTPATH_PILOT_WORKSPACES": "fastpath_pilot_workspaces",
    "TR_FASTPATH_PILOT_EXCLUDE": "fastpath_pilot_exclude",
    "TR_FASTPATH_ENABLER_INCLUDE": "fastpath_enabler_include",
    "TR_FASTPATH_SETTLE_MARK_WORKSPACES": "fastpath_settle_mark_workspaces",
    "TR_FASTPATH_SETTLE_MARK_PERCENT": "fastpath_settle_mark_percent",
    "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES": "fastpath_heartbeat_mark_workspaces",
    "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "fastpath_heartbeat_mark_percent",
    "TR_FASTPATH_NOT_STREAMING_PERCENT": "fastpath_not_streaming_percent",
    "TR_FASTPATH_MESSAGES_PERCENT": "fastpath_messages_percent",
}
# Every script that sources the lists, and the variables each renders.
SOURCING = {
    ROLLOUT: ("TR_FASTPATH_PILOT_WORKSPACES", "TR_FASTPATH_PILOT_EXCLUDE",
              "TR_FASTPATH_SETTLE_MARK_WORKSPACES", "TR_FASTPATH_SETTLE_MARK_PERCENT",
              "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES", "TR_FASTPATH_HEARTBEAT_MARK_PERCENT",
              "TR_FASTPATH_NOT_STREAMING_PERCENT", "TR_FASTPATH_MESSAGES_PERCENT"),
    JOB: ("TR_FASTPATH_PILOT_EXCLUDE", "TR_FASTPATH_ENABLER_INCLUDE"),
}
ASSIGNMENT = re.compile(r'^([A-Z][A-Z0-9_]*)="([^"$`\\]*)"$')
# A reference to one variable assigned above it, whole.
REFERENCE = re.compile(r'^([A-Z][A-Z0-9_]*)="\$\{([A-Z][A-Z0-9_]*)\}"$')


def _assignments() -> dict[str, str]:
    """The file's variables, resolved: nothing but comments, blank lines,
    literal double-quoted assignments and whole references to a variable
    assigned above, so sourcing it runs nothing."""
    values: dict[str, str] = {}
    for line in LISTS.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        match = ASSIGNMENT.fullmatch(line)
        reference = REFERENCE.fullmatch(line)
        assert match or reference, f"fastpath_lists.sh may hold only literal assignments or references: {line!r}"
        name = (match or reference).group(1)  # type: ignore[union-attr]
        assert name not in values, f"{name} assigned twice"
        if match:
            values[name] = match.group(2)
        else:
            assert reference is not None
            assert reference.group(2) in values, f"{name} refers to {reference.group(2)}, not assigned above it"
            values[name] = values[reference.group(2)]
    return values


def resolved_lists() -> dict[str, str]:
    """The lists' values as a sourcing script sees them."""
    return _assignments()


def test_the_lists_file_holds_exactly_the_lists() -> None:
    assert set(_assignments()) == set(FIELDS)


def test_sourcing_the_file_in_bash_sets_the_same_values() -> None:
    names = sorted(FIELDS)
    script = f'set -euo pipefail; source "{LISTS}"; ' + "; ".join(f'printf "%s\\n" "${{{n}}}"' for n in names)
    out = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True).stdout  # noqa: S603,S607
    assert out.splitlines() == [_assignments()[n] for n in names]


def test_all_mode_empties_the_pilot_set_and_the_include_list_keeps_its_own() -> None:
    """WS2 (section 8.2): the explicit set is empty, as the settings require
    in all mode; the include list is its own literal, so emptying the set
    did not empty it; the exclude list names each probe's workspace (section
    4(c)); and no workspace is on both lists, an overlap the settings accept
    and the enabler acts on, disabling the workspace's row as excluded."""
    values = _assignments()
    assert values["TR_FASTPATH_PILOT_WORKSPACES"] == ""
    assert 'TR_FASTPATH_PILOT_WORKSPACES=""' in LISTS.read_text().splitlines()
    include = values["TR_FASTPATH_ENABLER_INCLUDE"].split(",")
    exclude = values["TR_FASTPATH_PILOT_EXCLUDE"].split(",")
    assert len(include) == len(set(include)) == 4 and all(include)
    assert len(exclude) == len(set(exclude)) and all(exclude)
    # Each probe's workspace by name: one dropped is one all mode covers. A
    # superset passes, so stopping a workspace here needs no edit to this test.
    assert set(exclude) >= {
        "91d7810e-93b2-4c37-b1bd-ba9227585416",  # the Stage D probe's
        "d385c399-b245-4147-a528-0a4f6f170c71",  # the synthetic monitor's
    }
    # The async settle pilot's probe stopped; its workspace is a test workspace
    # whose batches the fast path takes, by the include list (its tier rests on
    # an identity bypass, which only that list lets through).
    assert "162e441a-5d13-414f-92bd-7c6cd805faa3" in include
    assert not set(include) & set(exclude)
    # A literal of its own: no reference left to a list WS2 emptied.
    assert not any(REFERENCE.fullmatch(line) for line in LISTS.read_text().splitlines())


def test_each_list_is_one_the_settings_accept() -> None:
    # No mark of the environment's, whose workspace the list would leave out.
    marks = {
        "fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 0,
        "fastpath_heartbeat_mark_workspaces": "", "fastpath_heartbeat_mark_percent": 0,
        "fastpath_not_streaming_percent": 0,
        "fastpath_messages_percent": 0,
        "fastpath_edge_settles": False,
        "fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 0,
        "fastpath_edge_settle_not_streaming": False,
        "fastpath_edge_settle_messages": False,
        "fastpath_edge_heartbeats": False,
        "fastpath_edge_heartbeat_workspaces": "", "fastpath_edge_heartbeat_percent": 0,
    }
    for name, value in _assignments().items():
        if "MARK" not in name and name not in {"TR_FASTPATH_NOT_STREAMING_PERCENT", "TR_FASTPATH_MESSAGES_PERCENT"}:
            Settings(_env_file=None, environment="test", **{**marks, FIELDS[name]: value})  # type: ignore[call-arg, arg-type]


# Whom async settle shadows, which no marked workspace may be among.
SHADOWED = "TR_ASYNC_SETTLE_SHADOW_WORKSPACES"


@functools.cache
def code_of(script: str) -> str:
    """A deploy script as Bash itself reads it back: none of its remarks, wherever
    they stand, and each array on a line of its own. Nothing of it runs."""
    return subprocess.run(  # noqa: S603
        ["bash", "-c", f"read_back() {{\n{script}\n}}\ndeclare -f read_back"],  # noqa: S607
        check=True, capture_output=True, text=True, encoding="utf-8").stdout


ARRAY = re.compile(r"^ *(?:(?:declare|readonly|typeset)(?: -\w+)* )?ENV_VARS=(?=\()", re.M)


def _array_in(code: str) -> slice:
    """Where the one array of settings is in what code_of read: to the first line
    that ends it by Bash's own parser, for a value in quotes may be of many."""
    [head] = ARRAY.finditer(code)
    for end in re.finditer(r"\)(?=;?$)", code[head.end():], re.M):
        array = slice(head.end(), head.end() + end.end())
        if subprocess.run(["bash", "-nc", f"given={code[array]}"], capture_output=True, check=False).returncode == 0:  # noqa: S603, S607
            return array
    raise AssertionError("no end of ENV_VARS")


# A variable and nothing else; what Bash runs, or makes of more than a variable's
# value, with what may be its end; and what it fills in by itself.
PLAIN = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
MADE = {"$(": ")", "${": "}", "<(": ")", ">(": ")", "`": "`"}
GIVEN = re.compile(r"\$[0-9@*#?$!-]")
LITERAL = re.compile(r"'[^']*'|\$'(?:\\.|[^'\\])*'", re.S)


def _made_at(text: str, start: int) -> str:
    """What Bash makes something of at start, as it is written: to the first end
    of it by which Bash's own parser has it whole. Nothing of it runs."""
    end = MADE["`" if text[start] == "`" else text[start:start + 2]]
    at = start
    while (at := text.find(end, at + 1)) > 0:
        whole = text[start:at + 1]
        if subprocess.run(["bash", "-nc", f": {whole}"], capture_output=True, check=False).returncode == 0:  # noqa: S603, S607
            return whole
    raise AssertionError(f"no end of {text[start:start + 40]!r}")


@functools.cache
def env_vars_of(rollout: str) -> tuple[tuple[str, str], ...]:
    """The settings of rollout.sh's ENV_VARS, each name with its value, as Bash
    itself reads them, however the script lays them out, quotes them or remarks
    on them. Where Bash puts a variable in there is `${NAME}`, and where it leaves
    a dollar sign or a backquote as it is, one after a backslash. What would run,
    or does more to a variable than put it in, is as it is written, and does not."""
    code = code_of(rollout)
    array = code[_array_in(code)]
    names, made, read = set(), [], []
    at, quoted = 0, False
    while at < len(array):
        if not quoted and (literal := LITERAL.match(array, at)):
            one = literal[0]
        elif array[at] == "\\":
            one = array[at:at + 2]
        elif plain := PLAIN.match(array, at):
            one = plain[0]
            names.add(plain[1] or plain[2])
        elif array[at] == "`" or array[at:at + 2] in (("$(", "${") if quoted else MADE) or GIVEN.match(array, at):
            given = GIVEN.match(array, at)
            made.append(given[0] if given else _made_at(array, at))
            read.append(f"\ue000{len(made) - 1}\ue001")
            at += len(made[-1])
            continue
        else:
            one = array[at]
            quoted ^= one == '"'
        read.append(one)
        at += len(one)
    # Each variable has its own name for a value, which nothing else says so.
    values = "".join(f"{name}='\ue002{name}\ue003'; " for name in sorted(names))
    said = subprocess.run(  # noqa: S603
        ["bash", "-fc", f"{values}given={''.join(read)}; printf '%s\\0' \"${{given[@]}}\""],  # noqa: S607
        check=True, capture_output=True, text=True, encoding="utf-8").stdout
    said = re.sub(r"[$`]", r"\\\g<0>", said).replace("\ue002", "${").replace("\ue003", "}")
    said = re.sub("\ue000([0-9]+)\ue001", lambda one: made[int(one[1])], said)
    settings = [setting.partition("=") for setting in said.split("\0")[:-1]]
    assert settings and all(name and equals for name, equals, _ in settings), settings
    return tuple((name, value) for name, _, value in settings)


@pytest.mark.parametrize("written", [
    'ENV_VARS=(\n  "A=1"\n  "B=${B}"\n  "C=https://c.test/#d"\n  \'D={"e": [1, 2]}\'\n)\n',
    'ENV_VARS=(  # NO=1 comes with a later step\n  "A=1"  # not NO=2\n  # "NO=3"\n  "B=${B}"\n'
    '  "C=https://c.test/#d" "D={\\"e\\": [1, 2]}"\n)  # "NO=4"\n',
    """declare -a ENV_VARS=(A=1 B=$B C=https://c.test/#d D='{"e": [1, 2]}')\n""",
    """ENV_VARS=("A"=1 \\\n  B="${B}" "C=https:"//c.test/#d D=\\{\\"e\\":\\ [1,\\ 2]})\n""",
    'ENV_VARS=({A=1,B="${B}"} C=https://c.test/#d \'D={"e": [1, 2]}\')\n',
])
def test_the_settings_are_read_as_bash_reads_them(written: str) -> None:
    around = "#!/usr/bin/env bash\n# ENV_VARS=(NO=5)\nset -euo pipefail\n" + written + 'deploy "${ENV_VARS[@]}"  # NO=6\n'
    assert env_vars_of(around) == (("A", "1"), ("B", "${B}"), ("C", "https://c.test/#d"), ("D", '{"e": [1, 2]}'))
    assert "NO=" not in code_of(around)
    again = _in_other_words(around, "(  # NO=7\n", '  "{name}"="{value}"  # NO=8\n')
    assert '  "B"="${B}"  # NO=8\n' in again and "NO=" not in code_of(again)


@pytest.mark.parametrize(("written", "value"), [
    ('"A=${B}"', "${B}"), ('A="$B"', "${B}"), ("A=x${B}y$C", "x${B}y${C}"),
    # Which no router gets the value of.
    ("'A=${B}'", r"\${B}"), (r'"A=\${B}"', r"\${B}"), ("A='$B'", r"\$B"), ("A=${B}'${B}'", r"${B}\${B}"),
    # And what is more than a variable stays for the reader to refuse, or to know.
    ('"A=${B:-300}"', "${B:-300}"), ('"A=$(date)"', "$(date)"), ('"A=`date`"', "`date`"), ('"A=${#B}$1"', "${#B}$1"),
    # In quotes or not, to its own end and no further.
    ("A=$(date +%s)", "$(date +%s)"), ("A=`date +%s`", "`date +%s`"), ("A=x$(date +%s)y${B}", "x$(date +%s)y${B}"),
    ("A=${B:-a b}", "${B:-a b}"), ("A=${B:-{c,d}}", "${B:-{c,d}}"), ("A=$((1 + (2 * 3)))", "$((1 + (2 * 3)))"),
    ('"A=$(echo "x)" | tr -d "(")z"', '$(echo "x)" | tr -d "(")z'), ("A=$(echo ')' $(date))$B", "$(echo ')' $(date))${B}"),
    ("A=<(date)", "<(date)"), ('"A=<(date)"', "<(date)"), ("A=$?$$", "$?$$"),
    # Over lines of its own, one of which ends as an array does.
    ("A='[\n  1\n]'", "[\n  1\n]"), ("A='(\n${B})\n)'", "(\n\\${B})\n)"), ('"A=(\n$B);\n)"', "(\n${B});\n)"),
    ("'A=$(date)`'", r"\$(date)\`"), (r'"A=\$(date)\`"', r"\$(date)\`"), ("""A="it's $B"'$('""", r"it's ${B}\$("), (r"A=$'\'$B'$B", r"'\$B${B}"),
])
def test_a_variable_is_put_in_only_where_bash_does_so(written: str, value: str) -> None:
    """And nothing of it runs, whatever else is beside it."""
    script = f"set -euo pipefail\nENV_VARS=(BEFORE=1 {written} AFTER=2)\n"
    assert env_vars_of(script) == (("BEFORE", "1"), ("A", value), ("AFTER", "2"))
    again = _in_other_words(script, "(  # in other words\n", ' "{name}={value}"\n')
    assert env_vars_of(again) == (("BEFORE", "1"), ("A", value), ("AFTER", "2"))


def test_nothing_of_a_deploy_script_runs_when_it_is_read(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    for written in (f"A=$(touch {ran})", f'"A=$(touch {ran})"', f"A=`touch {ran}`", f'"A=`touch {ran}`"', f"A=<(touch {ran})",
                    f"A=>(touch {ran})", f"A=${{B:-$(touch {ran})}}", f'"A=${{B:=$(touch {ran})}}"', f"A=$(($(touch {ran}; echo 1)))"):
        assert env_vars_of(f"touch {ran}\nENV_VARS=({written})\n") == (("A", written.strip('"').removeprefix("A=")),)
        assert not ran.exists(), written


def _every_region() -> dict[str, str]:
    """What rollout.sh gives every region's router for the fast path, with the
    lists in it, and whom async settle shadows: the lines of their own alone, and
    each name once."""
    lines = [(name, value) for name, value in env_vars_of(ROLLOUT.read_text(encoding="utf-8"))
             if re.fullmatch(rf"TR_FASTPATH_[A-Z0-9_]+|{SHADOWED}", name)]
    values = dict(lines)
    assert len(values) == len(lines)
    lists = _assignments()
    deployed = {name: lists[name] if value == f"${{{name}}}" else value for name, value in values.items()}
    # A literal, or a list of fastpath_lists.sh, whole: nothing that a shell makes.
    assert not [name for name, value in deployed.items() if "$" in value or "`" in value]
    return deployed


def _in_quotes(value: str) -> str:
    """A value of env_vars_of as double quotes have it: what Bash makes something of stays as it is."""
    out, at = "", 0
    while at < len(value):
        if value[at:at + 2] in ("\\$", "\\`"):
            one = value[at:at + 2]
        elif value[at] == "`" or value[at:at + 2] in ("$(", "${"):
            one = _made_at(value, at)
        else:
            one = value[at]
            out += "\\" * (one in '"\\')
        out += one
        at += len(one)
    return out


def _in_other_words(rollout: str, start: str, one: str) -> str:
    """The script with the same settings in an array that begins so and has each
    of them so, however the script itself has them."""
    array = start + "".join(one.format(name=name, value=_in_quotes(value)) for name, value in env_vars_of(rollout)) + ")"
    code = code_of(rollout)
    at = _array_in(code)
    respelled = code[:at.start] + array + code[at.stop:]
    assert env_vars_of(respelled) == env_vars_of(rollout)
    return respelled


def _with(rollout: str, values: dict[str, str]) -> str:
    """The script with these values in place of its own, each of a setting that it has once."""
    code = code_of(rollout)
    at, settings = _array_in(code), env_vars_of(rollout)
    assert sorted(name for name, _ in settings if name in values) == sorted(values)
    array = "".join(f' "{name}={_in_quotes(values.get(name, value))}"' for name, value in settings)
    return f"{code[:at.start]}({array}){code[at.stop:]}"


def _json_over_lines(rollout: str) -> str:
    """The script with each setting that is JSON over lines of its own, which to a
    router is the same, and with two of its own that no router reads."""
    code = code_of(rollout)
    at = _array_in(code)
    laid_out = [("TR_OF_THIS_TEST_ALONE", "[\n  (1),\n  {}\n)")]
    for name, value in (("TR_OF_THIS_TEST_IN_JSON", '{"us": "us-east4,us-central1", "eu": ["[a]", "{b,\\n}"]}'), *env_vars_of(rollout)):
        try:
            of = json.loads(value)
        except json.JSONDecodeError:
            of = None
        laid_out.append((name, json.dumps(of, indent=1) if isinstance(of, (list, dict)) else value))
    more = code[:at.start] + "(" + "".join(f' "{name}={_in_quotes(value)}"' for name, value in laid_out) + ")" + code[at.stop:]
    assert env_vars_of(more) == tuple(laid_out)
    return more


@pytest.fixture(params=["", "each name in quotes of its own, among remarks", "the array on a line of its own", "JSON over lines of its own"])
def rollout(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """rollout.sh, and as Bash would read it no other way: what these tests hold
    is what a router gets, not how the script spells it."""
    text = ROLLOUT.read_text(encoding="utf-8")
    if request.param:
        text = _json_over_lines(text) if request.param.startswith("JSON") else _in_other_words(text, *{
            "each name in quotes of its own, among remarks":
                ("(  # what a router gets\n", '  "{name}"="{value}"  # and not "{name}=0"\n'),
            "the array on a line of its own": ("\\\n(", ' "{name}={value}"'),
        }[request.param])
        (tmp_path / "rollout.sh").write_text(text, encoding="utf-8")
        monkeypatch.setitem(globals(), "ROLLOUT", tmp_path / "rollout.sh")
    return text


def _every_region_with_the_plan_on() -> dict[str, str]:
    """As once steps 8 to 15 and 17 have all, whichever size or switch is
    deployed now: a way back or a later step starts from there."""
    return (
        _every_region()
        | {f"TR_FASTPATH_{name}": "true" for name in (
            "FULL_RECORD", "HEARTBEAT_FIELDS", "HEARTBEAT_RULES", "MARKED_SETTLES", "SETTLE_FOLLOWUPS",
            "MARKED_HEARTBEATS", "EDGE_SETTLES", "EDGE_HEARTBEATS", "EDGE_SETTLE_NOT_STREAMING",
            "EDGE_SETTLE_MESSAGES",
        )}
        | {
            "TR_FASTPATH_SETTLE_MARK_WORKSPACES": "",
            "TR_FASTPATH_SETTLE_MARK_PERCENT": "100",
            "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES": "",
            "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "100",
            "TR_FASTPATH_NOT_STREAMING_PERCENT": "100",
            "TR_FASTPATH_MESSAGES_PERCENT": "100",
            "TR_FASTPATH_EDGE_SETTLE_PERCENT": "100",
            "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT": "100",
        }
    )


def _start_with(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> Settings:
    """Start Settings from an explicit fast-path environment, independent of host env."""
    with monkeypatch.context() as patch:
        for name in list(os.environ):
            if name.upper().startswith(("TR_FASTPATH_", "TR_ASYNC_SETTLE_")):
                patch.delenv(name)
        for name, value in values.items():
            patch.setenv(name, value)
        for name in ("TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION"):
            patch.setenv(name, "true")
        return Settings(_env_file=None, environment="test", storage_backend="spanner-clickhouse")  # type: ignore[call-arg]


def _check_deployed_marks_and_step_sizes(
    monkeypatch: pytest.MonkeyPatch, rollout: str,
) -> tuple[dict[str, str], Settings]:
    """Size-independent checks of rollout.sh and fastpath_lists.sh, and of each
    step's own sizes starting from its own baseline."""
    deployed = _every_region()
    lists = _assignments()
    # Each list reaches a router as it is written, and so does whom async settle shadows.
    for name in (
        "TR_FASTPATH_SETTLE_MARK_WORKSPACES",
        "TR_FASTPATH_SETTLE_MARK_PERCENT",
        "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES",
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT",
        "TR_FASTPATH_NOT_STREAMING_PERCENT",
        "TR_FASTPATH_MESSAGES_PERCENT",
    ):
        assert deployed[name] == lists[name], name
    assert SHADOWED in deployed
    for name in (
        "TR_FASTPATH_FULL_RECORD",
        "TR_FASTPATH_MARKED_SETTLES",
        "TR_FASTPATH_SETTLE_FOLLOWUPS",
        "TR_FASTPATH_HEARTBEAT_RULES",
        "TR_FASTPATH_MARKED_HEARTBEATS",
    ):
        assert deployed[name] == "true", name
    assert deployed["TR_FASTPATH_EDGE_SETTLES"] == "true"
    assert "TR_FASTPATH_EDGE_SETTLE_WORKSPACES" not in deployed
    # Nor anywhere else in the script, in any quoting or case.
    script = code_of(rollout)
    assert not re.findall(r"TR_FASTPATH_EDGE_SETTLE_WORKSPACES", script, re.I)
    # Steps 13 and 14: the same of second-marked heartbeats.
    assert deployed["TR_FASTPATH_EDGE_HEARTBEATS"] == "true"
    assert not re.findall(r"TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES", script, re.I)
    # Each is named nowhere else in the script, in any case, but by its own
    # element of the array, which names it twice if it gives a list: what is read
    # here is what a router gets. Whatever sets it for a region of its own, adds
    # to its variable (`NAME+=`), exports it, or reads it into another, would
    # name it once more.
    for name in deployed:
        named = re.findall(rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])", script, re.I)
        assert len(named) == (2 if name in lists else 1), (name, named)
    assert not re.findall(r"^\s*ENV_VARS\+=.*(?:TR_FASTPATH_|TR_ASYNC_SETTLE_)", script, re.I | re.M)
    # The edge's settles need async settle admitted, as every region has it.
    given = env_vars_of(rollout)
    for name in ("TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION"):
        assert [value for one, value in given if one == name] == ["true"], name
    settings = _start_with(monkeypatch, deployed)
    assert settings.fastpath_marked_settles and settings.fastpath_settle_followups
    assert settings.fastpath_heartbeat_rules and settings.fastpath_marked_heartbeats
    assert settings.fastpath_edge_settles and settings.async_settle_admission_enabled
    assert not settings.fastpath_edge_settle_workspace_ids
    assert str(settings.fastpath_edge_settle_percent) == deployed["TR_FASTPATH_EDGE_SETTLE_PERCENT"]
    assert settings.fastpath_edge_heartbeats
    assert not settings.fastpath_edge_heartbeat_workspace_ids
    assert str(settings.fastpath_edge_heartbeat_percent) == deployed["TR_FASTPATH_EDGE_HEARTBEAT_PERCENT"]
    assert str(settings.fastpath_settle_mark_percent) == lists["TR_FASTPATH_SETTLE_MARK_PERCENT"]
    assert settings.fastpath_settle_mark_workspace_ids == frozenset(
        part.strip() for part in lists["TR_FASTPATH_SETTLE_MARK_WORKSPACES"].split(",") if part.strip())
    assert str(settings.fastpath_heartbeat_mark_percent) == lists["TR_FASTPATH_HEARTBEAT_MARK_PERCENT"]
    assert settings.fastpath_heartbeat_mark_workspace_ids == frozenset(
        part.strip() for part in lists["TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES"].split(",") if part.strip())
    assert str(settings.fastpath_not_streaming_percent) == lists["TR_FASTPATH_NOT_STREAMING_PERCENT"]
    assert settings.fastpath_edge_settle_not_streaming is (deployed["TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"] == "true")
    assert str(settings.fastpath_messages_percent) == lists["TR_FASTPATH_MESSAGES_PERCENT"]
    assert settings.fastpath_edge_settle_messages is (deployed["TR_FASTPATH_EDGE_SETTLE_MESSAGES"] == "true")
    assert settings.async_settle_shadow_workspace_ids == frozenset(
        part.strip() for part in deployed[SHADOWED].split(",") if part.strip())
    for workspace in settings.fastpath_settle_mark_workspace_ids:
        assert settings.fastpath_covers(workspace)
    for workspace in settings.fastpath_heartbeat_mark_workspace_ids:
        assert settings.fastpath_covers(workspace) and settings.fastpath_marks_settles_of(workspace)
    # Step 8's sizes: set step 8 and every later step's settings explicitly.
    step_8_base = deployed | {
        "TR_FASTPATH_SETTLE_MARK_WORKSPACES": "",
        "TR_FASTPATH_EDGE_SETTLE_PERCENT": "0",
        "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES": "",
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "0",
        "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT": "0",
        "TR_FASTPATH_NOT_STREAMING_PERCENT": "0",
        "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING": "false",
        "TR_FASTPATH_MESSAGES_PERCENT": "0",
        "TR_FASTPATH_EDGE_SETTLE_MESSAGES": "false",
    }
    for percent in (0, 10, 50, 100):
        s8 = _start_with(monkeypatch, step_8_base | {"TR_FASTPATH_SETTLE_MARK_PERCENT": str(percent)})
        assert s8.fastpath_settle_mark_percent == percent and not s8.fastpath_settle_mark_workspace_ids
    # Step 11's sizes: set step 11 and every later step's settings explicitly
    # (docs/runbooks/fastpath-deploy.md, "Answering settles").
    step_11_base = deployed | {
        "TR_FASTPATH_SETTLE_MARK_WORKSPACES": "",
        "TR_FASTPATH_SETTLE_MARK_PERCENT": "100",
        "TR_FASTPATH_EDGE_SETTLES": "true",
        "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES": "",
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "0",
        "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT": "0",
        "TR_FASTPATH_NOT_STREAMING_PERCENT": "0",
        "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING": "false",
        "TR_FASTPATH_MESSAGES_PERCENT": "0",
        "TR_FASTPATH_EDGE_SETTLE_MESSAGES": "false",
    }
    for percent in (0, 10, 50, 100):
        sized = _start_with(monkeypatch, step_11_base | {"TR_FASTPATH_EDGE_SETTLE_PERCENT": str(percent)})
        assert sized.fastpath_edge_settle_percent == percent and not sized.fastpath_edge_settle_workspace_ids
    # Step 17's sizes and answers: set step 8 and step 11 at 100 and step 17 explicitly.
    step_17_base = step_11_base | {"TR_FASTPATH_EDGE_SETTLE_PERCENT": "100"}
    for percent in (0, 10, 25, 50, 100):
        ns_sized = _start_with(monkeypatch, step_17_base | {"TR_FASTPATH_NOT_STREAMING_PERCENT": str(percent)})
        assert ns_sized.fastpath_not_streaming_percent == percent and not ns_sized.fastpath_edge_settle_not_streaming
    ns_answering = _start_with(
        monkeypatch,
        step_17_base | {"TR_FASTPATH_NOT_STREAMING_PERCENT": "100", "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING": "true"},
    )
    assert ns_answering.fastpath_not_streaming_percent == 100 and ns_answering.fastpath_edge_settle_not_streaming
    # Step 15's sizes and answers: set step 8 and step 11 at 100 and step 15 explicitly.
    for percent in (0, 10, 25, 50, 100):
        msg_sized = _start_with(monkeypatch, step_17_base | {"TR_FASTPATH_MESSAGES_PERCENT": str(percent)})
        assert msg_sized.fastpath_messages_percent == percent and not msg_sized.fastpath_edge_settle_messages
    msg_answering = _start_with(
        monkeypatch,
        step_17_base | {"TR_FASTPATH_MESSAGES_PERCENT": "100", "TR_FASTPATH_EDGE_SETTLE_MESSAGES": "true"},
    )
    assert msg_answering.fastpath_messages_percent == 100 and msg_answering.fastpath_edge_settle_messages
    return deployed, settings


def test_the_deployed_marks_are_ones_the_settings_start_with(monkeypatch: pytest.MonkeyPatch, rollout: str) -> None:
    """The switches that a mark needs are on in every region, literals, whoever is
    marked, and together with the lists they are settings that a router starts with:
    each workspace marked is one that the pilot covers and async settle does not
    shadow (docs/design/fast-admission-terminals.md section 4.1)."""
    deployed, settings = _check_deployed_marks_and_step_sizes(monkeypatch, rollout)
    # Step 17's images: a request with an image can get a ticket as one without can.
    assert [value for name, value in env_vars_of(rollout) if name == "TR_ASYNC_SETTLE_IMAGE_INPUT"] == ["true"]
    # And its settle may say which app, client and times the request had.
    assert [value for name, value in env_vars_of(rollout) if name == "TR_ASYNC_SETTLE_ACTIVITY"] == ["true"]
    # Step 11: the edge answers the marked settles of every workspace, none of
    # them by name, but for the hundredth that Python answers and it compares.
    assert deployed["TR_FASTPATH_EDGE_SETTLE_PERCENT"] == "100"
    # Step 14: and their second-marked heartbeats, but for a hundredth of the streams.
    assert deployed["TR_FASTPATH_EDGE_HEARTBEAT_PERCENT"] == "100"
    assert settings.fastpath_edge_settle_percent == 100
    # Step 17: and the marked settles of requests that do not stream, but for a
    # hundredth of its own.
    assert deployed["TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"] == "true"
    assert settings.fastpath_edge_settle_not_streaming
    # Step 15: and those of /v1/messages, but for a hundredth of its own.
    assert deployed["TR_FASTPATH_EDGE_SETTLE_MESSAGES"] == "true"
    assert settings.fastpath_edge_settle_messages


# Settings that rollout.sh sets for production/secret-backed services and that
# have nothing to do with edge_heartbeats: overridden only so Settings loads
# under environment="test" without live Secret Manager secrets.
_STEP14_TEST_OVERRIDES = {
    "TR_ENVIRONMENT": "test",
    "TR_STORAGE_BACKEND": "spanner-clickhouse",
    "TR_TURNSTILE_MODE": "off",
    "TR_GIFT_CARD_SALES_ENABLED": "false",
    "TR_VERIFF_ENABLED": "false",
}
_STEP14_TEST_DELETED = frozenset({"TR_RATE_LIMIT_CLIENT_IP_MODE"})


class _Read:
    """Settings that keep the name of each variable whose field is read, also by
    a property or a method of theirs and by a function that is handed them."""

    def __init__(self, settings: Settings) -> None:
        self.__dict__.update(of=settings, names=set())

    def __getattr__(self, name: str) -> Any:
        # A list of workspaces is kept, once it is read, beside the field that has its text.
        field = name.removeprefix("_").replace("_workspace_ids", "_workspaces") if name.startswith("_") else name
        if field in Settings.model_fields:
            self.names.add(f"TR_{field.upper()}")
        else:
            one = getattr(Settings, name, None)
            if isinstance(one, property) and one.fget is not None:
                return one.fget(self)
            if inspect.isfunction(one):
                return types.MethodType(one, self)
        return getattr(self.of, name)


def settings_of_the_heartbeats_answers() -> set[str]:
    """What the publisher reads to say whose heartbeats the edge answers, where
    nothing withholds them: each setting that could, and whose they are."""
    read = _Read(Settings.model_construct(fastpath_edge_heartbeats=True, fastpath_edge_heartbeat_percent=100))
    assert edge_policy_publisher.edge_heartbeats(cast(Settings, read)) == {"fastpath_edge_heartbeats": {"answer_percent": 100}}
    return read.names - {"TR_FASTPATH_EDGE_HEARTBEAT_PERCENT", "TR_FASTPATH_EDGE_HEARTBEATS"}


def _edge_heartbeats_for_rollout(
    rollout_text: str, monkeypatch: pytest.MonkeyPatch, percent: int,
) -> dict[str, Any]:
    """Load the real Settings from rollout_text's ENV_VARS (preserving every
    variable's exact letter case), with step 14 enabled at `percent`, and
    return edge_policy_publisher.edge_heartbeats(settings)."""
    for name in list(os.environ):
        if name.upper().startswith("TR_"):
            monkeypatch.delenv(name)
    looked_at = settings_of_the_heartbeats_answers()
    assert {"TR_READ_ONLY", "TR_MAX_REQUEST_BODY_BYTES", "TR_REQUEST_BODY_READ_TIMEOUT_SECONDS"} < looked_at
    assert looked_at.isdisjoint(set(_STEP14_TEST_OVERRIDES) | _STEP14_TEST_DELETED)

    script = code_of(rollout_text)
    entries = env_vars_of(rollout_text)
    # No duplicate keys in ENV_VARS even across different letter cases.
    assert len({key.upper() for key, _ in entries}) == len(entries)
    literal = [(key, value) for key, value in entries if "$" not in value and "`" not in value]
    for name in looked_at:
        # Case-insensitive: any reference anywhere in rollout.sh must be at most
        # one literal entry in ENV_VARS (catching ENV_VARS+=, secrets, or ${VAR}).
        mentions = re.findall(rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])", script, re.I)
        in_env = [value for key, value in literal if key.upper() == name]
        assert len(mentions) == len(in_env) <= 1, (name, mentions, in_env)

    # Give the real Settings loader every literal ENV_VARS entry in its exact letter case.
    for key, value in literal:
        if key.upper() in _STEP14_TEST_DELETED:
            continue
        monkeypatch.setenv(key, value)
    for key, value in _STEP14_TEST_OVERRIDES.items():
        monkeypatch.setenv(key, value)
    for name, value in _every_region_with_the_plan_on().items():
        monkeypatch.setenv(name, value)
    for of in ("SETTLE", "HEARTBEAT"):
        monkeypatch.setenv(f"TR_FASTPATH_{of}_MARK_PERCENT", "100")
    monkeypatch.setenv("TR_FASTPATH_EDGE_HEARTBEAT_PERCENT", str(percent))
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    return edge_policy_publisher.edge_heartbeats(settings)


@pytest.mark.parametrize("percent", [10, 50, 100])
def test_a_size_of_step_14_is_published_with_the_settings_that_a_deploy_gives(
    monkeypatch: pytest.MonkeyPatch, rollout: str, percent: int,
) -> None:
    """The publisher withholds the heartbeats' answers under some settings.
    Handing rollout.sh's ENV_VARS to the real Settings loader confirms none of
    them withholds a step 14 size."""
    assert _edge_heartbeats_for_rollout(rollout, monkeypatch, percent) == {
        "fastpath_edge_heartbeats": {"answer_percent": percent},
    }


@pytest.mark.parametrize("line", [
    '  "tr_read_only=true"',
    "  'Tr_Read_Only=true'",
    '  "tr_max_request_body_bytes=1024"',
    '  "tr_request_body_read_timeout_seconds=10"',
])
def test_a_withholding_setting_in_any_case_in_rollout_withholds_step_14(
    monkeypatch: pytest.MonkeyPatch, rollout: str, line: str,
) -> None:
    """A withholding setting written in lowercase or mixed case in rollout.sh is
    recognized by the real Settings loader and caught by the deploy test."""
    base = code_of(rollout)
    more, arrays = re.subn(r"\bENV_VARS=\(", lambda head: f"{head[0]}{line} ", base)
    assert arrays == 1 and len(env_vars_of(more)) == len(env_vars_of(rollout)) + 1
    assert _edge_heartbeats_for_rollout(more, monkeypatch, 10) == {"fastpath_edge_heartbeats": {}}
    # Adding it outside ENV_VARS (via ENV_VARS+=) is also refused.
    appended = base + '\nENV_VARS+=("tr_read_only=true")\n'
    with pytest.raises(AssertionError, match="TR_READ_ONLY"):
        _edge_heartbeats_for_rollout(appended, monkeypatch, 10)


WAY_BACK_CASES = [
    (
        r"^4\. Set `TR_FASTPATH_MARKED_HEARTBEATS=false`.*?(?=^5\. )",
        {"TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES": "", "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "0"},
        ("TR_FASTPATH_EDGE_HEARTBEATS",),
    ),
    (
        r"^5\. A router does not start with.*?(?=\s+in `scripts/deploy/rollout\.sh`)",
        {
            "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES": "",
            "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "0",
            "TR_FASTPATH_SETTLE_MARK_WORKSPACES": "",
            "TR_FASTPATH_SETTLE_MARK_PERCENT": "0",
            "TR_FASTPATH_NOT_STREAMING_PERCENT": "0",
            "TR_FASTPATH_MESSAGES_PERCENT": "0",
        },
        ("TR_FASTPATH_EDGE_SETTLES", "TR_FASTPATH_MARKED_HEARTBEATS", "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING",
         "TR_FASTPATH_EDGE_SETTLE_MESSAGES"),
    ),
]


@pytest.mark.parametrize(("step", "cleared_marks", "refused"), WAY_BACK_CASES, ids=["step-12", "step-8"])
def test_a_way_back_leaves_settings_that_a_router_starts_with(
    monkeypatch: pytest.MonkeyPatch, step: str, cleared_marks: dict[str, str], refused: tuple[str, ...],
) -> None:
    """The runbook names every switch that goes off with the marks, or before
    them: one left on is refused at the start, in every region."""
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    [text] = re.findall(step, runbook, re.M | re.S)
    off = set(re.findall(r"`(TR_FASTPATH_[A-Z_]+)(?:=false)?`", text))
    assert set(refused) < off
    for name in list(os.environ):
        if name.upper().startswith(("TR_FASTPATH_", "TR_ASYNC_SETTLE_")):
            monkeypatch.delenv(name)
    # Steps 11 and 14 have stops of their own, which are no "false".
    stopped = {f"TR_FASTPATH_EDGE_{of}_{what}": value for of in ("SETTLE", "HEARTBEAT")
               for what, value in (("PERCENT", "0"), ("WORKSPACES", ""))}
    for of in ("SETTLE", "HEARTBEAT"):
        its = {name for name in stopped if of in name}
        assert its < off or off.isdisjoint(its)
    for name, value in _every_region_with_the_plan_on().items():
        monkeypatch.setenv(name, stopped.get(name, "false") if name in off else value)
    for name in ("TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION"):
        monkeypatch.setenv(name, "true")
    for name, value in cleared_marks.items():
        monkeypatch.setenv(name, value)

    def start() -> Settings:
        return Settings(_env_file=None, environment="test", storage_backend="spanner-clickhouse")  # type: ignore[call-arg]

    start()
    for name in refused:
        monkeypatch.setenv(name, "true")
        with pytest.raises(ValueError, match="requires? fastpath_"):
            start()
        monkeypatch.setenv(name, "false")


@pytest.mark.parametrize(
    ("step_8", "step_11", "step_12", "step_17", "step_15"),
    # Of steps 17 and 15 the percent, and whether the edge answers.
    [
        pytest.param("0", "0", "0", ("0", "false"), ("0", "false"), id="step8-0"),
        pytest.param("10", "0", "0", ("0", "false"), ("0", "false"), id="step8-10"),
        pytest.param("100", "10", "0", ("0", "false"), ("0", "false"), id="step11-10"),
        pytest.param("100", "50", "0", ("0", "false"), ("0", "false"), id="step11-50"),
        pytest.param("100", "100", "0", ("0", "false"), ("0", "false"), id="step11-100"),
        pytest.param("100", "100", "10", ("0", "false"), ("0", "false"), id="step12-10"),
        pytest.param("100", "100", "50", ("0", "false"), ("0", "false"), id="step12-50"),
        pytest.param("100", "100", "100", ("0", "false"), ("0", "false"), id="step12-100"),
        pytest.param("100", "100", "0", ("10", "false"), ("0", "false"), id="step17-10"),
        pytest.param("100", "100", "10", ("50", "false"), ("0", "false"), id="step17-50"),
        pytest.param("100", "100", "100", ("100", "false"), ("0", "false"), id="step17-100-off"),
        pytest.param("100", "100", "100", ("100", "true"), ("0", "false"), id="step17-100-on"),
        pytest.param("100", "100", "100", ("25", "false"), ("25", "false"), id="step15-and-17-25"),
        # Neither of the two steps waits for the other.
        pytest.param("100", "100", "100", ("0", "false"), ("10", "false"), id="step15-10"),
        pytest.param("100", "100", "100", ("10", "false"), ("50", "false"), id="step15-50"),
        pytest.param("100", "100", "100", ("0", "false"), ("100", "false"), id="step15-100-off"),
        pytest.param("100", "100", "100", ("0", "false"), ("100", "true"), id="step15-100-on"),
        pytest.param("100", "100", "100", ("100", "true"), ("100", "true"), id="step15-and-17-on"),
    ],
)
def test_the_checks_pass_at_every_deployed_size_of_steps_8_11_12_15_and_17(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step_8: str,
    step_11: str,
    step_12: str,
    step_17: tuple[str, str],
    step_15: tuple[str, str],
) -> None:
    """Changing the deploy files' own texts to any size that the runbook takes
    the fleet through must keep every step-settings check green, whatever size
    the files have now."""
    (not_streaming, answers), (messages, messages_answers) = step_17, step_15
    lists_text = LISTS.read_text(encoding="utf-8")
    for of, percent in (("SETTLE_MARK", step_8), ("HEARTBEAT_MARK", step_12), ("NOT_STREAMING", not_streaming), ("MESSAGES", messages)):
        lists_text, found = re.subn(
            rf'^TR_FASTPATH_{of}_PERCENT="[0-9]+"$', f'TR_FASTPATH_{of}_PERCENT="{percent}"', lists_text, flags=re.M)
        assert found == 1, of
    rollout_text = _with(ROLLOUT.read_text(encoding="utf-8"), {
        "TR_FASTPATH_EDGE_SETTLE_PERCENT": step_11, "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING": answers,
        "TR_FASTPATH_EDGE_SETTLE_MESSAGES": messages_answers})
    tmp_lists = tmp_path / "fastpath_lists.sh"
    tmp_rollout = tmp_path / "rollout.sh"
    tmp_lists.write_text(lists_text, encoding="utf-8")
    tmp_rollout.write_text(rollout_text, encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "LISTS", tmp_lists)
    monkeypatch.setattr(sys.modules[__name__], "ROLLOUT", tmp_rollout)

    deployed, settings = _check_deployed_marks_and_step_sizes(monkeypatch, rollout_text)
    assert deployed["TR_FASTPATH_SETTLE_MARK_PERCENT"] == step_8
    assert deployed["TR_FASTPATH_EDGE_SETTLE_PERCENT"] == step_11
    assert deployed["TR_FASTPATH_HEARTBEAT_MARK_PERCENT"] == step_12
    assert deployed["TR_FASTPATH_NOT_STREAMING_PERCENT"] == not_streaming
    assert deployed["TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"] == answers
    assert str(settings.fastpath_not_streaming_percent) == not_streaming
    assert settings.fastpath_edge_settle_not_streaming is (answers == "true")
    assert deployed["TR_FASTPATH_MESSAGES_PERCENT"] == messages
    assert deployed["TR_FASTPATH_EDGE_SETTLE_MESSAGES"] == messages_answers
    assert str(settings.fastpath_messages_percent) == messages
    assert settings.fastpath_edge_settle_messages is (messages_answers == "true")
    test_each_list_is_one_the_settings_accept()
    test_the_deployed_marks_are_in_the_one_spelling_that_the_worker_copies()
    test_a_size_of_step_14_is_published_with_the_settings_that_a_deploy_gives(monkeypatch, rollout_text, 10)
    for step_re, cleared_marks, refused in WAY_BACK_CASES:
        test_a_way_back_leaves_settings_that_a_router_starts_with(monkeypatch, step_re, cleared_marks, refused)
    test_stopping_the_settle_marks_stops_what_needs_them_too(monkeypatch)
    test_stopping_the_settles_answers_stops_what_needs_them_too(tmp_path, monkeypatch)


def test_stopping_the_settles_answers_stops_what_needs_them_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Step 11's stop is done in a hurry as the runbook has it: its lines go into
    ENV_VARS, and nothing else is thought of. Whichever later step's answers are on
    by then, a router starts with that, and answers for none of them; with any one
    of its lines left out it does not start."""
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = runbook.split("\n## Answering settles\n", 1)[1].split("\n## ", 1)[0]
    [lines] = re.findall(r"^```text\n(.*?)^```$", section.split("**To stop**", 1)[1], flags=re.M | re.S)
    said = dict(env_vars_of(f"ENV_VARS=(\n{lines})\n"))
    lists_text = LISTS.read_text(encoding="utf-8")
    for of in ("SETTLE_MARK", "NOT_STREAMING", "MESSAGES"):
        lists_text, found = re.subn(
            rf'^TR_FASTPATH_{of}_PERCENT="[0-9]+"$', f'TR_FASTPATH_{of}_PERCENT="100"', lists_text, flags=re.M)
        assert found == 1, of
    answering = {"TR_FASTPATH_EDGE_SETTLE_PERCENT": "100", "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING": "true",
                 "TR_FASTPATH_EDGE_SETTLE_MESSAGES": "true"}
    # Every setting that answers settles, so that a later step's has its line too.
    assert set(said) == set(answering) == {
        f"TR_{name.upper()}" for name in Settings.model_fields
        if re.fullmatch(r"fastpath_edge_settle_(?!workspaces$)\w+", name)}
    rollout_text = ROLLOUT.read_text(encoding="utf-8")
    (tmp_path / "lists").write_text(lists_text, encoding="utf-8")

    def start(values: dict[str, str]) -> Settings:
        (tmp_path / "rollout").write_text(_with(rollout_text, values), encoding="utf-8")
        with monkeypatch.context() as files:
            files.setattr(sys.modules[__name__], "LISTS", tmp_path / "lists")
            files.setattr(sys.modules[__name__], "ROLLOUT", tmp_path / "rollout")
            deployed = _every_region()
        return _start_with(monkeypatch, deployed)

    def answers(settings: Settings) -> tuple[int, bool, bool]:
        return (settings.fastpath_edge_settle_percent, settings.fastpath_edge_settle_not_streaming,
                settings.fastpath_edge_settle_messages)

    assert answers(start(answering)) == (100, True, True)
    stopped = start(answering | said)
    assert answers(stopped) == (0, False, False)
    # The marks stay: only who answers has changed.
    assert (stopped.fastpath_not_streaming_percent, stopped.fastpath_messages_percent) == (100, 100)
    for left_out in set(said) - {"TR_FASTPATH_EDGE_SETTLE_PERCENT"}:
        with pytest.raises(ValueError, match="requires fastpath_edge_settles? .*fastpath_edge_settle_percent of 100"):
            start(answering | said | {left_out: "true"})


def test_stopping_the_settle_marks_stops_what_needs_them_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever is marked when it is done in a hurry, a router starts with what
    the runbook says to set."""
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    [paragraph] = [one for one in runbook.split("\n\n") if one.startswith("To stop, set `TR_FASTPATH_SETTLE_MARK_WORKSPACES`")]
    # What stands before each file is what is set in it.
    text, file, others, other_file, *_ = re.split(r"`scripts/deploy/([\w.]+)`", paragraph)
    assert (file, other_file) == (LISTS.name, ROLLOUT.name)
    switches = dict(re.findall(r"`(TR_\w+)`(?:\s+\w+){1,4}\s+`(\w+)`", others))
    assert switches == {
        "TR_ASYNC_SETTLE_IMAGE_INPUT": "false",
        "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING": "false",
        "TR_FASTPATH_EDGE_SETTLE_MESSAGES": "false",
    }
    stopped = {name: value for names, value in re.findall(r'(.*?)\sto\s`"(\d*)"`', text, re.S)
               for name in re.findall(r"`(TR_\w+)`", names)}
    assert stopped == {f"TR_FASTPATH_{of}_MARK_{what}": value for of in ("SETTLE", "HEARTBEAT")
                       for what, value in (("WORKSPACES", ""), ("PERCENT", "0"))} | {
        "TR_FASTPATH_NOT_STREAMING_PERCENT": "0",
        "TR_FASTPATH_MESSAGES_PERCENT": "0",
    }
    stopped |= switches
    for name in list(os.environ):
        if name.upper().startswith(("TR_FASTPATH_", "TR_ASYNC_SETTLE_")):
            monkeypatch.delenv(name)
    for name, value in _every_region_with_the_plan_on().items():
        monkeypatch.setenv(name, value)
    for name in ("TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION"):
        monkeypatch.setenv(name, "true")
    marked = {"TR_FASTPATH_SETTLE_MARK_WORKSPACES": "", "TR_FASTPATH_SETTLE_MARK_PERCENT": "100",
              "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES": "", "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "100",
              "TR_FASTPATH_NOT_STREAMING_PERCENT": "100", "TR_FASTPATH_MESSAGES_PERCENT": "100",
              **dict.fromkeys(switches, "true")}
    assert set(marked) == set(stopped)

    def start(values: dict[str, str]) -> Settings:
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        return Settings(_env_file=None, environment="test", storage_backend="spanner-clickhouse")  # type: ignore[call-arg]

    def switched(settings: Settings) -> tuple[bool, bool, bool]:
        return (
            settings.async_settle_image_input,
            settings.fastpath_edge_settle_not_streaming,
            settings.fastpath_edge_settle_messages,
        )

    assert switched(start(marked)) == (True, True, True)
    assert switched(start(stopped)) == (False, False, False)
    for one in (
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT",
        "TR_FASTPATH_NOT_STREAMING_PERCENT",
        "TR_FASTPATH_MESSAGES_PERCENT",
    ):
        with pytest.raises(ValueError, match="requires fastpath_settle_mark_percent of 100"):
            start({**stopped, one: "100"})


def test_the_deployed_marks_are_in_the_one_spelling_that_the_worker_copies() -> None:
    """The settle drain's worker is deployed after the routers, and copies the
    marks from a serving router in one spelling alone
    (scripts/deploy/settle_drain_config.py). The router's Settings takes more:
    a space after a comma, a comma at the end. A list written so would deploy
    the routers and then stop the worker's deploy, with the routers marking by
    a list that the worker does not count by: it fails here instead. Step 12's
    heartbeat mark settings are held to the same one accepted spelling."""
    forms = runpy.run_path(str(ROOT / "scripts" / "deploy" / "settle_drain_config.py"))["OPTIONAL_COPIED_MARKS"]
    assert set(forms) == {
        "TR_FASTPATH_SETTLE_MARK_WORKSPACES",
        "TR_FASTPATH_SETTLE_MARK_PERCENT",
        "TR_FASTPATH_NOT_STREAMING_PERCENT",
        "TR_FASTPATH_MESSAGES_PERCENT",
    }
    lists = _assignments()
    workspaces = forms["TR_FASTPATH_SETTLE_MARK_WORKSPACES"][0]
    percent = forms["TR_FASTPATH_SETTLE_MARK_PERCENT"][0]
    assert forms["TR_FASTPATH_NOT_STREAMING_PERCENT"][0] == percent
    assert forms["TR_FASTPATH_MESSAGES_PERCENT"][0] == percent
    for name, form in (
        ("TR_FASTPATH_SETTLE_MARK_WORKSPACES", workspaces),
        ("TR_FASTPATH_SETTLE_MARK_PERCENT", percent),
        ("TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES", workspaces),
        ("TR_FASTPATH_HEARTBEAT_MARK_PERCENT", percent),
        ("TR_FASTPATH_NOT_STREAMING_PERCENT", percent),
        ("TR_FASTPATH_MESSAGES_PERCENT", percent),
    ):
        assert re.fullmatch(form, lists[name]), (name, lists[name])
    # The spellings that Settings takes and the canonical form refuses.
    assert re.fullmatch(workspaces, "a,b") and re.fullmatch(percent, "10")
    for loose in ("a, b", "a,b,", ",a", "a,,b", " a", "a "):
        assert not re.fullmatch(workspaces, loose), loose
        marked = Settings(  # type: ignore[call-arg]
            _env_file=None, environment="test", storage_backend="spanner-clickhouse", fastpath_pilot_all=True,
            fastpath_full_record=True, fastpath_marked_settles=True, fastpath_settle_followups=True,
            fastpath_settle_mark_workspaces=loose,
        ).fastpath_settle_mark_workspace_ids
        assert marked <= {"a", "b"} and marked, loose
    for loose in ("01", "10 ", "+10", "10.0", "101"):
        assert not re.fullmatch(percent, loose), loose


@pytest.mark.parametrize("script", sorted(SOURCING), ids=lambda path: path.name)
def test_every_script_sources_the_lists_and_renders_each_from_its_variable(script: Path) -> None:
    text = script.read_text()
    assert text.count('source "${SCRIPT_DIR}/fastpath_lists.sh"') == 1
    assert "# shellcheck source=scripts/deploy/fastpath_lists.sh" in text
    for name in FIELDS:
        if name not in SOURCING[script]:
            # A list the script does not read: neither rendered nor assigned.
            assert f'"{name}=' not in text and not re.search(rf"^\s*{name}=", text, flags=re.MULTILINE), name
            continue
        if script == ROLLOUT:
            # The same, in whichever way Bash may be given it.
            assert [value for of, value in env_vars_of(text) if of == name] == [f"${{{name}}}"], name
            assert len(re.findall(rf"\b{name}[\"']?=", code_of(text))) == 1, name
            continue
        # Rendered exactly once, from the variable: never a literal list.
        rendered = re.findall(rf'"{name}=([^"]*)"', text)
        assert rendered == [f"${{{name}}}"], (script.name, name, rendered)
        # And never assigned here, so the file is the only source.
        assert not re.search(rf"^\s*{name}=", text, flags=re.MULTILINE), (script.name, name)
    # Sourced before the environment array that renders it.
    array = "ENV_VARS=(" if script == ROLLOUT else "env_vars=("
    code = code_of(text)
    assert code.index('source "${SCRIPT_DIR}/fastpath_lists.sh"') < code.index(array)


def test_rollout_renders_all_mode_as_a_literal_true() -> None:
    """TR_FASTPATH_PILOT_ALL is a literal in rollout.sh, true since WS2
    (section 8.2), so no revision inherits it; and the deployed lists are
    ones the settings start with in all mode."""
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text()
    assert re.findall(r'"TR_FASTPATH_PILOT_ALL=[^"]*"', rollout) == ['"TR_FASTPATH_PILOT_ALL=true"']
    values = _assignments()
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, environment="test", storage_backend="spanner-clickhouse", fastpath_pilot_all=True,
        fastpath_pilot_workspaces=values["TR_FASTPATH_PILOT_WORKSPACES"],
        fastpath_pilot_exclude=values["TR_FASTPATH_PILOT_EXCLUDE"],
    )
    exclude = set(values["TR_FASTPATH_PILOT_EXCLUDE"].split(","))
    assert not any(settings.fastpath_covers(ws) for ws in exclude)
    assert all(settings.fastpath_covers(ws) for ws in values["TR_FASTPATH_ENABLER_INCLUDE"].split(","))


@pytest.mark.parametrize("workspace", _assignments()["TR_FASTPATH_PILOT_EXCLUDE"].split(","))
def test_no_workspace_that_is_left_out_can_have_its_settles_marked(workspace: str) -> None:
    """The probes' workspaces and any other that the fast path leaves out: the
    settings refuse a list that names one, so no edge policy carries it
    (docs/design/fast-admission-terminals.md section 5.2)."""
    deployed: dict[str, Any] = {
        "environment": "test", "storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True,
        "fastpath_pilot_exclude": _assignments()["TR_FASTPATH_PILOT_EXCLUDE"], "fastpath_full_record": True,
        "fastpath_marked_settles": True, "fastpath_settle_followups": True,
        "fastpath_pilot_workspaces": "", "fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 0}
    covered = _assignments()["TR_FASTPATH_ENABLER_INCLUDE"].split(",")[0]

    def settings(**changes: Any) -> Settings:
        return Settings(_env_file=None, **{**deployed, **changes})

    assert settings(fastpath_settle_mark_workspaces=covered)
    with pytest.raises(ValueError, match="one the pilot covers"):
        settings(fastpath_settle_mark_workspaces=f"{covered},{workspace}")
    # Nor does a percent, which names none: the pilot leases it nothing.
    assert not settings(fastpath_settle_mark_percent=100).fastpath_covers(workspace)
    with pytest.raises(ValueError, match="none it excludes"):
        settings(fastpath_pilot_all=False, fastpath_pilot_workspaces=f"{covered},{workspace}",
                 fastpath_settle_mark_percent=100)


@pytest.mark.parametrize("workspace", _assignments()["TR_FASTPATH_PILOT_EXCLUDE"].split(","))
def test_no_workspace_that_is_left_out_can_have_its_settles_answered(workspace: str) -> None:
    """The probes' workspaces and any other that the fast path leaves out: the
    settings refuse an edge-settle list that names one (section 5.2)."""
    deployed: dict[str, Any] = {
        "environment": "test", "storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True,
        "fastpath_pilot_exclude": _assignments()["TR_FASTPATH_PILOT_EXCLUDE"], "fastpath_full_record": True,
        "fastpath_marked_settles": True, "async_settle_enabled": True, "async_settle_protection": True,
        "fastpath_edge_settles": True, "fastpath_pilot_workspaces": "",
        "fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 0,
    }
    covered = _assignments()["TR_FASTPATH_ENABLER_INCLUDE"].split(",")[0]

    def settings(**changes: Any) -> Settings:
        return Settings(_env_file=None, **{**deployed, **changes})

    assert settings(fastpath_edge_settle_workspaces=covered)
    with pytest.raises(ValueError, match="one the pilot covers"):
        settings(fastpath_edge_settle_workspaces=f"{covered},{workspace}")
    assert not settings(fastpath_edge_settle_percent=100).fastpath_covers(workspace)
    with pytest.raises(ValueError, match="none it excludes"):
        settings(fastpath_pilot_all=False, fastpath_pilot_workspaces=f"{covered},{workspace}",
                 fastpath_edge_settle_percent=100)


@pytest.mark.parametrize("workspace", _assignments()["TR_FASTPATH_PILOT_EXCLUDE"].split(","))
def test_no_workspace_that_is_left_out_can_have_its_heartbeats_marked(workspace: str) -> None:
    """The probes' workspaces and any other that the fast path leaves out: the
    settings refuse a heartbeat mark list that names one, even when settle
    marks are at 100 percent, so no edge policy carries it (section 5.2)."""
    deployed: dict[str, Any] = {
        "environment": "test", "storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True,
        "fastpath_pilot_exclude": _assignments()["TR_FASTPATH_PILOT_EXCLUDE"],
        "fastpath_heartbeat_fields": True, "fastpath_heartbeat_rules": True,
        "fastpath_full_record": True, "fastpath_marked_settles": True, "fastpath_settle_followups": True,
        "fastpath_marked_heartbeats": True, "fastpath_pilot_workspaces": "",
        "fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 100,
        "fastpath_heartbeat_mark_workspaces": "", "fastpath_heartbeat_mark_percent": 0,
    }
    covered = _assignments()["TR_FASTPATH_ENABLER_INCLUDE"].split(",")[0]

    def settings(**changes: Any) -> Settings:
        return Settings(_env_file=None, **{**deployed, **changes})

    assert settings(fastpath_heartbeat_mark_workspaces=covered)
    with pytest.raises(ValueError, match="one the pilot covers"):
        settings(fastpath_heartbeat_mark_workspaces=f"{covered},{workspace}")
    assert not settings(fastpath_heartbeat_mark_percent=100).fastpath_covers(workspace)
    with pytest.raises(ValueError, match="none it excludes"):
        settings(fastpath_pilot_all=False, fastpath_pilot_workspaces=f"{covered},{workspace}",
                 fastpath_heartbeat_mark_percent=100)


@pytest.mark.parametrize("workspace", _assignments()["TR_FASTPATH_PILOT_EXCLUDE"].split(","))
def test_no_workspace_that_is_left_out_can_have_its_heartbeats_answered(workspace: str) -> None:
    """The probes' workspaces and any other that the fast path leaves out: the
    settings refuse an edge-heartbeat list that names one (section 5.2)."""
    deployed: dict[str, Any] = {
        "environment": "test", "storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True,
        "fastpath_pilot_exclude": _assignments()["TR_FASTPATH_PILOT_EXCLUDE"],
        "fastpath_heartbeat_fields": True, "fastpath_heartbeat_rules": True,
        "fastpath_full_record": True, "fastpath_marked_settles": True, "fastpath_marked_heartbeats": True,
        "fastpath_edge_heartbeats": True, "fastpath_pilot_workspaces": "",
        "fastpath_edge_heartbeat_workspaces": "", "fastpath_edge_heartbeat_percent": 0,
    }
    covered = _assignments()["TR_FASTPATH_ENABLER_INCLUDE"].split(",")[0]

    def settings(**changes: Any) -> Settings:
        return Settings(_env_file=None, **{**deployed, **changes})

    assert settings(fastpath_edge_heartbeat_workspaces=covered)
    with pytest.raises(ValueError, match="one the pilot covers"):
        settings(fastpath_edge_heartbeat_workspaces=f"{covered},{workspace}")
    assert not settings(fastpath_edge_heartbeat_percent=100).fastpath_covers(workspace)
    with pytest.raises(ValueError, match="none it excludes"):
        settings(fastpath_pilot_all=False, fastpath_pilot_workspaces=f"{covered},{workspace}",
                 fastpath_edge_heartbeat_percent=100)
