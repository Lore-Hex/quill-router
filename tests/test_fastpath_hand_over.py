"""The hand-over from nodes 17 and 18 to 19 and 20: `docs/runbooks/fastpath-deploy.md`,
"A flag the unit passes".

A person makes it once, from a text that was reviewed as it stands. The text is of two
releases, which do not change, and it relies on what Terraform makes of a node and of
the edge's backend, on where Terraform keeps its state, and on the apply workflow with
its two checks. Each of those is held here as it was read, by its digest: a change to
one of them fails here until the text has been read again against the change, and the
new digest is written down with it. Nothing here says what a release's binary does:
that is for the release's own tests, at its commit.

When the hand-over has been made, its section goes, and this file with it.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# The release that 17 and 18 run, and the pin, which 19 and 20 run and whose `fastpathctl` is used.
RUNS = "f09be9f6d1650d1e917443682ade436f32ce85f6"
PINNED = "0be5c34b0694e9f03472729c422c01907bbc19e0"
# What the gate compares a node's binary with: the two releases' entries, as they were read.
DIGESTS = {
    RUNS: {
        "fastpath": "de23e122a0e53fecaee1c014bbe6fc634f5f3bfde9db639d9c02719b0dd5e1b2",
        "sha256sums": "e74c9845b947a02e49411f4d1d5fbe04b075ba210dd8f8a8b5b08c1eb8788af9",
    },
    PINNED: {
        "fastpath": "32026627cd3fa59df0daea72fd8bd86f6c5dc1220c7946b0306abca1fd394dfc",
        "sha256sums": "84532cd52be73097e10873f50932e5f528dcd245e68fe648d09e2587d62ec4a3",
    },
}
# The pair that goes: no other machine is ever named as retiring by this hand-over.
GOES = {"tr-fastpath-17", "tr-fastpath-18"}

# The sha256 of each thing that was read, as it was read.
READ = {
    "the hand-over's text": "b367b2d3e8b04da3a8f1a29915d6f63045905a5b03e482e8bff8748496dbfe26",
    "the nodes' resource, after its map": "6d9c5b6e7a2abb212f988cc97b6f50d9d4c12a62b2aaca8ccbf2036d48c930db",
    "the edge's backend, with nothing retiring": "c9a4d4c134a38c072f45ec67afd7ffe78afdff45c234fe2be370fe4fa6134bab",
    "infra/backend.tf": "28c4888436be70854c4177610550709e3ca78e83fb7b33d3dd7e9e910087a45c",
    ".github/workflows/infra-apply.yml": "04ef079eb7a6f9a5ba9568caaab3826d63e22d05f5927778d6f780ec551c2caf",
    "scripts/deploy/check_apply_is_of_main.py": "5b796565e20e34e5432093777534479a8c39304bb5d2d4d53b023fa496a8e808",
    "scripts/deploy/check_terraform_plan.py": "4cb97b38bcb8713b9e9948fccf55f1e1fc3a97e4961957f737e9261bd32caed2",
}


def _held(what: str, text: str) -> None:
    """`what` is as it was read, or the test says what to do about it."""
    now = hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert now == READ[what], (
        f"{what} is not as it was when the hand-over's text was reviewed (docs/runbooks/fastpath-deploy.md, "
        f'"A flag the unit passes"). Read that text again against the change. Where it still holds, write the '
        f"new digest for it in tests/test_fastpath_hand_over.py, in the same change: {now}. Where the "
        f"hand-over has been made, its section goes, and this file with it."
    )


def _file(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def _section() -> str:
    runbook = _file("docs", "runbooks", "fastpath-deploy.md")
    first, after = "## A flag the unit passes\n", "## Turning the record comparer on\n"
    assert runbook.count(first) == 1 and runbook.count(after) == 1
    return runbook[runbook.index(first) : runbook.index(after)]


def _nodes(tf: str) -> tuple[list[str], str]:
    """The nodes' resource: the machines that its map names, and all of the
    resource that follows the map. What is before the map is comment alone,
    and the map is an entry to a line."""
    start = tf.index('resource "google_compute_instance" "fastpath_node" {\n')
    block = tf[start : tf.index("\n}\n", start) + len("\n}\n")]
    opened, mark = block.index("  for_each = {\n"), "\n  }\n"
    closed = block.index(mark, opened) + len(mark)
    assert all(line.startswith("  #") for line in block[:opened].splitlines()[1:])
    entries = block[opened:closed].splitlines()[1:-1]
    names = [found.group(1) for found in (re.fullmatch(r'    "(tr-fastpath-\d+)" = \{[^{}]*\}', line) for line in entries)
             if found]
    assert len(names) == len(entries) == len(set(names)), entries
    return names, block[closed:]


def _backend(tf: str) -> tuple[list[str], str]:
    """The edge's backend file: the machines that it names as retiring, and
    the file with none named. The list is one line."""
    lists = re.findall(r"^  fastpath_edge_retiring = \[(.*)\]$", tf, re.MULTILINE)
    assert len(lists) == 1 and tf.count("fastpath_edge_retiring =") == 1, lists
    names = re.findall(r'"([^"]*)"', lists[0])
    assert lists[0] == ", ".join(f'"{name}"' for name in names), lists
    return names, tf.replace(f"  fastpath_edge_retiring = [{lists[0]}]\n", "  fastpath_edge_retiring = []\n")


def _in_order(names: list[str], retiring: list[str]) -> bool:
    """No machine retires but one of the pair that goes, none is named twice,
    and the two that stay are both in the map before one of the pair retires
    or is gone from it."""
    stay = {"tr-fastpath-19", "tr-fastpath-20"} <= set(names)
    return (set(retiring) <= GOES and len(retiring) == len(set(retiring))
            and (stay or (not retiring and GOES <= set(names))))


def test_the_text_is_the_one_that_was_reviewed() -> None:
    """Every sentence and every command of the hand-over, as they were
    reviewed: the text is one that a person follows, and a word of it changed
    is a step changed."""
    _held("the hand-over's text", _section())


def test_the_releases_are_the_two_that_the_text_is_of() -> None:
    """What the text says of a node's process is of the release that the
    node runs. The pin is the release that it was written for, the text names
    both, and the digests that the gate compares a binary with are theirs."""
    tf = _file("infra", "fastpath.tf")
    assert re.findall(r'^ *fastpath_release *= *"([^"]*)"$', tf, re.MULTILINE) == [PINNED]
    flat = " ".join(_section().split())
    assert flat.count(f"`{RUNS[:9]}` on 17 and 18, and the pin, `{PINNED[:9]}`, on 19 and 20.") == 1
    for release, entry in DIGESTS.items():
        written = (f'    "{release}" = {{\n      fastpath   = "{entry["fastpath"]}"\n'
                   f'      sha256sums = "{entry["sha256sums"]}"\n    }}\n')
        assert tf.count(written) == 1 and tf.count(f'"{release}"') == 2 - (release != PINNED), release


def test_what_terraform_makes_of_a_node_and_of_the_backend_is_as_it_was_read() -> None:
    """The text relies on how Terraform changes a node (which it may stop to
    change, and whose startup script it leaves), on the backend having each
    node's group but those of the machines named as retiring, and on the one
    state that the workflow and a hand apply both lock. A node may join the
    map or leave it, and a machine of the pair that goes may be named as
    retiring: those are the hand-over's own changes. Nothing else of these
    changes unread."""
    names, after_the_map = _nodes(_file("infra", "fastpath.tf"))
    _held("the nodes' resource, after its map", after_the_map)
    retiring, with_none = _backend(_file("infra", "fastpath_edge_backend.tf"))
    _held("the edge's backend, with nothing retiring", with_none)
    _held("infra/backend.tf", _file("infra", "backend.tf"))
    # No machine retires but one of the pair that goes, and the two that stay are there when one does.
    assert _in_order(names, retiring), (names, retiring)


def test_the_apply_workflow_and_its_checks_are_as_they_were_read() -> None:
    """5 relies on the run that a merge starts: on what it plans and applies,
    on its refusing a plan that deletes, and on its refusing a run that is not
    of main's newest change of these paths."""
    for path in (".github/workflows/infra-apply.yml", "scripts/deploy/check_apply_is_of_main.py",
                 "scripts/deploy/check_terraform_plan.py"):
        _held(path, _file(*path.split("/")))


