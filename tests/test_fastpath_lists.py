"""scripts/deploy/fastpath_lists.sh holds the fast path's workspace lists for
every deploy that reads them (docs/design/fast-admission-widening.md section
5.7): each script that sources it renders each list from its variable, and
never writes a list of its own."""

from __future__ import annotations

import inspect
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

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
}
# Every script that sources the lists, and the variables each renders.
SOURCING = {
    ROLLOUT: ("TR_FASTPATH_PILOT_WORKSPACES", "TR_FASTPATH_PILOT_EXCLUDE",
              "TR_FASTPATH_SETTLE_MARK_WORKSPACES", "TR_FASTPATH_SETTLE_MARK_PERCENT",
              "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES", "TR_FASTPATH_HEARTBEAT_MARK_PERCENT",
              "TR_FASTPATH_NOT_STREAMING_PERCENT"),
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
        "fastpath_edge_settles": False,
        "fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 0,
        "fastpath_edge_settle_not_streaming": False,
        "fastpath_edge_heartbeats": False,
        "fastpath_edge_heartbeat_workspaces": "", "fastpath_edge_heartbeat_percent": 0,
    }
    for name, value in _assignments().items():
        if "MARK" not in name and name != "TR_FASTPATH_NOT_STREAMING_PERCENT":
            Settings(_env_file=None, environment="test", **{**marks, FIELDS[name]: value})  # type: ignore[call-arg, arg-type]


# Whom async settle shadows, which no marked workspace may be among.
SHADOWED = "TR_ASYNC_SETTLE_SHADOW_WORKSPACES"


def _every_region() -> dict[str, str]:
    """What rollout.sh gives every region's router for the fast path, with the
    lists in it, and whom async settle shadows: the lines of their own alone, and
    each name once."""
    rollout = ROLLOUT.read_text(encoding="utf-8")
    [array] = re.findall(r"^ENV_VARS=\(\n(.*?)^\)$", rollout, re.M | re.S)
    lines = re.findall(rf'^ *"(TR_FASTPATH_[A-Z0-9_]+|{SHADOWED})=(.*)"$', array, re.M)
    values = dict(lines)
    assert len(values) == len(lines)
    lists = _assignments()
    deployed = {name: lists[name] if value == f"${{{name}}}" else value for name, value in values.items()}
    # A literal, or a list of fastpath_lists.sh, whole: nothing that a shell makes.
    assert not [name for name, value in deployed.items() if "$" in value or "`" in value]
    return deployed


