"""The routers name rows only for a fleet of nodes that can take one.

With `TR_FASTPATH_MARKED_SETTLES` on, every leased settle, heartbeat, refund
and disposition read that a router sends a node carries `Row`, also while
nobody is marked. A node of a release from before the field refuses such a
call: its decoder takes no member that it does not know. And a node whose unit
does not pass `-write-settles` writes no marked settle's rows. A node keeps the
startup script that it was made with (`ignore_changes`), so one made without
the flag never passes it, whatever is pinned.

The setting is deployed to every region when the change that turns it on is
merged. So that change cannot be merged before the nodes were replaced: this
fails until the repository pins a release whose requests have the field, its
unit passes the flag once and on, and every node in Terraform's map is listed
in `WRITING_NODES` as made with the unit that passes the flag
(docs/runbooks/fastpath-deploy.md, "Marking settles" and "A flag the unit
passes").

The fleet is asked this only while the setting is on. Going back sets it off
first and deploys that ("Stopping, and going back", step 5), and only then
gives nodes the older unit and pin (step 7): with the setting off no router
names a row, so an older fleet is right, and these ask nothing of it. Turning
the setting on again asks it all again.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_fastpath_p1 import _source_at, _unit_bool_flag

ROOT = Path(__file__).resolve().parents[1]
FRONT_DOOR = "fastpath/internal/frontdoor/frontdoor.go"
RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"
# Nodes made while the repository's unit passes -write-settles, by name. A
# change that adds a node while the unit passes the flag adds its name here; a
# node made without the flag (including during rollback) is never listed here.
WRITING_NODES = frozenset({"tr-fastpath-19", "tr-fastpath-20"})
_NODE_ENTRY = re.compile(r'^(?:"(tr-fastpath-\d+)"|(tr-fastpath-\d+))\s*=\s*\{[^{}]*\}(?:\s*(?:#|//).*)?$')
_LIVE_CMDLINE_PREFIX = "sudo cat /proc/$(systemctl show fastpath -p MainPID --value)/cmdline"


def _requests_with_a_row(source: str) -> set[str]:
    """The request types of the front door that carry the row they are of."""
    types = re.findall(r"^type (\w+) struct \{\n(.*?)^\}", source, re.MULTILINE | re.DOTALL)
    return {name for name, body in types if re.search(r"^\tRow\s+\*RowOf\b", body, re.MULTILINE)}


def _routers_name_rows(rollout: str) -> bool:
    """Whether the routers name rows: the setting's one line, a literal, the
    same in every region. Anything but true or false is neither."""
    values = re.findall(r'^ *"TR_FASTPATH_MARKED_SETTLES=([^"]*)"$', rollout, re.MULTILINE)
    assert len(values) == 1 and values[0] in ("true", "false"), values
    return values[0] == "true"


def _asked() -> bool:
    return _routers_name_rows((ROOT / "scripts" / "deploy" / "rollout.sh").read_text(encoding="utf-8"))


def _nodes(tf: str) -> list[str]:
    """The names of the nodes that Terraform makes: one entry a line in the
    instance's map, quoted or bare, with nothing after its closing brace but a
    comment."""
    opens, closes = "\n  for_each = {\n", "\n  }\n"
    heads = list(re.finditer(r'^resource "google_compute_instance" "fastpath_node" \{\n', tf, re.MULTILINE))
    assert len(heads) == 1, "no unique instance of the nodes"
    resource = tf[heads[0].start() :]
    resource = resource[: resource.index("\n}\n") + 1]
    assert resource.count(opens) == 1 and closes in resource[resource.index(opens) :], "no map of nodes"
    block = resource[resource.index(opens) + len(opens) - 1 :]
    block = block[: block.index(closes)]
    entries = [line.strip() for line in block.splitlines() if line.strip() and not line.strip().startswith("#")]
    matches = [_NODE_ENTRY.fullmatch(entry) for entry in entries]
    assert entries and all(matches), entries
    names = [m.group(1) or m.group(2) for m in matches if m]
    assert len(names) == len(set(names)), names
    return names


def _assert_unit_writes_marked_settles(script: str) -> None:
    """The unit's command passes -write-settles once, and Go's flag parser
    ends with it on."""
    enabled, occurrences = _unit_bool_flag(script, "write-settles")
    assert enabled, "the unit does not leave -write-settles on"
    assert occurrences == 1, f"the unit passes -write-settles {occurrences} times, not once"


def _assert_every_node_is_listed_as_writing(tf: str) -> None:
    """Every node in Terraform's map is listed in WRITING_NODES as made with
    the unit that passes -write-settles."""
    unlisted = sorted(set(_nodes(tf)) - WRITING_NODES)
    assert unlisted == [], (
        f"nodes {unlisted} are not in WRITING_NODES; a change that adds a node while the repository's unit "
        "passes -write-settles adds its name to WRITING_NODES in the same change, and a node made without "
        "the flag must be replaced before turning the setting on"
    )


def test_the_setting_is_read_as_the_script_has_it() -> None:
    """What this file goes by: one line of the rollout, true or false."""
    line = '  "TR_FASTPATH_MARKED_SETTLES=%s"\n'
    assert _routers_name_rows(line % "true") is True
    assert _routers_name_rows(line % "false") is False
    for wrong in (line % "True", line % "", line % "true" + line % "false", line % "true" * 2, ""):
        with pytest.raises(AssertionError):
            _routers_name_rows(wrong)
    _asked()


def test_the_nodes_are_read_as_terraform_has_them() -> None:
    """One entry a line counts whether its key is quoted or bare, and any
    second assignment or trailing token other than a comment is refused."""
    head = 'resource "google_compute_instance" "fastpath_node" {\n  # A note.\n  for_each = {\n'
    tail = "  }\n\n  name = each.key\n}\n"
    quoted = '    "tr-fastpath-19" = { zone = "us-central1-a" } # primary\n'
    bare = '    tr-fastpath-18 = { zone = "us-central1-b" } // secondary\n'
    assert _nodes(head + quoted + "    # A note.\n" + bare + tail) == ["tr-fastpath-19", "tr-fastpath-18"]
    for wrong in (
        head + tail,
        head + quoted + '    "tr-other-1" = { zone = "us-central1-a" }\n' + tail,
        quoted,
        head + '    "tr-fastpath-19" = { zone = "us-central1-a" }, "tr-fastpath-18" = { zone = "us-central1-b" }\n' + tail,
        head + '    "tr-fastpath-19" = { zone = "us-central1-a" }, "tr-fastpath-18" = local.node\n' + tail,
        head + '    "tr-fastpath-19" = { zone = "us-central1-a" },\n' + tail,
        head + '    "tr-fastpath-19" = { zone = "us-central1-a" } extra\n' + tail,
        head + '    "tr-fastpath-19" = { zone = "us-central1-a" } /* ok */ "tr-fastpath-18" = { zone = "us-central1-b" }\n' + tail,
        head + '    "tr-fastpath-19" = { zone = "us-central1-a", labels = { a = "b" } }\n' + tail,
        head + '    "tr-fastpath-19 = { zone = "us-central1-a" }\n' + tail,
        head + quoted + quoted + tail,
    ):
        with pytest.raises(AssertionError):
            _nodes(wrong)
    assert _nodes((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"))


def test_the_unit_flag_check_reads_effective_value_and_rejects_overrides() -> None:
    """The unit check needs -write-settles effectively on and passed once."""
    for good in (
        "-roles admission \\\n  -write-settles",
        "-roles admission \\\n  -write-settles=true",
        "-roles admission \\\n  --write-settles",
        "-roles admission \\\n  -write-settles=1",
    ):
        _assert_unit_writes_marked_settles(f"[Service]\nExecStart=/opt/fastpath/fastpath \\\n  {good}\n")

    for off_or_repeated in (
        "-roles admission \\\n  -write-settles \\\n  -write-settles=false",
        "-roles admission \\\n  -write-settles -write-settles=false",
        "-roles admission \\\n  -write-settles=false",
        "-roles admission \\\n  -write-settles=0",
        "-roles admission \\\n  -write-settles=f",
        "-roles admission \\\n  --write-settles=FALSE",
        "-roles admission \\\n  -write-settles=false \\\n  -write-settles",
        "-roles admission \\\n  -write-settles \\\n  -write-settles",
        "-roles admission",
    ):
        with pytest.raises(AssertionError):
            _assert_unit_writes_marked_settles(f"[Service]\nExecStart=/opt/fastpath/fastpath \\\n  {off_or_repeated}\n")

    edge_override = (
        'edge_flags="-edge-address $x:8081 -write-settles=false"\n'
        "[Service]\nExecStart=/opt/fastpath/fastpath \\\n  -write-settles \\\n  -roles admission $edge_flags\n"
    )
    with pytest.raises(AssertionError):
        _assert_unit_writes_marked_settles(edge_override)

    for invalid in (
        "-roles admission \\\n  -write-settles=yes",
        "-roles admission \\\n  -write-settles=",
        "-roles admission \\\n  ---write-settles",
        "-roles admission \\\n  -write-settles false",
        "-roles admission \\\n  -- -write-settles",
    ):
        with pytest.raises(ValueError):
            _assert_unit_writes_marked_settles(f"[Service]\nExecStart=/opt/fastpath/fastpath \\\n  {invalid}\n")


def test_only_listed_writing_nodes_pass_the_fleet_check() -> None:
    """Every node in Terraform's map must appear in WRITING_NODES, so nodes
    created without the flag (including higher-numbered rollback nodes) fail."""
    head = 'resource "google_compute_instance" "fastpath_node" {\n  for_each = {\n'
    tail = "  }\n}\n"

    def tf_with(*names: str) -> str:
        lines = "".join(f'    "{name}" = {{ zone = "us-central1-a" }}\n' for name in names)
        return head + lines + tail

    _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-19", "tr-fastpath-20"))
    _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-19"))

    with pytest.raises(AssertionError, match="tr-fastpath-17.*tr-fastpath-18"):
        _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-17", "tr-fastpath-18"))

    # Rollback nodes numbered above 19 were made without -write-settles and are
    # never added to WRITING_NODES, so re-enabling the setting still fails.
    with pytest.raises(AssertionError) as rolled_back:
        _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-21", "tr-fastpath-22"))
    message = str(rolled_back.value)
    assert "tr-fastpath-21" in message and "tr-fastpath-22" in message
    assert "adds its name to WRITING_NODES in the same change" in message

    with pytest.raises(AssertionError, match="tr-fastpath-21"):
        _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-19", "tr-fastpath-21"))


def test_the_runbooks_live_flag_check_reads_every_occurrence(tmp_path: Path) -> None:
    """The live check in 'Marking settles' prints every occurrence of the flag
    in /proc/PID/cmdline and exits nonzero unless there is only the bare
    -write-settles."""
    runbook = RUNBOOK.read_text(encoding="utf-8")
    section = runbook[runbook.index("## Marking settles") : runbook.index("### Stopping, and going back")]
    blocks = [
        block.strip() for block in re.findall(r"```bash\n(.*?)```", section, re.DOTALL)
        if _LIVE_CMDLINE_PREFIX in block
    ]
    assert len(blocks) == 1, blocks
    command = blocks[0]
    assert "\n" not in command and command.startswith(f"{_LIVE_CMDLINE_PREFIX} | "), command
    check_command = command.replace(_LIVE_CMDLINE_PREFIX, 'cat "$CMDLINE"', 1)

    cases: list[tuple[str, list[str], bool, list[str]]] = [
        ("bare", ["/opt/fastpath/fastpath", "-roles", "admission,auditor", "-write-settles"], True, ["-write-settles"]),
        ("prefix-sibling", ["/opt/fastpath/fastpath", "-write-settles-other", "-write-settles"], True, ["-write-settles"]),
        ("bare-then-false", ["/opt/fastpath/fastpath", "-write-settles", "-write-settles=false"], False,
         ["-write-settles", "-write-settles=false"]),
        ("false-then-bare", ["/opt/fastpath/fastpath", "-write-settles=false", "-write-settles"], False,
         ["-write-settles=false", "-write-settles"]),
        ("only-false", ["/opt/fastpath/fastpath", "-write-settles=false"], False, ["-write-settles=false"]),
        ("no-flag", ["/opt/fastpath/fastpath", "-roles", "admission,auditor"], False, []),
        ("repeated-bare", ["/opt/fastpath/fastpath", "-write-settles", "-write-settles"], False,
         ["-write-settles", "-write-settles"]),
        ("double-dash", ["/opt/fastpath/fastpath", "--write-settles"], False, ["--write-settles"]),
        ("explicit-true", ["/opt/fastpath/fastpath", "-write-settles=true"], False, ["-write-settles=true"]),
        ("double-dash-override", ["/opt/fastpath/fastpath", "-write-settles", "--write-settles=0"], False,
         ["-write-settles", "--write-settles=0"]),
        ("empty", [], False, []),
    ]
    for label, argv, passes, expected_lines in cases:
        cmdline = tmp_path / f"{label}.cmdline"
        cmdline.write_bytes(b"".join(arg.encode("utf-8") + b"\0" for arg in argv))
        ran = subprocess.run(  # noqa: S603 - the runbook's own one-line live check on a temp cmdline
            ["bash", "-c", check_command], capture_output=True, text=True, check=False,  # noqa: S607
            env={"PATH": os.environ["PATH"], "CMDLINE": str(cmdline)},
        )
        assert (ran.returncode == 0) is passes, (label, ran.returncode, ran.stdout, ran.stderr)
        assert ran.stdout.splitlines() == expected_lines, (label, ran.stdout)

    missing = tmp_path / "missing.cmdline"
    ran = subprocess.run(  # noqa: S603 - the runbook's own one-line live check when /proc/PID/cmdline cannot be read
        ["bash", "-c", check_command], capture_output=True, text=True, check=False,  # noqa: S607
        env={"PATH": os.environ["PATH"], "CMDLINE": str(missing)},
    )
    assert ran.returncode != 0 and ran.stdout == "", (ran.returncode, ran.stdout, ran.stderr)


def test_the_runbook_forbids_listing_rollback_nodes_as_writing() -> None:
    """Going back says that nodes made without -write-settles are never added
    to WRITING_NODES, so turning the setting on again fails until they are
    replaced."""
    runbook = RUNBOOK.read_text(encoding="utf-8")
    back = runbook[runbook.index("### Stopping, and going back") :]
    step7 = back[back.index("7. Only then") : back.index("A router does not go back past")]
    flat = " ".join(step7.split())
    for sentence in (
        "A node made while the repository's unit does not pass `-write-settles` is never added to `WRITING_NODES` "
        "in `tests/test_fastpath_marked_settles_fleet.py`.",
        "Because Terraform keeps the startup script each node was made with (`ignore_changes`), turning "
        "`TR_FASTPATH_MARKED_SETTLES` on again then fails that test until every such node is replaced by one made "
        "while the unit passes the flag, whose name is added to `WRITING_NODES` in the same change.",
    ):
        assert sentence in flat, sentence


def test_the_pinned_release_takes_a_row_in_every_request_that_names_one() -> None:
    if not _asked():
        return
    now = _requests_with_a_row((ROOT / FRONT_DOOR).read_text(encoding="utf-8"))
    assert len(now) >= 4, sorted(now)
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    pinned = re.findall(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"$', tf, re.MULTILINE)
    assert len(pinned) == 1, pinned
    then = _requests_with_a_row(_source_at(pinned[0], FRONT_DOOR))
    assert now <= then, f"the pinned release {pinned[0][:9]} takes no Row in {sorted(now - then)}"


def test_every_node_was_made_with_the_unit_that_writes_marked_settles() -> None:
    if not _asked():
        return
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    _assert_unit_writes_marked_settles(script)
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert "ignore_changes = [metadata_startup_script]" in tf
    _assert_every_node_is_listed_as_writing(tf)
