"""The hand-over from nodes 17 and 18 to 19 and 20: `docs/runbooks/fastpath-deploy.md`,
"A flag the unit passes".

A person makes it once, from a text that was reviewed as it stands. The text is of two
releases, which do not change, and it relies on what Terraform makes of a node and of
the edge's backend, on the script that a new node starts by, on where Terraform keeps
its state, on the apply workflow with its two checks, and on the row of the alerts'
runbook that it sends a kept settle to. Each of those is held here as it was read, by
its digest: a change to one of them fails here until the text has been read again
against the change, and the new digest is written down with it. How long a router
keeps the serving members' addresses is held by its value. Nothing here says what a
release's binary does: that is for the release's own tests, at its commit.

When the hand-over has been made, its section goes, and this file with it.
"""

from __future__ import annotations

import hashlib
import inspect
import os
import re
import subprocess
import time
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from trusted_router.config import Settings
from trusted_router.services import fastpath_frontdoor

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
    "the hand-over's text": "5ec0c5b59d1728c08779de435a499abd30e2a3764af89ed07cdbd672fc9c744e",
    "the nodes' resource, after its map": "6d9c5b6e7a2abb212f988cc97b6f50d9d4c12a62b2aaca8ccbf2036d48c930db",
    "the edge's backend, with nothing retiring": "c9a4d4c134a38c072f45ec67afd7ffe78afdff45c234fe2be370fe4fa6134bab",
    "infra/backend.tf": "28c4888436be70854c4177610550709e3ca78e83fb7b33d3dd7e9e910087a45c",
    ".github/workflows/infra-apply.yml": "98dc137cf57e96653b34cbd030905425c6161a08df25cfc67a30d00800a5ac41",
    "scripts/deploy/check_apply_is_of_main.py": "c5248d904a5c3e5a16968613c0b536263a96c61ccd1993789113ce0b30261d98",
    "scripts/deploy/check_terraform_plan.py": "4cb97b38bcb8713b9e9948fccf55f1e1fc3a97e4961957f737e9261bd32caed2",
    "the section For each node replaced": "b85c88d59446519767af2531e9dd3a8e45b41c8200202271d2e9c8bdacdaec40",
    "the section A forced exit": "31a2216d004d1ad46cbca2e6914f18912681c2415606c708353aa6a808b7ddcc",
    "infra/fastpath_node_startup.sh.tftpl": "255853b443f42fbd328fe5e35b89ff40c02ecf0bbf19b3d1d286a51447b9aef7",
    "the alerts' row of settle_quarantined": "9bb962c3735ee83eeebb793988c50d2173cb9a02ce04b5606cfc17532c3ba264",
    "the maps that a node's metadata takes after its own": "dfda6b3b15330720645d45b0e333ad7a9f70cfd326919d6824003a191f00a45b",
}


# What was found to be as it was read, by the tests that ran in this process.
HELD: set[str] = set()


def _held(what: str, text: str) -> None:
    """`what` is as it was read, or the test says what to do about it."""
    now = hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert now == READ[what], (
        f"{what} is not as it was when the hand-over's text was reviewed (docs/runbooks/fastpath-deploy.md, "
        f'"A flag the unit passes"). Read that text again against the change. Where it still holds, write the '
        f"new digest for it in tests/test_fastpath_hand_over.py, in the same change: {now}. Where the "
        f"hand-over has been made, its section goes, and this file with it."
    )
    HELD.add(what)


