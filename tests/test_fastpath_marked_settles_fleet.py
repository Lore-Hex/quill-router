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
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.test_fastpath_p1 import _source_at

ROOT = Path(__file__).resolve().parents[1]
FRONT_DOOR = "fastpath/internal/frontdoor/frontdoor.go"
# The first node made with the unit that passes -write-settles.
FIRST_WRITING_NODE = 19


def _requests_with_a_row(source: str) -> set[str]:
    """The request types of the front door that carry the row they are of."""
    types = re.findall(r"^type (\w+) struct \{\n(.*?)^\}", source, re.MULTILINE | re.DOTALL)
    return {name for name, body in types if re.search(r"^\tRow\s+\*RowOf\b", body, re.MULTILINE)}


def test_the_routers_name_rows() -> None:
    """What this file guards: the setting is on in every region, a literal."""
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text(encoding="utf-8")
    assert re.findall(r'^ *"TR_FASTPATH_MARKED_SETTLES=([^"]*)"$', rollout, re.MULTILINE) == ["true"]


def test_the_pinned_release_takes_a_row_in_every_request_that_names_one() -> None:
    now = _requests_with_a_row((ROOT / FRONT_DOOR).read_text(encoding="utf-8"))
    assert len(now) >= 4, sorted(now)
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    pinned = re.findall(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"$', tf, re.MULTILINE)
    assert len(pinned) == 1, pinned
    then = _requests_with_a_row(_source_at(pinned[0], FRONT_DOOR))
    assert now <= then, f"the pinned release {pinned[0][:9]} takes no Row in {sorted(now - then)}"


def test_every_node_was_made_with_the_unit_that_writes_marked_settles() -> None:
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    assert [line.strip() for line in script.splitlines() if "-write-settles" in line] == ["-write-settles \\"]
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert "ignore_changes = [metadata_startup_script]" in tf
    nodes = [int(number) for number in re.findall(r'^\s*"tr-fastpath-(\d+)"\s*=\s*\{', tf, re.MULTILINE)]
    assert nodes, "no node"
    before = sorted(number for number in nodes if number < FIRST_WRITING_NODE)
    assert before == [], f"nodes {before} were made before the unit passed -write-settles"