def test_the_readers_of_this_file_read_what_they_say() -> None:
    """The two readers above take the hand-over's own changes and nothing
    else: a node more or fewer in the map, and the pair that goes named as
    retiring."""
    tf = _file("infra", "fastpath.tf")
    names, after = _nodes(tf)
    entry = next(line for line in tf.splitlines() if line.startswith(f'    "{names[0]}" = {{'))
    more = tf.replace(entry + "\n", entry + "\n" + entry.replace(names[0], "tr-fastpath-99") + "\n")
    assert _nodes(more) == ([names[0], "tr-fastpath-99", *names[1:]], after)
    assert _nodes(tf.replace(entry + "\n", "")) == (names[1:], after)
    # Anything else of the resource is in what is held.
    for old, new in (("  allow_stopping_for_update = true\n", "  allow_stopping_for_update = false\n"),
                     ("    ignore_changes = [metadata_startup_script]\n", "    /* ignore_changes = [metadata_startup_script] */\n"),
                     ("  machine_type = each.value.machine_type\n", '  machine_type = "e2-standard-8"\n')):
        assert after.count(old) == 1 and tf.count(old) >= 1, old
        assert _nodes(tf.replace(old, new))[1] != after
    backend = _file("infra", "fastpath_edge_backend.tf")
    retiring, with_none = _backend(backend)
    named = backend.replace("  fastpath_edge_retiring = [" + ", ".join(f'"{name}"' for name in retiring) + "]\n",
                            '  fastpath_edge_retiring = ["tr-fastpath-17", "tr-fastpath-18"]\n')
    assert _backend(named) == (["tr-fastpath-17", "tr-fastpath-18"], with_none)
    for old, new in (("  health_checks   = [google_compute_health_check.fastpath_edge.id]\n",
                      "  health_checks   = [google_compute_health_check.gateway.id]\n"),
                     ("      if !contains(local.fastpath_edge_retiring, name)\n", "")):
        assert with_none.count(old) == 1, old
        assert _backend(backend.replace(old, new))[1] != with_none
    # The order that the hand-over keeps, on each tree on its way and on trees that are not on it.
    n17, n18, n19, n20 = (f"tr-fastpath-{node}" for node in (17, 18, 19, 20))
    for there, going, in_order in (
        ([n17, n18, n19], [], True), ([n17, n18, n19, n20], [], True), ([n17, n18, n19, n20], [n17, n18], True),
        ([n18, n19, n20], [n17, n18], True), ([n17, n19, n20], [n18], True), ([n19, n20], [n17, n18], True),
        ([n19, n20], [], True),
        ([n17, n18, n19], [n17], False),  # 20 is not there yet
        ([n17, n19], [], False), ([n18, n19], [], False), ([n17, n18], [n17], False),
        ([n17, n18, n19, n20], [n19], False), ([n17, n18, n19, n20], [n17, n20], False),  # one that stays
        ([n17, n18, n19, n20], [n17, n17], False),
    ):
        assert _in_order(there, going) is in_order, (there, going)
    # And a digest is of one text: none of the seven takes another text for the one that was read.
    assert len(READ) == 7
    for what in READ:
        with pytest.raises(AssertionError, match=r"^.* is not as it was when the hand-over's text was reviewed"):
            _held(what, "another text")