def _file(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def _part(first: str, after: str) -> str:
    """A section of the runbook, from its heading to the heading that follows it."""
    runbook = _file("docs", "runbooks", "fastpath-deploy.md")
    assert runbook.count(first) == 1 and runbook.count(after) == 1
    return runbook[runbook.index(first) : runbook.index(after)]


def _section() -> str:
    return _part("## A flag the unit passes\n", "## Turning the record comparer on\n")


def _row(kind: str) -> str:
    """The one row of the alerts' table that is of a kind."""
    rows = [line for line in _file("docs", "runbooks", "fastpath-alerts.md").splitlines()
            if line.startswith(f"| `{kind}` |")]
    assert len(rows) == 1, kind
    return rows[0]


class _Members:
    """A database whose one read answers the serving members' addresses that it has then, or fails."""

    def __init__(self, *serving: str) -> None:
        self.serving = list(serving)
        self.fails = False

    def snapshot(self) -> _Members:
        return self

    def __enter__(self) -> _Members:
        return self

    def __exit__(self, *raised: object) -> None:
        return None

    def execute_sql(self, sql: str, timeout: float | None = None) -> list[tuple[str]]:
        assert sql == fastpath_frontdoor.FAST_PATH_FRONT_DOORS
        if self.fails:
            raise RuntimeError("the members were not read")
        return [(address,) for address in self.serving]


# The two sections that the hand-over's text sends its reader to, for a drain's wait and for a forced exit.
SENT_TO = {
    "the section For each node replaced": ("## For each node replaced\n", "## For each auditor member replaced\n"),
    "the section A forced exit": ("## A forced exit\n", "## A record field the auditors must read first\n"),
}
# The two settings of a router's that a node of the release that 17 and 18 run refuses, as the
# environment names them, in either case.
REFUSED_BY_OLDER = re.compile(rb"(?i)TR_FASTPATH_(?:MARKED_SETTLES|HEARTBEAT_RULES)")
# Folders that hold nothing of the repository's own, wherever they are, and the top folders that deploy nothing.
NOT_OURS = {".git", ".claude", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
            ".terraform"}
DEPLOY_NOTHING = {"docs", "tests", "tests-e2e"}


def _names_a_refused_setting(root: Path) -> dict[str, list[str]]:
    """Each file of a tree, outside the folders that deploy nothing, that names one of the two
    settings, with its lines that do. It asks nothing of how a file would set one."""
    found: dict[str, list[str]] = {}
    for folder, folders, files in os.walk(root):
        top = Path(folder) == root
        folders[:] = sorted(name for name in folders if name not in NOT_OURS and not (top and name in DEPLOY_NOTHING))
        for name in sorted(files):
            path = Path(folder, name)
            if not path.is_file():
                continue
            lines = [line.decode("utf-8", "replace") for line in path.read_bytes().splitlines()
                     if REFUSED_BY_OLDER.search(line)]
            if lines:
                found[path.relative_to(root).as_posix()] = lines
    return found


def _are_comments(lines: list[str]) -> bool:
    """Whether each line of the Terraform's begins as a comment."""
    return all(line.lstrip().startswith("#") for line in lines)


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


def _named(sources: list[str], name: str = "SpannerFrontDoors") -> list[str]:
    """Every line of those sources that has a name, the class of the router's doors unless another is
    given, without the spaces around it."""
    return [line.strip() for source in sources for line in source.splitlines() if name in line]


def _is_the_reader(doors: object) -> bool:
    """Whether what a client reads the members by is the reader itself, going by the default clock."""
    return type(doors) is fastpath_frontdoor.SpannerFrontDoors and getattr(doors, "_clock", None) is time.monotonic


def _root() -> str:
    """Every `.tf` file of the root, one after another."""
    return "".join(path.read_text(encoding="utf-8") for path in sorted((ROOT / "infra").glob("*.tf")))


# What Terraform gives the unit's command after the writer's flag with no check of the startup script's.
ONE_WORD = (
    "  fastpath_edge_port         = 8081\n",
    '  fastpath_edge_upstream     = "https://trusted-router-vsjf6qu4la-uc.a.run.app"\n',
    '  fastpath_edge_token_secret = "projects/${local.gcp_project_id}/secrets/trustedrouter-internal-gateway-token/versions/1"\n',
    '  gcp_project_id     = "quill-cloud-proxy"\n',
)


def _one_word(root: str) -> bool:
    """Whether each of those values is given as it was read, once, and its name is given a value
    nowhere else in the root."""
    return all(root.count(line) == 1 and len(re.findall(rf"^\s*{line.split()[0]}\s*=", root, re.MULTILINE)) == 1
               for line in ONE_WORD)


# The maps that a node's metadata takes after its own entries, in the order that it takes them: an
# entry of a later one takes the place of an earlier entry of its name.
LATER = ("fastpath_edge_snapshot", "fastpath_starved_leases_metadata", "fastpath_edge_decide_cache_wait_metadata",
         "fastpath_settle_hedge_metadata")
# The two attributes whose values the startup script gives the unit's command as they are.
UNCHECKED = ("fastpath-edge-upstream", "fastpath-edge-token-secret")


def _later(tf: str) -> str:
    """What gives each of those maps its entries: from the line that names it to the end of the
    line that closes it, one after another."""
    found = []
    for name in LATER:
        (start,) = [begun.start() for begun in re.finditer(rf"^  {name} = ", tf, re.MULTILINE)]
        found.append(tf[start : tf.index("\n", tf.index("\n  }", start) + 1) + 1])
    return "".join(found)


def _given_once(root: str) -> bool:
    """Whether each of those two attributes is named once in the root: by the node's own entry for
    it, so that no map which comes later has an entry of that name."""
    return all(root.count(name) == 1 for name in UNCHECKED)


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
    # And the two sections that it sends its reader to, with the commands that a drain waits by.
    for what, (first, after) in SENT_TO.items():
        _held(what, _part(first, after))
    section = _section()
    for sent in ('"For each node replaced"', '"A forced exit"'):
        assert sent in section
    # And the row that 4 sends each kept settle to: what is done with one is said there.
    _held("the alerts' row of settle_quarantined", _row("settle_quarantined"))
    assert "what its `settle_quarantined` would have said (`fastpath-alerts.md`)" in " ".join(section.split())
    # A command of the node's tool is run by its path, where the startup script installs it: a fresh
    # login has not that directory on its PATH.
    hand_over = section[section.index("**The hand-over is forward") :]
    assert not re.search(r"^ *fastpathctl ", hand_over, re.MULTILINE)
    assert len(re.findall(r"^ +/opt/fastpath/fastpathctl -database projects/P/instances/I/databases/D (?:node|leave|closed) ADDRESS$",
                          hand_over, re.MULTILINE)) == 3
    script = _file("infra", "fastpath_node_startup.sh.tftpl")
    assert script.count("for binary in fastpath fastpathctl; do\n") == 1
    assert script.count('  mv "$stage/$file" "/opt/fastpath/$file"\n') == 1
    # What 3.1 asks of a node's disk says what it found, and how many, of the pilot's two programs and
    # of nothing else: not of itself, which a search for a name finds too. And where the listing
    # failed it says nothing, whatever of the listing came before the failure. The line is run as it
    # is written, with a listing of the test's in the place of the machine's.
    (search,) = re.findall(r"^ +(listing=\$\(ps -eo pid,etime,user,args\) && .+)$", hand_over, re.MULTILINE)
    idle = "    PID     ELAPSED USER     COMMAND\n      1  9-02:11:09 root     /sbin/init\n" + (
        f"   4711       00:00 root     bash -c {search}\n    812  9-02:10:55 root     /opt/fastpath/fastpath -roles admission\n")
    watch = "    640  3-00:10:02 root     /opt/fastpath/fastpathwatch -workspace ws-made-up -max-spend 1\n"
    loop = "    655  3-00:10:01 root     bash ./pilot-audit-hourly.sh\n"
    shell = "    639  3-00:10:03 root     bash ./pilot-watch-ws.sh ws-made-up 1 1\n"
    for lines, fails, said in (
        (idle, "0", "0 found\n"), (idle + watch, "0", watch + "1 found\n"), (shell + idle, "0", shell + "1 found\n"),
        (watch + idle + loop, "0", watch + loop + "2 found\n"),
        (idle, "1", ""), (watch + idle, "1", ""), ("", "1", ""),
    ):
        ran = subprocess.run(  # noqa: S603 - the runbook's own line, on a listing of the test's
            ["bash", "-c", 'ps() { printf "%s" "$LISTED"; return "$FAILS"; }; ' + search],  # noqa: S607
            env={**os.environ, "LISTED": lines, "FAILS": fails}, capture_output=True, text=True, check=False,
        )
        assert (ran.stdout, ran.returncode == 0) == (said, fails == "0"), (lines, fails, ran.stdout, ran.returncode)
    for sentence in (
        "It prints `0 found` and nothing before it, and the signal is sent only then.",
        "Where the listing failed it prints nothing, which is no answer, and it is made again.",
    ):
        assert sentence in " ".join(hand_over.split()), sentence


def test_a_router_whose_read_succeeds_chooses_a_member_that_left_for_half_a_minute() -> None:
    """A router keeps the serving members' addresses for thirty seconds and
    reads them again at its first call after that. Where that read succeeds,
    a member whose row says that it left is chosen no longer. Where it
    fails, the router keeps what it had for thirty seconds more, each time
    that it fails, and can choose a member that left for as long: 3.2 of the
    hand-over's text says so. The clock here is one that the test moves, and
    the gateway's doors go by the default, which is held below."""
    assert fastpath_frontdoor.FRONT_DOORS_TTL_SECONDS == 30.0
    # The gateway makes its doors with no clock of its own, and the default is `time.monotonic`.
    assert inspect.signature(fastpath_frontdoor.SpannerFrontDoors).parameters["clock"].default is time.monotonic
    # The class is named on two lines of src/ and no more: where it is declared, and where the gateway
    # makes its one. So nothing makes another under another name, or from a class of its own.
    sources = [path.read_text(encoding="utf-8") for path in sorted((ROOT / "src").rglob("*.py"))]
    only = ["_fastpath.SpannerFrontDoors(database),", "class SpannerFrontDoors:"]
    assert _named(sources) == only, _named(sources)
    for more in ("Doors = _fastpath.SpannerFrontDoors\n", "class Mine(SpannerFrontDoors):\n",
                 "    doors = SpannerFrontDoors(database, clock=time.process_time)\n"):
        assert _named([*sources, more]) == [*only, more.strip()]
    stay = ("new-a.internal:8080", "new-b.internal:8080")
    members = _Members("old-a.internal:8080", "old-b.internal:8080", *stay)
    clock = [1000.0]
    doors = fastpath_frontdoor.SpannerFrontDoors(members, clock=lambda: clock[0])
    assert doors() == ("old-a.internal:8080", "old-b.internal:8080", *stay)
    members.serving = list(stay)
    clock[0] += 29.0
    assert len(doors()) == 4
    clock[0] += 1.0
    assert doors() == stay
    # And what that read found is what the calls after it are given, until the next read.
    clock[0] += 29.0
    assert doors() == stay
    # A read that fails keeps what the router had, and the router does not read again for thirty
    # seconds, though the members can be read again meanwhile: a member that left is still chosen.
    members.serving = ["new-a.internal:8080"]
    members.fails = True
    clock[0] += 1.0
    assert doors() == stay
    members.fails = False
    clock[0] += 29.0
    assert doors() == stay
    clock[0] += 1.0
    assert doors() == ("new-a.internal:8080",)
    # And as often as it fails: two reads that fail are a minute of what the router had.
    members.serving, members.fails = [], True
    for _ in range(2):
        clock[0] += 30.0
        assert doors() == ("new-a.internal:8080",)


def test_the_gateways_own_doors_are_that_reader_and_nothing_before_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the test above shows of the reader is so of the gateway's calls: each client that the
    gateway makes is given the reader itself, with the default clock and nothing kept in front of
    it, and the client asks it at every call. A call of that client's own (`_call_within`), which a
    transport of the test's answers, is sent to a member that left for half a minute of the test's
    clock, and to none of them after it."""
    from trusted_router.routes.internal import gateway

    sources = [path.read_text(encoding="utf-8") for path in sorted((ROOT / "src").rglob("*.py"))]
    # One function makes both of the gateway's clients, and a client is made nowhere else.
    assert _named(sources, "FrontDoorClient(") == ["return _fastpath.FrontDoorClient("]
    assert _named(sources, "_new_front_door(") == [
        "_fastpath_client = _new_front_door(settings)", "_fastpath_check_client = _new_front_door(settings)",
        "def _new_front_door(settings: Settings) -> _fastpath.FrontDoorClient | None:"]
    # And a client asks what it was given, at each call, for the time that the call has.
    assert _named(sources, "self._front_doors") == [
        "self._front_doors = front_doors", "addresses = tuple(self._front_doors(self._budget))"]
    stay = ("new-a.internal:8080", "new-b.internal:8080")
    members = _Members("old-a.internal:8080", "old-b.internal:8080", *stay)
    monkeypatch.setattr(gateway, "STORE", SimpleNamespace(_database=members))
    client = gateway._new_front_door(
        SimpleNamespace(fastpath_front_door_timeout_seconds=0.25, fastpath_marked_settles=False))
    assert client is not None
    clock = [1000.0]
    sent: list[str] = []

    def answers(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.url.host}:{request.url.port}")
        return httpx.Response(200, json={"Status": "made-up"})

    def asked(calls: int) -> list[str]:
        """Where that many of the client's calls were sent, each answered by the first that it tried."""
        del sent[:]
        for _ in range(calls):
            assert client._call_within("/v1/disposition", {"Envelope": "made-up"}, clock[0] + 1.0) == {"Status": "made-up"}
        return sorted(sent)

    try:
        doors = client._front_doors
        assert _is_the_reader(doors) and doors._database is members
        monkeypatch.setattr(doors, "_clock", lambda: clock[0])
        monkeypatch.setattr(client, "_clock", lambda: clock[0])
        client._client.close()
        monkeypatch.setattr(client, "_client", httpx.Client(transport=httpx.MockTransport(answers)))
        everyone = sorted(("old-a.internal:8080", "old-b.internal:8080", *stay))
        # A call begins one member on from the call before it, so four calls reach all four.
        assert asked(4) == everyone
        members.serving = list(stay)
        clock[0] += 29.0
        assert asked(4) == everyone
        clock[0] += 1.0
        assert asked(4) == sorted(stay * 2)
    finally:
        client.close()
    # One that keeps the first answer in front of the reader is not the reader, nor is one with a
    # clock of its own, nor one of a class made from the reader's.
    made = fastpath_frontdoor.SpannerFrontDoors

    class Other(fastpath_frontdoor.SpannerFrontDoors):
        pass

    for other in (cache(made(members)), made(members, clock=time.process_time), Other(members)):
        assert not _is_the_reader(other)


def test_no_router_is_given_a_setting_that_an_older_node_refuses(tmp_path: Path) -> None:
    """While a node of the release that 17 and 18 run serves, no router names
    a call's row or sends a heartbeat what the rules' setting adds: that
    release refuses both. Both settings are off unless the environment sets
    them, and for as long as the hand-over's text is here no file of the
    repository that could set one names either: only the Terraform's
    comments do, outside the documents and the tests."""
    for name in ("fastpath_marked_settles", "fastpath_heartbeat_rules"):
        assert Settings.model_fields[name].default is False, name
    found = _names_a_refused_setting(ROOT)
    assert sorted(found) == ["infra/fastpath.tf"], sorted(found)
    assert _are_comments(found["infra/fastpath.tf"]), found["infra/fastpath.tf"]
    assert _are_comments(["  # until TR_FASTPATH_HEARTBEAT_RULES is true", "#TR_FASTPATH_MARKED_SETTLES"])
    assert not _are_comments(["  # a comment", '  planted = "TR_FASTPATH_MARKED_SETTLES=true"'])
    assert not _are_comments(['  a = 1 # TR_FASTPATH_MARKED_SETTLES'])
    section = _section()
    for name in ("`TR_FASTPATH_MARKED_SETTLES`", "`TR_FASTPATH_HEARTBEAT_RULES`", "`--set-env-vars`"):
        assert name in section, name
    # What the reader finds, and what it leaves: a tree of its own, with every form of a setting.
    tree = {
        "scripts/deploy/rollout.sh": 'ENV_VARS=(\n  "TR_FASTPATH_FULL_RECORD=true"\n  "TR_FASTPATH_MARKED_SETTLES=true"\n)\n',
        "Dockerfile": "FROM x\nENV tr_fastpath_heartbeat_rules=1\n",
        ".github/workflows/deploy.yml": "env:\n  - name: TR_FASTPATH_HEARTBEAT_RULES\n    value: 'true'\n",
        "ops/service.json": '{"TR_FASTPATH_MARKED_SETTLES": "true"}\n',
        ".env": "TR_FASTPATH_MARKED_SETTLES=${MARKED}\n",
        "infra/fastpath.tf": "locals {\n  # until TR_FASTPATH_HEARTBEAT_RULES is true\n  a = 1\n}\n",
        "src/docs/notes.py": "# TR_FASTPATH_MARKED_SETTLES\n",
        "scripts/other.sh": '"TR_FASTPATH_HEARTBEAT_FIELDS=true"\n"TR_FASTPATH_SETTLE_MARK_PERCENT=10"\n',
        "docs/runbooks/x.md": "`TR_FASTPATH_MARKED_SETTLES`\n",
        "tests/test_x.py": '"TR_FASTPATH_HEARTBEAT_RULES"\n',
        "tests-e2e/x.js": "TR_FASTPATH_MARKED_SETTLES\n",
        "node_modules/x/index.js": "TR_FASTPATH_MARKED_SETTLES=true\n",
        ".claude/worktrees/other/scripts/deploy/rollout.sh": '"TR_FASTPATH_MARKED_SETTLES=true"\n',
        "frontend/node_modules/y/z.js": "TR_FASTPATH_HEARTBEAT_RULES\n",
    }
    for name, text in tree.items():
        tmp_path.joinpath(name).parent.mkdir(parents=True, exist_ok=True)
        tmp_path.joinpath(name).write_text(text, encoding="utf-8")
    assert _names_a_refused_setting(tmp_path) == {
        ".env": ["TR_FASTPATH_MARKED_SETTLES=${MARKED}"],
        ".github/workflows/deploy.yml": ["  - name: TR_FASTPATH_HEARTBEAT_RULES"],
        "Dockerfile": ["ENV tr_fastpath_heartbeat_rules=1"],
        "infra/fastpath.tf": ["  # until TR_FASTPATH_HEARTBEAT_RULES is true"],
        "ops/service.json": ['{"TR_FASTPATH_MARKED_SETTLES": "true"}'],
        "scripts/deploy/rollout.sh": ['  "TR_FASTPATH_MARKED_SETTLES=true"'],
        "src/docs/notes.py": ["# TR_FASTPATH_MARKED_SETTLES"],
    }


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
    change, and whose startup script it leaves), on the script that a new
    node starts by, which writes the unit with its flag, on the backend having
    each node's group but those of the machines named as retiring, and on the
    one state that the workflow and a hand apply both lock. A node may join the
    map or leave it, and a machine of the pair that goes may be named as
    retiring: those are the hand-over's own changes. Nothing else of these
    changes unread."""
    names, after_the_map = _nodes(_file("infra", "fastpath.tf"))
    _held("the nodes' resource, after its map", after_the_map)
    assert after_the_map.count('templatefile("${path.module}/fastpath_node_startup.sh.tftpl", {') == 1
    _held("infra/fastpath_node_startup.sh.tftpl", _file("infra", "fastpath_node_startup.sh.tftpl"))
    retiring, with_none = _backend(_file("infra", "fastpath_edge_backend.tf"))
    _held("the edge's backend, with nothing retiring", with_none)
    _held("infra/backend.tf", _file("infra", "backend.tf"))
    # No machine retires but one of the pair that goes, and the two that stay are there when one does.
    assert _in_order(names, retiring), (names, retiring)
    # Three of Terraform's values reach the unit's command after the writer's flag with no check of the
    # script's: the edge's port, its upstream and the secret of its token. Each is one word, as it was
    # read. A value with a space in it would be more arguments, and the process takes a flag that is
    # given twice as it was given last.
    assert _one_word(_root())
    for other in (
        _root().replace('/versions/1"\n', '/versions/1 -write-settles=false"\n'),
        _root().replace('.a.run.app"\n', '.a.run.app -write-settles=false"\n'),
        _root().replace("fastpath_edge_port         = 8081\n", 'fastpath_edge_port         = "8081 -write-settles=false"\n'),
        _root().replace('gcp_project_id     = "quill-cloud-proxy"\n', 'gcp_project_id     = "quill -write-settles=false"\n'),
        _root() + 'locals {\n  fastpath_edge_upstream = "https://other.example -write-settles=false"\n}\n',
    ):
        assert other != _root() and not _one_word(other)
    # The node's metadata is its own entries and then four maps, in that order, and an entry of a
    # later one takes the place of an earlier entry of its name. So what gives those maps their
    # entries is held too, and neither of the two attributes that the script does not check is named
    # anywhere but in the node's own entry.
    tf = _file("infra", "fastpath.tf")
    (merged,) = [line for line in after_the_map.splitlines() if line.startswith("  }, local.")]
    assert re.findall(r"\blocal\.(\w+)", merged) == [*LATER], merged
    _held("the maps that a node's metadata takes after its own", _later(tf))
    assert _given_once(_root())
    hedge = "fastpath-settle-hedge = local.fastpath_settle_hedge }"
    planted = hedge[:-2] + ', fastpath-edge-token-secret = "${local.fastpath_edge_token_secret} -write-settles=false" }'
    assert tf.count(hedge) == 1 and _root().count(hedge) == 1
    assert not _given_once(_root().replace(hedge, planted)) and _later(tf.replace(hedge, planted)) != _later(tf)
    # Nor does a file that Terraform reads over the others, or one of another form, give one of them.
    assert sorted(path.suffix for path in (ROOT / "infra").iterdir() if path.is_file() and ".tf" in path.name) == [
        *[".tf"] * len(list((ROOT / "infra").glob("*.tf"))), ".tftpl"]
    assert not [path.name for path in (ROOT / "infra").glob("*.tf") if "override" in path.name]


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
    # And a digest is of one text: none of the twelve takes another text for the one that was read.
    assert len(READ) == 12
    HELD.clear()
    for what in READ:
        with pytest.raises(AssertionError, match=r"^.* is not as it was when the hand-over's text was reviewed"):
            _held(what, "another text")
    assert not HELD
    # Each of the twelve is asked for by the three tests that hold them: a digest that none asks for holds nothing.
    test_the_apply_workflow_and_its_checks_are_as_they_were_read()
    assert {".github/workflows/infra-apply.yml", "scripts/deploy/check_apply_is_of_main.py",
            "scripts/deploy/check_terraform_plan.py"} == HELD
    test_the_text_is_the_one_that_was_reviewed()
    test_what_terraform_makes_of_a_node_and_of_the_backend_is_as_it_was_read()
    assert set(READ) == HELD
