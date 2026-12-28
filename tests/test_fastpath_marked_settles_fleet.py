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
gives nodes the unit without the flag (step 7), with the pin as it is: with
the setting off no router names a row, and these ask nothing of the fleet.
Turning the setting on again asks it all again.

The unit is held by its lines as they were reviewed, and not by reading its
command as Go's flag package would: a flag that takes a value takes the next
argument whatever that is, and a variable of the script's can hold anything.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_fastpath_p1 import _source_at

ROOT = Path(__file__).resolve().parents[1]
FRONT_DOOR = "fastpath/internal/frontdoor/frontdoor.go"
RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"
# Nodes made while the repository's unit passes -write-settles, by name. A
# change that adds a node while the unit passes the flag adds its name here; a
# node made without the flag (including during rollback) is never listed here.
WRITING_NODES = frozenset({"tr-fastpath-21", "tr-fastpath-22"})
_NODE_ENTRY = re.compile(r'^(?:"(tr-fastpath-\d+)"|(tr-fastpath-\d+))\s*=\s*\{[^{}]*\}(?:\s*(?:#|//).*)?$')
_LIVE_CMDLINE_PREFIX = "sudo cat /proc/$(systemctl show fastpath -p MainPID --value)/cmdline"
# The flags that the unit passes before -write-settles, in its order. Each
# takes a value (the pinned release's main.go is held to that), so the
# argument after the seventh's value is read as a flag and not as a value.
VALUE_FLAGS = ("roles", "address", "region", "database", "project", "key-secret", "topics")
# The unit's command from its first line to the line after the flag, as it was
# reviewed in infra/fastpath_node_startup.sh.tftpl.
WRITING_UNIT = (
    "ExecStart=/opt/fastpath/fastpath \\\n"
    "  -roles admission,auditor \\\n"
    "  -address $address \\\n"
    "  -region ${region} \\\n"
    "  -database ${database} \\\n"
    "  -project ${project} \\\n"
    "  -key-secret ${key_secret} \\\n"
    "  -topics ${topics} \\\n"
    "  -write-settles \\\n"
    "  -subscriptions ${subscriptions} "
)


ROW_FIELD = r'^\tRow\s+\*RowOf `json:",omitempty"`$'


# What the router sends within a row (services/fastpath_settle.py), as the front door declares it.
ROW_OF = [("Admission", "string", ""), ("Lease", "string", ""), ("EndOfLife", "time.Time", ""),
          ("Unmarked", "bool", '`json:",omitempty"`')]


def _structs(source: str) -> list[tuple[str, str]]:
    """A Go source's struct types, each with its body. One with a block
    comment is not read at all: a declaration within one declares nothing,
    and this reads by lines."""
    assert "/*" not in source and "*/" not in source, "a block comment, whose lines declare nothing"
    return re.findall(r"^type (\w+) struct \{\n(.*?)^\}", source, re.MULTILINE | re.DOTALL)


def _requests_with_a_row(source: str) -> set[str]:
    """The request types of the front door that carry the row they are of, by
    the field as it is declared: the router sends a member named `Row`, the
    decoder refuses a member that no field takes, and a field whose tag named
    another member, or none (`json:"-"`), would take none."""
    return {name for name, body in _structs(source) if re.search(ROW_FIELD, body, re.MULTILINE)}


def _row_of(source: str) -> list[tuple[str, str, str]]:
    """The members of the row that such a request carries, as they are
    declared: name, type and tag. The same decoder reads them, so one whose
    tag named no member would refuse every request that has it."""
    bodies = [body for name, body in _structs(source) if name == "RowOf"]
    assert len(bodies) == 1, len(bodies)
    fields = []
    for line in bodies[0].splitlines():
        if not line.strip() or line.strip().startswith("//"):
            continue
        found = re.fullmatch(r"\t(\w+) +([\w.*\[\]]+)(?: (`[^`]*`))?", line)
        assert found, line
        fields.append((found.group(1), found.group(2), found.group(3) or ""))
    return fields