def _every_region_with_the_plan_on() -> dict[str, str]:
    """As once steps 8 to 14 and 17 have all, whichever size or switch is
    deployed now: a way back or a later step starts from there."""
    return (
        _every_region()
        | {f"TR_FASTPATH_{name}": "true" for name in (
            "FULL_RECORD", "HEARTBEAT_FIELDS", "HEARTBEAT_RULES", "MARKED_SETTLES", "SETTLE_FOLLOWUPS",
            "MARKED_HEARTBEATS", "EDGE_SETTLES", "EDGE_HEARTBEATS", "EDGE_SETTLE_NOT_STREAMING",
        )}
        | {
            "TR_FASTPATH_SETTLE_MARK_WORKSPACES": "",
            "TR_FASTPATH_SETTLE_MARK_PERCENT": "100",
            "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES": "",
            "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "100",
            "TR_FASTPATH_NOT_STREAMING_PERCENT": "100",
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


def _check_deployed_marks_and_step_sizes(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, str], Settings]:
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
    uncommented = "\n".join(
        line for line in ROLLOUT.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#"))
    assert not re.findall(r"TR_FASTPATH_EDGE_SETTLE_WORKSPACES", uncommented, re.I)
    # Step 13: the same of second-marked heartbeats, whose answers wait for step 14.
    assert deployed["TR_FASTPATH_EDGE_HEARTBEATS"] == "true"
    assert not re.findall(r"TR_FASTPATH_EDGE_HEARTBEAT_(?:WORKSPACES|PERCENT)", uncommented, re.I)
    # Each is set nowhere else in the script, in any case, for a region of its
    # own or by a line added to the list later: what is read here is what a
    # router gets. And no line of the script makes a setting of these kinds
    # from anything but its own name.
    script = uncommented
    for name in deployed:
        assert len(re.findall(rf"(?<![A-Za-z0-9_]){name}=", script, re.I)) == 1, name
    # And each is named by one line alone, its own element of the array: a line
    # that adds to its variable (`NAME+=`), exports it, or reads it into
    # another, would change what a router gets with no `NAME=` to count.
    lines = [line.strip() for line in script.splitlines()]
    for name, value in deployed.items():
        named = [line for line in lines if re.search(rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])", line, re.I)]
        written = f"${{{name}}}" if name in lists else value
        assert named == [f'"{name}={written}"'], (name, named)
    assert not re.findall(r"^\s*ENV_VARS\+=.*(?:TR_FASTPATH_|TR_ASYNC_SETTLE_)", script, re.I | re.M)
    added = re.findall(r"^\s*ENV_VARS\+=\(\n(.*?)^\s*\)$", script, re.M | re.S)
    assert not [block for block in added if re.search(r"TR_FASTPATH_|TR_ASYNC_SETTLE_", block, re.I)]
    # The edge's settles need async settle admitted, as every region has it.
    [array] = re.findall(r"^ENV_VARS=\(\n(.*?)^\)$", ROLLOUT.read_text(encoding="utf-8"), re.M | re.S)
    for name in ("TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION"):
        [value] = re.findall(rf'^ *"{name}=(.*)"$', array, re.M)
        assert value == "true", name
    settings = _start_with(monkeypatch, deployed)
    assert settings.fastpath_marked_settles and settings.fastpath_settle_followups
    assert settings.fastpath_heartbeat_rules and settings.fastpath_marked_heartbeats
    assert settings.fastpath_edge_settles and settings.async_settle_admission_enabled
    assert not settings.fastpath_edge_settle_workspace_ids
    assert str(settings.fastpath_edge_settle_percent) == deployed["TR_FASTPATH_EDGE_SETTLE_PERCENT"]
    assert settings.fastpath_edge_heartbeats
    assert not settings.fastpath_edge_heartbeat_workspace_ids and settings.fastpath_edge_heartbeat_percent == 0
    assert str(settings.fastpath_settle_mark_percent) == lists["TR_FASTPATH_SETTLE_MARK_PERCENT"]
    assert settings.fastpath_settle_mark_workspace_ids == frozenset(
        part.strip() for part in lists["TR_FASTPATH_SETTLE_MARK_WORKSPACES"].split(",") if part.strip())
    assert str(settings.fastpath_heartbeat_mark_percent) == lists["TR_FASTPATH_HEARTBEAT_MARK_PERCENT"]
    assert settings.fastpath_heartbeat_mark_workspace_ids == frozenset(
        part.strip() for part in lists["TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES"].split(",") if part.strip())
    assert str(settings.fastpath_not_streaming_percent) == lists["TR_FASTPATH_NOT_STREAMING_PERCENT"]
    assert settings.fastpath_edge_settle_not_streaming is (deployed["TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"] == "true")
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
        "TR_FASTPATH_NOT_STREAMING_PERCENT": "0",
        "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING": "false",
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
        "TR_FASTPATH_NOT_STREAMING_PERCENT": "0",
        "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING": "false",
    }
    for percent in (0, 10, 50, 100):
        sized = _start_with(monkeypatch, step_11_base | {"TR_FASTPATH_EDGE_SETTLE_PERCENT": str(percent)})
        assert sized.fastpath_edge_settle_percent == percent and not sized.fastpath_edge_settle_workspace_ids
    # Step 17's sizes and answers: set step 8 and step 11 at 100 and step 17 explicitly.
    step_17_base = step_11_base | {"TR_FASTPATH_EDGE_SETTLE_PERCENT": "100"}
    for percent in (0, 10, 50, 100):
        ns_sized = _start_with(monkeypatch, step_17_base | {"TR_FASTPATH_NOT_STREAMING_PERCENT": str(percent)})
        assert ns_sized.fastpath_not_streaming_percent == percent and not ns_sized.fastpath_edge_settle_not_streaming
    ns_answering = _start_with(
        monkeypatch,
        step_17_base | {"TR_FASTPATH_NOT_STREAMING_PERCENT": "100", "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING": "true"},
    )
    assert ns_answering.fastpath_not_streaming_percent == 100 and ns_answering.fastpath_edge_settle_not_streaming
    return deployed, settings


def test_the_deployed_marks_are_ones_the_settings_start_with(monkeypatch: pytest.MonkeyPatch) -> None:
    """The switches that a mark needs are on in every region, literals, whoever is
    marked, and together with the lists they are settings that a router starts with:
    each workspace marked is one that the pilot covers and async settle does not
    shadow (docs/design/fast-admission-terminals.md section 4.1)."""
    deployed, settings = _check_deployed_marks_and_step_sizes(monkeypatch)
    # Step 11: the edge answers the marked settles of every workspace, none of
    # them by name, but for the hundredth that Python answers and it compares.
    assert deployed["TR_FASTPATH_EDGE_SETTLE_PERCENT"] == "100"
    assert settings.fastpath_edge_settle_percent == 100
    assert deployed["TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"] == "false"
    assert not settings.fastpath_edge_settle_not_streaming


@pytest.mark.parametrize("percent", [10, 50, 100])
def test_a_size_of_step_14_is_published_with_the_settings_that_a_deploy_gives(
    monkeypatch: pytest.MonkeyPatch, percent: int,
) -> None:
    """The publisher withholds the heartbeats' answers under some settings. Each
    that it looks at is taken as rollout.sh gives it to every region, or else is
    the default, and none of them is one that withholds: a size would then answer
    nothing, with nothing to show for it."""
    for name in list(os.environ):
        if name.upper().startswith("TR_"):
            monkeypatch.delenv(name)
    of = re.findall(r"settings\.(\w+)", inspect.getsource(edge_policy_publisher.edge_heartbeats))
    # One of the names is of a set that the settings make of a list, which is what a deploy gives.
    of = [field if field in Settings.model_fields else field.replace("_workspace_ids", "_workspaces") for field in of]
    assert set(of) <= set(Settings.model_fields) and "fastpath_edge_heartbeat_workspaces" in of
    looked_at = {f"TR_{field.upper()}" for field in of}
    assert {"TR_READ_ONLY", "TR_MAX_REQUEST_BODY_BYTES", "TR_REQUEST_BODY_READ_TIMEOUT_SECONDS"} < looked_at
    script = "\n".join(
        line for line in ROLLOUT.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#"))
    given = re.findall(r'"(TR_[A-Z0-9_]+)=([^"$`]*)"', script)
    for name in looked_at:
        # A literal, given once, or the default.
        assert len(re.findall(rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])", script)) == len(
            [value for key, value in given if key == name]) <= 1, name
    for name, value in _every_region_with_the_plan_on().items():
        monkeypatch.setenv(name, value)
    for name, value in given:
        if name in looked_at:
            monkeypatch.setenv(name, value)
    for name in ("TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION"):
        monkeypatch.setenv(name, "true")
    for of in ("SETTLE", "HEARTBEAT"):
        monkeypatch.setenv(f"TR_FASTPATH_{of}_MARK_PERCENT", "100")
    monkeypatch.setenv("TR_FASTPATH_EDGE_HEARTBEAT_PERCENT", str(percent))
    settings = Settings(_env_file=None, environment="test", storage_backend="spanner-clickhouse")  # type: ignore[call-arg]
    assert edge_policy_publisher.edge_heartbeats(settings) == {
        "fastpath_edge_heartbeats": {"answer_percent": percent}}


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
        },
        ("TR_FASTPATH_EDGE_SETTLES", "TR_FASTPATH_MARKED_HEARTBEATS", "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"),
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
    ("step_8", "step_11", "step_17", "answers"),
    [
        ("0", "0", "0", "false"),
        ("10", "0", "0", "false"),
        ("100", "10", "0", "false"),
        ("100", "50", "0", "false"),
        ("100", "100", "0", "false"),
        ("100", "100", "10", "false"),
        ("100", "100", "50", "false"),
        ("100", "100", "100", "false"),
        ("100", "100", "100", "true"),
    ],
    ids=[
        "step8-0", "step8-10", "step11-10", "step11-50", "step11-100",
        "step17-10", "step17-50", "step17-100-off", "step17-100-on",
    ],
)
def test_the_checks_pass_at_every_deployed_size_of_steps_8_11_and_17(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step_8: str,
    step_11: str,
    step_17: str,
    answers: str,
) -> None:
    """Changing the deploy files' own texts to any size that the runbook takes
    the fleet through must keep every step-settings check green."""
    lists_text = LISTS.read_text(encoding="utf-8")
    rollout_text = ROLLOUT.read_text(encoding="utf-8")
    lists_text, n1 = re.subn(
        r'^TR_FASTPATH_SETTLE_MARK_PERCENT="[0-9]+"$',
        f'TR_FASTPATH_SETTLE_MARK_PERCENT="{step_8}"',
        lists_text,
        flags=re.M,
    )
    lists_text, n2 = re.subn(
        r'^TR_FASTPATH_NOT_STREAMING_PERCENT="[0-9]+"$',
        f'TR_FASTPATH_NOT_STREAMING_PERCENT="{step_17}"',
        lists_text,
        flags=re.M,
    )
    rollout_text, n3 = re.subn(
        r'^  "TR_FASTPATH_EDGE_SETTLE_PERCENT=[0-9]+"$',
        f'  "TR_FASTPATH_EDGE_SETTLE_PERCENT={step_11}"',
        rollout_text,
        flags=re.M,
    )
    rollout_text, n4 = re.subn(
        r'^  "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING=(?:true|false)"$',
        f'  "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING={answers}"',
        rollout_text,
        flags=re.M,
    )
    assert (n1, n2, n3, n4) == (1, 1, 1, 1)
    tmp_lists = tmp_path / "fastpath_lists.sh"
    tmp_rollout = tmp_path / "rollout.sh"
    tmp_lists.write_text(lists_text, encoding="utf-8")
    tmp_rollout.write_text(rollout_text, encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "LISTS", tmp_lists)
    monkeypatch.setattr(sys.modules[__name__], "ROLLOUT", tmp_rollout)

    deployed, settings = _check_deployed_marks_and_step_sizes(monkeypatch)
    assert deployed["TR_FASTPATH_SETTLE_MARK_PERCENT"] == step_8
    assert deployed["TR_FASTPATH_EDGE_SETTLE_PERCENT"] == step_11
    assert deployed["TR_FASTPATH_NOT_STREAMING_PERCENT"] == step_17
    assert deployed["TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"] == answers
    assert str(settings.fastpath_not_streaming_percent) == step_17
    assert settings.fastpath_edge_settle_not_streaming is (answers == "true")
    test_each_list_is_one_the_settings_accept()
    test_the_deployed_marks_are_in_the_one_spelling_that_the_worker_copies()
    test_a_size_of_step_14_is_published_with_the_settings_that_a_deploy_gives(monkeypatch, 10)
    for step_re, cleared_marks, refused in WAY_BACK_CASES:
        test_a_way_back_leaves_settings_that_a_router_starts_with(monkeypatch, step_re, cleared_marks, refused)
    test_stopping_the_settle_marks_stops_what_needs_them_too(monkeypatch)


