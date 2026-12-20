"""The routers name rows only for a fleet of nodes that can take one.

With `TR_FASTPATH_MARKED_SETTLES` on, every leased settle, heartbeat, refund
and disposition read that a router sends a node carries `Row`, also while
nobody is marked. A node of a release from before the field refuses such a
call: its decoder takes no member that it does not know. And a node whose unit
does not pass `-write-settles` writes no marked settle's rows. A node keeps the
startup script that it was made with (`ignore_changes`), so one made before the
flag never passes it, whatever is pinned.

The setting is deployed to every region when the change that turns it on is
merged. So that change cannot be merged before the nodes were replaced: this
fails until the repository pins a release whose requests have the field, its
unit passes the flag, and it has no node from before the flag
(docs/runbooks/fastpath-deploy.md, "Marking settles" and "A flag the unit
passes").

The fleet is asked this only while the setting is on. Going back sets it off
first and deploys that ("Stopping, and going back", step 5), and only then
gives nodes the older unit and pin (step 7): with the setting off no router
names a row, so an older fleet is right, and these ask nothing of it. Turning
the setting on again asks it all again.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.test_fastpath_p1 import _source_at, _unit_flags

ROOT = Path(__file__).resolve().parents[1]
FRONT_DOOR = "fastpath/internal/frontdoor/frontdoor.go"
# The first node made with the unit that passes -write-settles.
FIRST_WRITING_NODE = 19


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


def _nodes(tf: str) -> list[int]:
    """The numbers of the nodes that Terraform makes: every entry of the
    instance's map, whether its key is quoted or not."""
    head, opens, closes = 'resource "google_compute_instance" "fastpath_node" {\n', "\n  for_each = {\n", "\n  }\n"
    assert tf.startswith(head) or "\n" + head in tf, "no instance of the nodes"
    resource = tf[tf.index(head) :]
    resource = resource[: resource.index("\n}\n")]
    assert resource.count(opens) == 1 and closes in resource[resource.index(opens) :], "no map of nodes"
    block = resource[resource.index(opens) + len(opens) - 1 :]
    block = block[: block.index(closes)]
    entries = [line.strip() for line in block.splitlines() if line.strip() and not line.strip().startswith("#")]
    numbers = [re.fullmatch(r'"?tr-fastpath-(\d+)"?\s*=\s*\{.*\}', entry) for entry in entries]
    assert entries and all(numbers), entries
    return [int(number.group(1)) for number in numbers if number]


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
    """An entry counts whether its key is quoted or not, and nothing in the
    map is passed over."""
    head = 'resource "google_compute_instance" "fastpath_node" {\n  # A note.\n  for_each = {\n'
    tail = "  }\n\n  name = each.key\n}\n"
    quoted = '    "tr-fastpath-19" = { zone = "us-central1-a" }\n'
    bare = '    tr-fastpath-18 = { zone = "us-central1-b" }\n'
    assert _nodes(head + quoted + "    # A note.\n" + bare + tail) == [19, 18]
    for wrong in (head + tail, head + quoted + '    "tr-other-1" = { zone = "us-central1-a" }\n' + tail, quoted):
        with pytest.raises(AssertionError):
            _nodes(wrong)
    assert _nodes((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"))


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
    # The unit's command passes the flag: a line of the script that only spells it does not.
    assert "write-settles" in _unit_flags(script), sorted(_unit_flags(script))
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert "ignore_changes = [metadata_startup_script]" in tf
    nodes = _nodes(tf)
    before = sorted(number for number in nodes if number < FIRST_WRITING_NODE)
    assert before == [], f"nodes {before} were made before the unit passed -write-settles"