def _taken(body: str) -> list[str]:
    """The members that a struct's fields take from a request, one a field:
    the name in its tag, or its own. The decoder gives a member to the field
    whose tag names it before the one that only has its name, so a second
    field that takes a member's name takes the member, and one of another
    type refuses the request. Names are compared as the decoder may: without
    their case."""
    names = []
    for line in body.splitlines():
        if not line.strip() or line.strip().startswith("//"):
            continue
        found = re.fullmatch(r"\t(\w+) +([\w.*\[\]]+)(?: +`([^`]*)`)?(?: *//.*)?", line)
        assert found, line
        # A tag is read only as the one key that the decoder goes by, with a plain name: a tag
        # with another key beside it, or a name that is written with an escape, is one that
        # this would read otherwise than the decoder does, so it is refused.
        tag = re.fullmatch(r'json:"([A-Za-z0-9_-]*)(?:,[a-z]+)*"', found.group(3) or 'json:""')
        assert tag, f"a tag that is not read here: {line.strip()}"
        name = tag.group(1) or found.group(1)
        if name != "-":
            names.append(name.lower())
    return names


def _assert_one_field_takes_each(source: str, of: str) -> None:
    """In every request that carries a row, one field and no other takes
    `Row`, and in the row one field and no other takes each of its members."""
    structs = dict(_structs(source))
    for request in sorted(_requests_with_a_row(source)):
        assert _taken(structs[request]).count("row") == 1, f"{of}: {request} has another field that takes Row"
    row = _taken(structs["RowOf"])
    for name, _, _ in ROW_OF:
        assert row.count(name.lower()) == 1, f"{of}: RowOf has another field that takes {name}"


def _rollout_literal_bool(rollout: str, name: str) -> bool:
    """Whether a boolean setting in rollout.sh is a single literal true or false,
    the same in every region. Anything else is refused."""
    values = re.findall(rf'^ *"{re.escape(name)}=([^"]*)"$', rollout, re.MULTILINE)
    assert len(values) == 1 and values[0] in ("true", "false"), values
    return values[0] == "true"


def _routers_name_rows(rollout: str) -> bool:
    """Whether the routers name rows: the setting's one line, a literal, the
    same in every region. Anything but true or false is neither."""
    return _rollout_literal_bool(rollout, "TR_FASTPATH_MARKED_SETTLES")


def _asked() -> bool:
    return _routers_name_rows((ROOT / "scripts" / "deploy" / "rollout.sh").read_text(encoding="utf-8"))


def _nodes(tf: str) -> list[str]:
    """The names of the nodes that Terraform makes: one entry a line in the
    instance's map, quoted or bare, with nothing after its closing brace but a
    comment."""
    opens, closes = "\n  for_each = {\n", "\n  }\n"
    # A block comment can hold a brace, a line's end, a map, or the instance itself, and what
    # it holds is no Terraform: the file has none, wherever one would be.
    assert "/*" not in tf and "*/" not in tf, "a block comment in the Terraform of the nodes"
    heads = list(re.finditer(r'^resource "google_compute_instance" "fastpath_node" \{\n', tf, re.MULTILINE))
    assert len(heads) == 1, "no unique instance of the nodes"
    resource = tf[heads[0].start() :]
    resource = resource[: resource.index("\n}\n") + 1]
    assert resource.count(opens) == 1 and closes in resource[resource.index(opens) :], "no map of nodes"
    # The map that is read is the instance's only for_each, however another were written.
    assert len(re.findall(r"^[ \t]*for_each\b", resource, re.MULTILINE)) == 1, "the instance has not one for_each"
    block = resource[resource.index(opens) + len(opens) - 1 :]
    block = block[: block.index(closes)]
    entries = [line.strip() for line in block.splitlines() if line.strip() and not line.strip().startswith("#")]
    matches = [_NODE_ENTRY.fullmatch(entry) for entry in entries]
    assert entries and all(matches), entries
    names = [m.group(1) or m.group(2) for m in matches if m]
    assert len(names) == len(set(names)), names
    return names