def test_stopping_the_settle_marks_stops_what_needs_them_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever is marked when it is done in a hurry, a router starts with what
    the runbook says to set."""
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    [text] = re.findall(r"^To stop, set (`TR_FASTPATH_SETTLE_MARK_WORKSPACES`.*?), in `scripts/deploy/fastpath_lists\.sh`",
                        runbook, re.M | re.S)
    stopped = {name: value for names, value in re.findall(r'(.*?)\sto\s`"(\d*)"`', text, re.S)
               for name in re.findall(r"`(TR_\w+)`", names)}
    assert stopped == {f"TR_FASTPATH_{of}_MARK_{what}": value for of in ("SETTLE", "HEARTBEAT")
                       for what, value in (("WORKSPACES", ""), ("PERCENT", "0"))} | {"TR_FASTPATH_NOT_STREAMING_PERCENT": "0"}
    for name in list(os.environ):
        if name.upper().startswith(("TR_FASTPATH_", "TR_ASYNC_SETTLE_")):
            monkeypatch.delenv(name)
    for name, value in _every_region_with_the_plan_on().items():
        monkeypatch.setenv(name, value)
    for name in ("TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION"):
        monkeypatch.setenv(name, "true")
    marked = {"TR_FASTPATH_SETTLE_MARK_WORKSPACES": "", "TR_FASTPATH_SETTLE_MARK_PERCENT": "100",
              "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES": "", "TR_FASTPATH_HEARTBEAT_MARK_PERCENT": "100",
              "TR_FASTPATH_NOT_STREAMING_PERCENT": "100"}

    def start(values: dict[str, str]) -> None:
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        Settings(_env_file=None, environment="test", storage_backend="spanner-clickhouse")  # type: ignore[call-arg]

    start(marked)
    start(stopped)
    for one in ("TR_FASTPATH_HEARTBEAT_MARK_PERCENT", "TR_FASTPATH_NOT_STREAMING_PERCENT"):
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
    }
    lists = _assignments()
    workspaces = forms["TR_FASTPATH_SETTLE_MARK_WORKSPACES"][0]
    percent = forms["TR_FASTPATH_SETTLE_MARK_PERCENT"][0]
    assert forms["TR_FASTPATH_NOT_STREAMING_PERCENT"][0] == percent
    for name, form in (
        ("TR_FASTPATH_SETTLE_MARK_WORKSPACES", workspaces),
        ("TR_FASTPATH_SETTLE_MARK_PERCENT", percent),
        ("TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES", workspaces),
        ("TR_FASTPATH_HEARTBEAT_MARK_PERCENT", percent),
        ("TR_FASTPATH_NOT_STREAMING_PERCENT", percent),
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
        # Rendered exactly once, from the variable: never a literal list.
        rendered = re.findall(rf'"{name}=([^"]*)"', text)
        assert rendered == [f"${{{name}}}"], (script.name, name, rendered)
        # And never assigned here, so the file is the only source.
        assert not re.search(rf"^\s*{name}=", text, flags=re.MULTILINE), (script.name, name)
    # Sourced before the environment array that renders it.
    array = "ENV_VARS=(" if script == ROLLOUT else "env_vars=("
    assert text.index('source "${SCRIPT_DIR}/fastpath_lists.sh"') < text.index(array)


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