def _assert_unit_writes_marked_settles(script: str) -> None:
    """The script writes one fastpath.service unit, whose command is the
    reviewed one from its first line to -write-settles, and names the flag
    nowhere else: no line before it takes it for a value, and no variable
    after it turns it off. The only other ExecStart allowed is the cell
    check unit's loadgen command, outside fastpath.service."""
    assert script.count(WRITING_UNIT) == 1, (
        "the unit's command is not the reviewed one from its first line to -write-settles"
    )
    assert script.count("write-settles") == 1, "the script names write-settles elsewhere than on the unit's one line"
    logical: list[str] = []
    lines = script.splitlines()
    i = 0
    while i < len(lines):
        if "ExecStart=" in lines[i]:
            stmt = lines[i]
            while stmt.endswith("\\") and i + 1 < len(lines):
                i += 1
                stmt = stmt[:-1] + " " + lines[i].lstrip()
            logical.append(stmt)
        i += 1
    fastpath_execs = [stmt for stmt in logical if stmt.startswith("ExecStart=/opt/fastpath/fastpath ")]
    check_execs = [
        stmt
        for stmt in logical
        if stmt.startswith("ExecStart=/opt/fastpath/loadgen ") and re.search(r"(?:^|\s)--?check(?:\s|=|$)", stmt)
    ]
    assert (
        len(fastpath_execs) == 1
        and len(check_execs) <= 1
        and len(logical) == len(fastpath_execs) + len(check_execs)
    ), f"the script has unexpected ExecStart lines: {logical}"
    assert script.count("ExecStart=") == len(logical), "multiple ExecStart= on one line"
    if check_execs:
        unit_start = script.index("cat > /etc/systemd/system/fastpath.service <<UNIT\n")
        unit_end = script.index("\nUNIT\n", unit_start)
        assert "ExecStart=/opt/fastpath/loadgen" not in script[unit_start:unit_end], (
            "loadgen ExecStart must not be inside fastpath.service"
        )


def _assert_command_takes_the_units_flags(source: str) -> None:
    """In the command's main.go each flag that the unit passes before
    -write-settles takes a value, and -write-settles is a bool, off unless it
    is passed."""
    # A declaration in a comment declares nothing, and a flag that is declared twice stops the
    # command as it starts. So the source has no block comment, each flag's name is in it once, and
    # that once is a statement of its own: nothing but the line's tab is before it. A release
    # with logFlags declares the settle log's names there, and run gives it the command's own line.
    assert "/*" not in source and "*/" not in source, "a block comment in the command's source"
    apart = "logFlags(" in source
    assert not apart or len(re.findall(r"^\tproject, name := logFlags\(flag\.CommandLine\)$", source, re.MULTILINE)) == 1, (
        "the command's line does not have the settle log's names once"
    )
    for name in VALUE_FLAGS:
        assert source.count(f'"{name}"') == 1, f'"{name}" is not in the command\'s source once'
        declared = re.findall(
            rf'^\t(?:\w+ := )?{"fs" if apart and name in ("project", "topics") else "flag"}\.String(?:Var)?\((?:&[\w.]+, )?"{re.escape(name)}",',
            source, re.MULTILINE)
        assert len(declared) == 1, f"-{name} is not declared once as a flag that takes a value"
    assert source.count('"write-settles"') == 1, '"write-settles" is not in the command\'s source once'
    assert len(re.findall(r'^\tflag\.BoolVar\(&cfg\.WriteSettles, "write-settles", false,$', source, re.MULTILINE)) == 1, (
        "-write-settles is not declared once as a bool that is off by default"
    )


def _assert_every_node_is_listed_as_writing(tf: str, writing: frozenset[str] = WRITING_NODES) -> None:
    """Every node in Terraform's map is listed as made with the unit that
    passes -write-settles."""
    unlisted = sorted(set(_nodes(tf)) - writing)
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
    # The reviewed map in a block comment, and the instance made of another.
    other = '  for_each = tomap({\n    "tr-fastpath-17" = { zone = "us-central1-a" }\n  })\n'
    hidden = 'resource "google_compute_instance" "fastpath_node" {\n  /*\n  for_each = {\n' + quoted + "  }\n  */\n"
    for wrong in (
        hidden + other + "\n  name = each.key\n}\n",
        # The same with no block comment: two for_each in the instance.
        head + quoted + "  }\n" + other + "\n  name = each.key\n}\n",
        # A block comment before the instance, or after it.
        "/* a note */\n" + head + quoted + tail,
        head + quoted + tail + "/*\n" + head + quoted + tail + "*/\n",
    ):
        with pytest.raises(AssertionError):
            _nodes(wrong)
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
        # A brace and a comment's mark in a block comment would hide the entry after them.
        head + '    "tr-fastpath-19" = { zone = "" /* } # */ }, tr-fastpath-21 = { zone = "us-central1-a" }\n' + tail,
        head + quoted + "    /* a note */\n" + tail,
    ):
        with pytest.raises(AssertionError):
            _nodes(wrong)
    assert _nodes((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"))


def _script(unit: str = WRITING_UNIT, before: str = "") -> str:
    """A startup script that writes the unit, as the template does."""
    return (
        "#!/bin/bash\n" + before + "cat > /etc/systemd/system/fastpath.service <<UNIT\n[Service]\n" + unit
        + "$edge_flags $snapshot_flags\nKillSignal=SIGTERM\nUNIT\n"
    )


def test_the_unit_is_held_by_its_reviewed_lines() -> None:
    """The unit passes the check only as it was reviewed: -write-settles in its
    place, bare, once, and named nowhere else in the script."""
    _assert_unit_writes_marked_settles(_script())
    flag = "  -write-settles \\\n"
    assert WRITING_UNIT.count(flag) == 1
    for wrong in (
        # The unit that main has now: no flag.
        _script(WRITING_UNIT.replace(flag, "")),
        # A flag that takes a value takes the next argument, also one that begins with a dash.
        _script(WRITING_UNIT.replace(
            "  -roles admission,auditor \\\n", "  -roles -write-settles -roles admission,auditor \\\n").replace(flag, "")),
        _script(WRITING_UNIT.replace("  -topics ${topics} \\\n", "  -topics \\\n")),
        _script(WRITING_UNIT.replace("  -address $address \\\n", "")),
        # Off, or said in another way than the reviewed one.
        _script(WRITING_UNIT.replace(flag, "  -write-settles=false \\\n")),
        _script(WRITING_UNIT.replace(flag, "  -write-settles=true \\\n")),
        _script(WRITING_UNIT.replace(flag, "  --write-settles \\\n")),
        _script(WRITING_UNIT.replace(flag, "  -write-settles false \\\n")),
        # Twice, in the unit or in a variable that the unit's last line expands.
        _script(WRITING_UNIT.replace(flag, flag + flag)),
        _script(WRITING_UNIT + "-write-settles=false "),
        _script(before='edge_flags="-edge-address $x:8081 -write-settles=false"\n'),
        _script(WRITING_UNIT.replace(flag, "  -write-settles $settle_flags \\\n"), before='settle_flags="-write-settles=false"\n'),
        # A second unit, or a second command.
        _script() + "ExecStart=/opt/fastpath/fastpath -roles admission\n",
        _script() + _script(),
        _script(WRITING_UNIT + "$edge_flags\nExecStart=/opt/fastpath/loadgen -check -front a\n"),
        _script() + "ExecStart=/opt/fastpath/loadgen -front a\n",
        _script() + "ExecStart=/opt/fastpath/loadgen -check -front a\nExecStart=/opt/fastpath/loadgen -check -front b\n",
        "",
    ):
        assert wrong != _script()
        with pytest.raises(AssertionError):
            _assert_unit_writes_marked_settles(wrong)
    # The cell check unit's loadgen command outside fastpath.service is allowed.
    _assert_unit_writes_marked_settles(_script() + "ExecStart=/opt/fastpath/loadgen -check -front http://$address\n")


def test_the_commands_flags_are_read_as_main_declares_them() -> None:
    """What the reviewed lines stand on: the seven flags before
    -write-settles each take a value, so it is not one of theirs."""
    main = (ROOT / "fastpath" / "cmd" / "fastpath" / "main.go").read_text(encoding="utf-8")
    _assert_command_takes_the_units_flags(main)
    assert [f"-{name}" for name in VALUE_FLAGS] == re.findall(r"^  (-[a-z-]+) \S+ \\$", WRITING_UNIT, re.MULTILINE)
    for wrong in (
        main.replace('roles := flag.String("roles",', 'roles := flag.Bool("roles",', 1),
        main.replace('flag.StringVar(&cfg.Region, "region",', 'flag.BoolVar(&cfg.Region, "region",', 1),
        main.replace('flag.BoolVar(&cfg.WriteSettles, "write-settles", false,', 'flag.BoolVar(&cfg.WriteSettles, "write-settles", true,', 1),
        main.replace('flag.BoolVar(&cfg.WriteSettles, "write-settles", false,', 'flag.StringVar(&cfg.WriteSettles, "write-settles", "",', 1),
        main.replace('topics := fs.String("topics",', 'topics := fs.String("topic",', 1),
        main.replace("\tproject, name := logFlags(flag.CommandLine)\n",
                     '\tproject, name := logFlags(flag.NewFlagSet("", flag.ExitOnError))\n', 1),
        # The reviewed declaration in a comment, and the flag given to nothing that the service reads.
        main.replace('\tflag.BoolVar(&cfg.WriteSettles, "write-settles", false,',
                     '\t// flag.BoolVar(&cfg.WriteSettles, "write-settles", false,\n'
                     '\tflag.BoolVar(new(bool), "write-settles", false,', 1),
        main.replace('\tflag.BoolVar(&cfg.WriteSettles, "write-settles", false,',
                     '\t/*\n\tflag.BoolVar(&cfg.WriteSettles, "write-settles", false,\n\t*/\n'
                     '\tflag.BoolVar(new(bool), "write-settles", false,', 1),
        main.replace('\tflag.BoolVar(&cfg.WriteSettles, "write-settles", false,',
                     '\tflag.BoolVar(new(bool), "write-settles", false, "")\n'
                     '\tflag.BoolVar(&cfg.WriteSettles, "write-settles", false,', 1),
        main.replace('\tflag.BoolVar(&cfg.WriteSettles, "write-settles", false,',
                     '\tif false { flag.BoolVar(&cfg.WriteSettles, "write-settles", false,', 1),
        # One of the seven, the same way: a bool where the unit gives a value.
        main.replace('\tflag.StringVar(&cfg.Region, "region",',
                     '\t// flag.StringVar(&cfg.Region, "region",\n\tflag.BoolVar(new(bool), "region", false, "") //', 1),
    ):
        assert wrong != main
        with pytest.raises(AssertionError):
            _assert_command_takes_the_units_flags(wrong)


def test_only_listed_writing_nodes_pass_the_fleet_check() -> None:
    """Every node in Terraform's map must be listed as made with the flag, so
    nodes made without it (also higher-numbered ones, made going back) fail."""
    head = 'resource "google_compute_instance" "fastpath_node" {\n  for_each = {\n'
    tail = "  }\n}\n"
    # A list of this test's own: the file's changes with every node that is made.
    listed = frozenset({"tr-fastpath-19", "tr-fastpath-20"})

    def tf_with(*names: str) -> str:
        lines = "".join(f'    "{name}" = {{ zone = "us-central1-a" }}\n' for name in names)
        return head + lines + tail

    _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-19", "tr-fastpath-20"), listed)
    _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-19"), listed)

    with pytest.raises(AssertionError, match="tr-fastpath-17.*tr-fastpath-18"):
        _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-17", "tr-fastpath-18"), listed)

    # Nodes made going back were made without -write-settles and are never
    # listed, so turning the setting on again still fails.
    with pytest.raises(AssertionError) as rolled_back:
        _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-21", "tr-fastpath-22"), listed)
    message = str(rolled_back.value)
    assert "tr-fastpath-21" in message and "tr-fastpath-22" in message
    assert "adds its name to WRITING_NODES in the same change" in message

    with pytest.raises(AssertionError, match="tr-fastpath-21"):
        _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-19", "tr-fastpath-21"), listed)
    # One made with the flag in an ordinary replacement, and listed, passes.
    _assert_every_node_is_listed_as_writing(tf_with("tr-fastpath-20", "tr-fastpath-21"), listed | {"tr-fastpath-21"})
    # The file's own list is what the fleet is held to.
    assert _assert_every_node_is_listed_as_writing.__defaults__ == (WRITING_NODES,)


def _one_line(block: str) -> str:
    """A fenced block of one command line, as the shell reads it: the spaces
    before it are the document's, and nothing else is taken off it."""
    lines = block.split("\n")
    assert len(lines) == 2 and lines[1] == "", lines
    command = lines[0].lstrip(" ")
    assert command and command == command.strip(), "a command line with more about it than plain spaces before it"
    return command


def test_the_runbooks_live_flag_check_reads_the_flag_in_its_place(tmp_path: Path) -> None:
    """The live check in 'Marking settles' prints every argument of
    /proc/PID/cmdline that has write-settles in it, and exits nonzero unless
    there is one, the bare -write-settles, after the seven flags that the unit
    passes before it and their values."""
    runbook = RUNBOOK.read_text(encoding="utf-8")
    section = runbook[runbook.index("## Marking settles") : runbook.index("### Stopping, and going back")]
    blocks = [block for block in re.findall(r"^ *```bash\n(.*?)^ *```$", section, re.MULTILINE | re.DOTALL)
              if _LIVE_CMDLINE_PREFIX in block]
    assert len(blocks) == 1, blocks
    command = _one_line(blocks[0])
    assert command.startswith(f"(set -o pipefail; {_LIVE_CMDLINE_PREFIX} | "), command
    # Nothing but the document's own spaces is taken off the line: a space that is not one, before
    # the command's name, is the first character of that name to the shell.
    for other_space in ("\u00a0", "\t", "\u2003"):
        for changed in (blocks[0].replace("(set -o", other_space + "(set -o", 1), blocks[0][:-1] + other_space + "\n"):
            with pytest.raises(AssertionError, match="plain spaces"):
                _one_line(changed)
    # Arguments end at their NULs, and a line's end within one is made a carriage return
    # before the NULs are made lines' ends, so it ends no line of awk's.
    # It runs in a shell of its own with pipefail, so that a read which failed ends it nonzero.
    assert command.startswith(f"(set -o pipefail; {_LIVE_CMDLINE_PREFIX} | tr '\\n\\0' '\\r\\n' | awk '"), command
    assert command.endswith("')") and command.count(" | ") == 2 and command.count("(set ") == 1
    # The check's flags and place are the unit's.
    assert f'split("{" ".join("-" + name for name in VALUE_FLAGS)}", want, " ")' in command
    assert f"NR <= {2 * len(VALUE_FLAGS)} " in command and f"at == {2 * len(VALUE_FLAGS) + 2} " in command
    check_command = command.replace(_LIVE_CMDLINE_PREFIX, 'cat "$CMDLINE"', 1)

    values = ["admission,auditor", "10.0.0.2:8080", "us-central1", "projects/p/instances/i/databases/d", "p", "k",
              "settle-log,records"]
    head = ["/opt/fastpath/fastpath"]
    for name, value in zip(VALUE_FLAGS, values, strict=True):
        head += [f"-{name}", value]
    tail = ["-subscriptions", "auditor,stager", "-edge-address", "10.0.0.2:8081"]
    flag = "-write-settles"

    def without(index: int) -> list[str]:
        return head[:index] + head[index + 1 :]

    cases: list[tuple[str, list[str], bool, list[str]]] = [
        ("as the unit has it", [*head, flag, *tail], True, [flag]),
        ("as the unit has it, and nothing after", [*head, flag], True, [flag]),
        # A flag that takes a value takes the next argument, also one that begins with a dash.
        ("a value of -roles", [head[0], "-roles", flag, *head[1:], *tail], False, [flag]),
        ("a value of -topics", [*head[:-1], flag, *tail], False, [flag]),
        ("a value of -subscriptions", [*head, "-subscriptions", flag, *tail[2:]], False, [flag]),
        ("after the unit's other flags", [*head, *tail, flag], False, [flag]),
        ("a value left out before it", [*without(4), flag, *tail], False, [flag]),
        ("a flag left out before it", [*without(3), flag, *tail], False, [flag]),
        ("another flag in a place of the seven", [*head[:13], "-topic", head[14], flag, *tail], False, [flag]),
        ("two dashes on one of the seven", [head[0], "--roles", *head[2:], flag, *tail], False, [flag]),
        ("bare, then off", [*head, flag, *tail, "-write-settles=false"], False, [flag, "-write-settles=false"]),
        ("off, then bare", [*head, "-write-settles=false", flag, *tail], False, ["-write-settles=false", flag]),
        ("off", [*head, "-write-settles=false", *tail], False, ["-write-settles=false"]),
        ("on, said otherwise", [*head, "-write-settles=true", *tail], False, ["-write-settles=true"]),
        ("two dashes", [*head, "--write-settles", *tail], False, ["--write-settles"]),
        ("twice", [*head, flag, flag, *tail], False, [flag, flag]),
        ("a value of -roles, and in its place too", [head[0], "-roles", flag, *head[3:], flag, *tail], False,
         [flag, flag]),
        ("in a value after it", [*head, flag, "-subscriptions", "auditor,write-settles"], False,
         [flag, "auditor,write-settles"]),
        ("no flag", [*head, *tail], False, []),
        ("empty", [], False, []),
        # A line's end within an argument ends no argument: the value of -topics is one, to its NUL.
        ("the name after a line's end in a value", [*head[:14], "settle-log,records\n-write-settles", "-topics",
                                                     "settle-log,records", *tail], False,
         ["settle-log,records\r-write-settles"]),
        ("the flag with a line's end after it", [*head, "-write-settles\n", *tail], False, ["-write-settles\r"]),
        ("a line's end in a value before it", [*head[:4], "us-central1\nx", *head[5:], flag, *tail], True, [flag]),
        ("a line's end and a flag's name in a value before it",
         [*head[:2], "admission\n-address", *head[3:], flag, *tail], True, [flag]),
    ]
    # A read that gives the unit's arguments and then fails: the line prints the flag and does not exit 0.
    failing_command = command.replace(_LIVE_CMDLINE_PREFIX, '{ cat "$CMDLINE"; exit 7; }', 1)
    cases += [("as the unit has it, from a read that then failed", [*head, flag, *tail], False, [flag])]
    for label, argv, passes, expected_lines in cases:
        cmdline = tmp_path / f"{len(list(tmp_path.iterdir()))}.cmdline"
        cmdline.write_bytes(b"".join(arg.encode("utf-8") + b"\0" for arg in argv))
        # Its output is read as the bytes that it wrote: read as text, a carriage return is a line's end.
        ran = subprocess.run(  # noqa: S603 - the runbook's own one-line live check on a temp cmdline
            ["bash", "-c", failing_command if "then failed" in label else check_command],  # noqa: S607
            capture_output=True, check=False,
            env={"PATH": os.environ["PATH"], "CMDLINE": str(cmdline)},
        )
        printed = ran.stdout.decode("utf-8")
        assert (ran.returncode == 0) is passes, (label, ran.returncode, printed, ran.stderr)
        assert printed == "".join(line + "\n" for line in expected_lines), (label, printed)

    missing = tmp_path / "missing.cmdline"
    ran = subprocess.run(  # noqa: S603 - the runbook's own one-line live check when /proc/PID/cmdline cannot be read
        ["bash", "-c", check_command], capture_output=True, text=True, check=False,  # noqa: S607
        env={"PATH": os.environ["PATH"], "CMDLINE": str(missing)},
    )
    assert ran.returncode != 0 and ran.stdout == "", (ran.returncode, ran.stdout, ran.stderr)
    # What the gate says of the check, beside the command.
    flat = " ".join(section.split())
    for sentence in (
        "it prints every argument of the running command that has `write-settles` in it, and exits nonzero "
        "unless there is one, the bare `-write-settles`, in the place that the unit gives it: after the seven "
        "flags that the unit passes before it, each with its value",
        "The line runs in a shell of its own with `pipefail`, so a read of the arguments that failed, also after "
        "it gave some of them, makes it exit nonzero.",
        "An argument ends at its NUL, so a line's end within one is made a carriage return before the NULs are "
        "made lines' ends: it begins no argument of its own.",
        "A flag that takes a value takes the next argument whatever that is, so a `-write-settles` in another "
        "place can be a value that some flag took, and writes nothing.",
    ):
        assert sentence in flat, sentence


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
    head = (ROOT / FRONT_DOOR).read_text(encoding="utf-8")
    now = _requests_with_a_row(head)
    assert len(now) >= 4, sorted(now)
    # Every field that is a row's is declared so: none of another tag is left out of the question.
    assert len(re.findall(r"^\tRow\s+\*RowOf\b", head, re.MULTILINE)) == len(re.findall(ROW_FIELD, head, re.MULTILINE)) == len(now)
    made_up = ('type A struct {\n\tRow *RowOf `json:",omitempty"`\n}\n'
               'type B struct {\n\tRow *RowOf `json:"-"`\n}\n'
               'type C struct {\n\tRow *RowOf\n}\n')
    assert _requests_with_a_row(made_up) == {"A"}
    # A declaration that a block comment holds declares nothing: such a source is not read.
    with pytest.raises(AssertionError, match="block comment"):
        _requests_with_a_row(made_up.replace('\tRow *RowOf `json:",omitempty"`\n',
                                             '\t/*\n\tRow *RowOf `json:",omitempty"`\n\t*/\n\tRow *RowOf `json:"-"`\n'))
    # The row's own members are what the router sends, each declared so that the decoder takes it.
    assert _row_of(head) == ROW_OF
    settle = (ROOT / "src" / "trusted_router" / "services" / "fastpath_settle.py").read_text(encoding="utf-8")
    sent = [line for line in settle.splitlines() if line.strip().startswith('return {"Admission": admitted')]
    assert len(sent) == 2 and set(re.findall(r'"(\w+)": ', " ".join(sent))) == {name for name, _, _ in ROW_OF}
    row = 'type RowOf struct {\n\t// Its admission.\n\tAdmission string\n\tUnmarked bool `json:",omitempty"`\n}\n'
    assert _row_of(row) == [ROW_OF[0], ROW_OF[3]]
    assert _row_of(row.replace('`json:",omitempty"`', '`json:"-"`'))[1] != ROW_OF[3]
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    pinned = re.findall(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"$', tf, re.MULTILINE)
    assert len(pinned) == 1, pinned
    released = _source_at(pinned[0], FRONT_DOOR)
    then = _requests_with_a_row(released)
    assert now <= then, f"the pinned release {pinned[0][:9]} takes no Row in {sorted(now - then)}"
    missing = [member for member in ROW_OF if member not in _row_of(released)]
    assert not missing, f"the pinned release {pinned[0][:9]} does not take {missing} of a row"
    _assert_one_field_takes_each(released, f"the pinned release {pinned[0][:9]}")


def test_one_field_and_no_other_takes_each_member_that_a_router_sends() -> None:
    """A field more whose tag names a member that the router sends takes
    that member, and with another type refuses the request, though all that
    is asked for is declared. This tree's front door has none, whatever is
    pinned: the pinned release is held to the same where the setting is on."""
    head = (ROOT / FRONT_DOOR).read_text(encoding="utf-8")
    assert _row_of(head) == ROW_OF and len(_requests_with_a_row(head)) >= 4
    _assert_one_field_takes_each(head, "this tree")
    whole = ('type RowOf struct {\n\tAdmission string\n\tLease     string\n\tEndOfLife time.Time\n'
             '\tUnmarked bool `json:",omitempty"`\n}\n'
             'type SettleOf struct {\n\tEnvelope string\n\tRow      *RowOf `json:",omitempty"`\n}\n')
    _assert_one_field_takes_each(whole, "made up")
    with pytest.raises(AssertionError, match="RowOf has another field that takes Unmarked"):
        _assert_one_field_takes_each(whole.replace("\tUnmarked bool", '\tLegacy int `json:"Unmarked"`\n\tUnmarked bool'), "made up")
    with pytest.raises(AssertionError, match="SettleOf has another field that takes Row"):
        _assert_one_field_takes_each(whole.replace("\tEnvelope string\n", '\tEnvelope string `json:"Row"`\n'), "made up")
    # A field that takes nothing is no rival, though it is called as the member is.
    _assert_one_field_takes_each(whole.replace("\tEnvelope string\n", '\tROW string `json:"-"`\n'), "made up")
    with pytest.raises(AssertionError, match="SettleOf has another field that takes Row"):
        _assert_one_field_takes_each(whole.replace("\tEnvelope string\n", "\tROW string\n"), "made up")
    # A tag that would be read otherwise than the decoder reads it is refused: one with another key
    # before the decoder's, whose name this would take, and a name that is written with an escape.
    for tag in ('`myjson:"old" json:"Row"`', '`json:"R\\u006fw"`', '`json:"Row" yaml:"row"`', "`json:\"Row\" `"):
        with pytest.raises(AssertionError, match="a tag that is not read here"):
            _assert_one_field_takes_each(whole.replace("\tEnvelope string\n", f"\tLegacy int {tag}\n"), "made up")


def test_every_node_was_made_with_the_unit_that_writes_marked_settles() -> None:
    if not _asked():
        return
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    _assert_unit_writes_marked_settles(script)
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert "ignore_changes = [metadata_startup_script]" in tf
    _assert_every_node_is_listed_as_writing(tf)
    # The release that the nodes run reads the unit's flags as the lines were reviewed.
    pinned = re.findall(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"$', tf, re.MULTILINE)
    assert len(pinned) == 1, pinned
    _assert_command_takes_the_units_flags(_source_at(pinned[0], "fastpath/cmd/fastpath/main.go"))
