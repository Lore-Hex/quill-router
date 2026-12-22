"""The hand-over from nodes 17 and 18 to 19 and 20: `docs/runbooks/fastpath-deploy.md`,
"A flag the unit passes".

A person makes it once, from a text that was reviewed as it stands. The text is of two
releases, which do not change, and it relies on what Terraform makes of a node and of
the edge's backend, on the script that a new node starts by, on where Terraform keeps
its state, on the apply workflow with its two checks, and on the row of the alerts'
runbook that it sends a kept settle to. Each of those is held here as it was read, by
its digest: a change to one of them fails here until the text has been read again
against the change, and the new digest is written down with it. Nothing here says
what a release's binary does, or how a router reads the members: those are for the
release's own tests, at its commit, and for the router's.

When the hand-over has been made, its section goes, and this file with it.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest

from trusted_router.config import Settings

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
    "the hand-over's text": "777e62193d0a9db36aaf00d4b7983cc8329cbee21ee0f24882214e7cb3fc5a9d",
    "the nodes' resource, after its map": "6d9c5b6e7a2abb212f988cc97b6f50d9d4c12a62b2aaca8ccbf2036d48c930db",
    "the edge's backend, with nothing retiring": "22da99625bce0a57dfde8fa3b37e53c9218606789cf55b704aa95bd3126d0e98",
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


def _joined(texts: list[str]) -> str:
    """Files of Terraform one after another, as Terraform reads them: each on
    its own, so that nothing left open at one file's end (a comment, a string,
    an expression or a heredoc) runs into the next, and each starts on a line of
    its own."""
    for text in texts:
        _code(text)
    return "".join(text if text.endswith("\n") else text + "\n" for text in texts)


def _root() -> str:
    """Every `.tf` file of the root, one after another."""
    return _joined([path.read_text(encoding="utf-8") for path in sorted((ROOT / "infra").glob("*.tf"))])


# What Terraform gives the unit's command after the writer's flag with no check of the startup script's.
ONE_WORD = (
    "  fastpath_edge_port         = 8081\n",
    '  fastpath_edge_upstream     = "https://trusted-router-vsjf6qu4la-uc.a.run.app"\n',
    '  fastpath_edge_token_secret = "projects/${local.gcp_project_id}/secrets/trustedrouter-internal-gateway-token/versions/1"\n',
    '  gcp_project_id     = "quill-cloud-proxy"\n',
)


def _read(text: str) -> tuple[str, str]:
    """Terraform's text without its comments (`#`, `//` and `/* */`), each comment
    replaced by the line ends that it had, so that every line keeps its place;
    and beside it the same text with what is inside its strings and heredocs
    (and the expressions inside those, and the strings and heredocs inside
    them) made spaces, line ends kept, so that each character has the same
    place in both. The text of a string or a heredoc is kept as it is in the
    first: what looks like a comment there is not one; in an expression there,
    a comment is one. In the second, what looks like code inside a string or a
    heredoc is not code. A heredoc ends at the first line that is its name
    alone, with a line end after it, and that is not inside one of its expressions; a backslash is an
    escape in a string and not in a heredoc."""
    out: list[str] = []
    bare: list[str] = []
    # One for each string, heredoc or expression that is open: -1 a string, a heredoc's name, else open braces.
    opened: list[int | str] = []

    def blank(part: str) -> str:
        return re.sub(r"[^\n]", " ", part)

    def put(part: str, kept: bool) -> None:
        out.append(part)
        bare.append(part if kept else blank(part))

    i = 0
    while i < len(text):
        top = opened[-1] if opened else None
        if top == -1 or isinstance(top, str):
            if isinstance(top, str) and (i == 0 or text[i - 1] == "\n"):
                closing = re.compile(rf"[ \t]*{re.escape(top)}[ \t]*(?=\n)").match(text, i)
                if closing:
                    opened.pop()
                    put(closing.group(), False)
                    i = closing.end()
                    continue
            step = 1
            if text.startswith(("$${", "%%{"), i):
                step = 3
            elif top == -1 and text[i] == "\\":
                step = 2
            elif text.startswith(("${", "%{"), i):
                opened.append(0)
                step = 2
            elif top == -1 and text[i] == '"':
                opened.pop()
            put(text[i : i + step], not opened)
            i += step
            continue
        if text.startswith("<<", i):
            # In code, `<<` is only ever a heredoc's opening: one that is not a valid opening is refused.
            heredoc = HEREDOC.match(text, i)
            assert heredoc and _identifier(heredoc.group(1)), "a heredoc's opening that is not one"
            put(heredoc.group(), not opened)
            opened.append(heredoc.group(1))
            i = heredoc.end()
        elif text.startswith("/*", i):
            end = text.index("*/", i + 2) + 2
            gone = "\n" * text.count("\n", i, end) or " "
            out.append(gone)
            bare.append(gone)
            i = end
        elif text[i] == "#" or text.startswith("//", i):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        else:
            kept = not opened
            if text[i] == '"':
                opened.append(-1)
            elif isinstance(top, int) and text[i] == "{":
                opened[-1] = top + 1
            elif isinstance(top, int) and text[i] == "}":
                if top == 0:
                    opened.pop()
                else:
                    opened[-1] = top - 1
            put(text[i], kept)
            i += 1
    assert not opened, "a string, a heredoc or an expression that does not end"
    code, plain = "".join(out), "".join(bare)
    assert len(code) == len(plain)
    return code, plain


def _code(text: str) -> str:
    """Terraform's text without its comments, as `_read` gives it."""
    return _read(text)[0]


# A heredoc's opening: `<<` or `<<-`, its name, and the line's end.
HEREDOC = re.compile(r"<<-?(\S+)\n")


def _identifier(name: str) -> bool:
    """Whether `name` is an identifier as Terraform reads one: a letter or an underscore first, then
    letters, digits, marks, underscores and dashes, as Unicode has them for identifiers."""
    return (name[:1] == "_" or name[:1].isidentifier()) and all(
        part == "-" or ("_" + part).isidentifier() for part in name[1:])


def _defines(root: str, line: str) -> bool:
    """Whether `line`, the first line of a local's assignment as it was read, is what gives that
    local its value: it is in the root once; its name is given a value nowhere else in the root,
    on a line of its own or within one, however it is spaced; and it stands directly in a block of
    locals: the last line before it that begins in the first column is that block's opening, and
    every brace, bracket and parenthesis between the opening and the line is closed again. All of
    it is read in the root's code, without its comments: an assignment that a comment holds
    defines nothing, and a comment between a name and its sign does not hide the name. What is
    inside a string or a heredoc is text: it gives nothing a value and opens or closes nothing."""
    name = line.split()[0]
    code, plain = _read(root)
    head = line.split("=")[0]
    at = [found.start() for found in re.finditer(rf"^{re.escape(line)}", code, re.MULTILINE)
          if plain.startswith(head, found.start())]
    if len(at) != 1 or len(re.findall(rf"(?<![\w.-]){re.escape(name)}\s*=(?!=)", plain)) != 1:
        return False
    before = plain[: at[0]]
    opened = list(re.finditer(r"^\S.*$", before, re.MULTILINE))
    if not opened or opened[-1].group().rstrip() != "locals {":
        return False
    between = before[opened[-1].end() :]
    return all(between.count(a) == between.count(b) for a, b in ("{}", "[]", "()"))


# The pin and the map of the releases' digests, as their assignments begin.
PIN = f'  fastpath_release        = "{PINNED}"\n'
PINS_DIGESTS = "  fastpath_release_digests = {\n"


def _one_word(root: str) -> bool:
    """Whether each of those values is given as it was read, by the root's only assignment of its name."""
    return all(_defines(root, line) for line in ONE_WORD)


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


def test_the_code_of_terraform_is_read_without_its_comments() -> None:
    """`_code` takes out what Terraform takes as a comment and nothing else,
    and keeps each line in its place; the root reads the same to it."""
    root = _root()
    code = _code(root)
    assert code.count("\n") == root.count("\n") and _code(code) == code
    for line in (PIN, PINS_DIGESTS, *ONE_WORD):
        assert code.count(line) == root.count(line) == 1, line
    for text, read in (
        ('a = 1 # b = 2\nc = 3 // d = 4\n', "a = 1 \nc = 3 \n"),
        ('a = 1 /* b = 2\n c = 3 */ d = 4\n', "a = 1 \n d = 4\n"),
        ('a = 1 /* b */ = 2\n', "a = 1   = 2\n"),
        ('a = "https://x/*y*/#z"\n', 'a = "https://x/*y*/#z"\n'),
        ('a = "q\\" # r"\n', 'a = "q\\" # r"\n'),
        ('a = "${b ? "#" : "//"}" # c\n', 'a = "${b ? "#" : "//"}" \n'),
        ('a = "$${b} # c" # d\n', 'a = "$${b} # c" \n'),
        ('a = "${{x = 1}.x}" # e\n', 'a = "${{x = 1}.x}" \n'),
        ('a = <<-EOT\n  # kept /* kept */\n  EOT\n# gone\n', 'a = <<-EOT\n  # kept /* kept */\n  EOT\n\n'),
        ('a = <<EX-1\n# kept /* kept\nEX-1\n# gone\n', 'a = <<EX-1\n# kept /* kept\nEX-1\n\n'),
        # In an expression in a heredoc, a comment is one, and the heredoc's name in it ends nothing.
        ('a = <<EOT\n${b /*\nEOT\n*/}\nEOT\n# gone\n', 'a = <<EOT\n${b \n\n}\nEOT\n\n'),
        ('a = <<EOT\n${"\nEOT\n"}\nEOT\n', 'a = <<EOT\n${"\nEOT\n"}\nEOT\n'),
        # Only a line that is the name alone ends it, and a backslash in it escapes nothing.
        ('a = <<EOT\nx EOT\n# kept\nEOT\n', 'a = <<EOT\nx EOT\n# kept\nEOT\n'),
        ('a = <<EOT\n\\${b # c\n}\nEOT\n', 'a = <<EOT\n\\${b \n}\nEOT\n'),
        # A name may have letters and marks of any script, and dashes after its first character.
        ('a = <<OUT\n${chomp(<<\u0928\u093e\u092e\n"\n\u0928\u093e\u092e\n) /* x */} # y\nOUT\n# gone\n',
         'a = <<OUT\n${chomp(<<\u0928\u093e\u092e\n"\n\u0928\u093e\u092e\n)  } # y\nOUT\n\n'),
        ('a = <<_x-1\nb\n_x-1\n', 'a = <<_x-1\nb\n_x-1\n'),
    ):
        assert _code(text) == read, (text, _code(text))
    # Beside the code, what is inside strings and heredocs is made spaces, each in its place.
    code, plain = _read('a = "b = (" # c\nd = <<EX-1\ne = [\nEX-1\nf = "${g("h")}"\n')
    assert code == 'a = "b = (" \nd = <<EX-1\ne = [\nEX-1\nf = "${g("h")}"\n', code
    assert plain.split("\n") == ['a = "' + ' ' * 5 + '" ', 'd = <<EX-1', ' ' * 5, ' ' * 4, 'f = "' + ' ' * 9 + '"', ''], plain
    for unended in ('a = "b\n', "a = /* b\n", 'a = "${b"\n', "a = <<EOT\nb\n", "a = <<EOT\nb\nEOT",
                    "a = <<9EOT\nb\n9EOT\n", "a = <<-EOT b\nc\nEOT\n", "a = << EOT\nb\nEOT\n"):
        with pytest.raises((AssertionError, ValueError)):
            _code(unended)
        with pytest.raises((AssertionError, ValueError)):
            _joined([unended, PIN + "\n"])
    # A comment on a file's last line, with no line end after it, ends with the
    # file: what the next file starts with is code.
    for last in ("# note", "// note", "a = 1 # note", "a = 1"):
        joined = _joined(["locals {\n  b = 2\n}\n" + last, "locals {\n" + PIN + "\n}\n"])
        assert _defines(joined, PIN) and _code(joined).count(PIN) == 1, last
        # An assignment that the next file starts with is seen, so it is the second of its name.
        hidden = _joined(["locals {\n" + PIN + "}\n" + last, 'locals { fastpath_release = "0000" }\n'])
        assert not _defines(hidden, PIN), last
    # What a string or a heredoc holds gives nothing a value and opens nothing, and an opening
    # may have a comment after it.
    for stands in (
        'locals { # the pin\n' + PIN + '}\n',
        'locals {\n  example = "fastpath_release = (["\n' + PIN + '}\n',
        'locals { example = "fastpath_release=demo" }\nlocals {\n' + PIN + '}\n',
        'locals {\n  doc = <<EXAMPLE-TEXT\n' + PIN + 'EXAMPLE-TEXT\n' + PIN + '}\n',
        'locals {\n  doc = <<-EX\n  {\n  EX\n' + PIN + '}\n',
        'locals {\n  doc = <<DOC\n${1 /*\nDOC\n*/}\nDOC\n' + PIN + '}\n',
    ):
        assert _defines(stands, PIN), stands
    # A heredoc whose name has a dash holds the reviewed line and a comment's opening; the local's
    # assignment after it, with the comment's close in its own comment, gives it another value.
    hides = ('locals {\n  doc = <<EXAMPLE-TEXT\n' + PIN + '  /*\nEXAMPLE-TEXT\n'
             '  fastpath_release = "0000" # */\n}\n')
    assert not _defines(hides, PIN)
    # The heredoc's name in a comment in one of its expressions does not end it: the reviewed line
    # after that is the heredoc's text, and the assignment after its end gives the local its value.
    hides = ('locals {\n  doc = <<DOC\n${1 /*\nDOC\n# */}\n' + PIN + '  /*\nDOC\n'
             '  fastpath_release = "0000" # */\n}\n')
    assert not _defines(hides, PIN)


# The flags that the unit passes before the writer's, each with one value, in the unit's order.
VALUE_FLAGS = ("roles", "address", "region", "database", "project", "key-secret", "topics")
LIVE_CMDLINE = "sudo cat /proc/$(systemctl show fastpath -p MainPID --value)/cmdline"


def _one_line(block: str) -> str:
    """A fenced block of one command line, as the shell reads it: the spaces
    before it are the document's, and nothing else is taken off it."""
    lines = block.split("\n")
    assert len(lines) == 2 and lines[1] == "", lines
    command = lines[0].lstrip(" ")
    assert command and command == command.strip(), "a command line with more about it than plain spaces before it"
    return command


def test_the_gates_flag_check_reads_the_flag_in_its_place(tmp_path: Path) -> None:
    """What the gate of 2 asks of a process that stays prints every argument
    of /proc/PID/cmdline that has write-settles in it, and exits nonzero unless
    there is one, the bare -write-settles, after the seven flags that the unit
    passes before it and their values. The line is run as it is written, on
    arguments of the test's in the place of the process's."""
    section = _section()
    blocks = [block for block in re.findall(r"^ *```bash\n(.*?)^ *```$", section, re.MULTILINE | re.DOTALL)
              if LIVE_CMDLINE in block]
    assert len(blocks) == 1, blocks
    command = _one_line(blocks[0])
    for other_space in ("\u00a0", "\t", "\u2003"):
        for changed in (blocks[0].replace("(set -o", other_space + "(set -o", 1), blocks[0][:-1] + other_space + "\n"):
            with pytest.raises(AssertionError, match="plain spaces"):
                _one_line(changed)
    # Arguments end at their NULs, and a line's end within one is made a carriage return
    # before the NULs are made lines' ends, so it ends no line of awk's.
    # It runs in a shell of its own with pipefail, so that a read which failed ends it nonzero.
    assert command.startswith(f"(set -o pipefail; {LIVE_CMDLINE} | tr '\\n\\0' '\\r\\n' | awk '"), command
    assert command.endswith("')") and command.count(" | ") == 2 and command.count("(set ") == 1
    # The check's flags and place are the unit's: the script that a node starts by writes them so.
    unit = _file("infra", "fastpath_node_startup.sh.tftpl")
    written = unit[unit.index("ExecStart=/opt/fastpath/fastpath \\\n") :].splitlines()[1 : len(VALUE_FLAGS) + 2]
    assert [line.split()[0] for line in written[:-1]] == [f"-{name}" for name in VALUE_FLAGS], written
    assert all(len(line.split()) == 3 and line.endswith(" \\") for line in written[:-1]), written
    assert written[0] == "  -roles admission,auditor \\" and written[-1] == "  -write-settles \\", written
    assert f'split("{" ".join("-" + name for name in VALUE_FLAGS)}", want, " ")' in command
    assert f"NR <= {2 * len(VALUE_FLAGS)} " in command and f"at == {2 * len(VALUE_FLAGS) + 2} " in command
    check_command = command.replace(LIVE_CMDLINE, 'cat "$CMDLINE"', 1)

    values = ["admission,auditor", "old-a.internal:8080", "us-central1", "projects/p/instances/i/databases/d", "p", "k",
              "settle-log,records"]
    head = ["/opt/fastpath/fastpath"]
    for name, value in zip(VALUE_FLAGS, values, strict=True):
        head += [f"-{name}", value]
    tail = ["-subscriptions", "auditor,stager", "-edge-address", "old-a.internal:8081"]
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
        ("a value of -subscriptions, which is then given again",
         [*head, "-subscriptions", flag, "-subscriptions", "auditor,stager"], False, [flag]),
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
        ("in a value that Terraform gave after it", [*head, flag, *tail, "-edge-token-secret", "s -write-settles=false"],
         False, [flag, "s -write-settles=false"]),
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
    # A read that gives all of the arguments as the unit has them, and then fails.
    failing_command = command.replace(LIVE_CMDLINE, '{ cat "$CMDLINE"; exit 7; }', 1)
    cases += [("as the unit has it, from a read that then failed", [*head, flag, *tail], False, [flag])]
    for label, argv, passes, expected_lines in cases:
        cmdline = tmp_path / f"{len(list(tmp_path.iterdir()))}.cmdline"
        cmdline.write_bytes(b"".join(arg.encode("utf-8") + b"\0" for arg in argv))
        # Its output is read as the bytes that it wrote: read as text, a carriage return is a line's end.
        ran = subprocess.run(  # noqa: S603 - the runbook's own line, on arguments of the test's
            ["bash", "-c", failing_command if "then failed" in label else check_command],  # noqa: S607
            capture_output=True, check=False, env={"PATH": os.environ["PATH"], "CMDLINE": str(cmdline)},
        )
        printed = ran.stdout.decode("utf-8")
        assert (ran.returncode == 0) is passes, (label, ran.returncode, printed, ran.stderr)
        assert printed == "".join(line + "\n" for line in expected_lines), (label, printed)
    # A process whose arguments cannot be read prints nothing and does not exit 0.
    ran = subprocess.run(  # noqa: S603 - the runbook's own line, where the arguments cannot be read
        ["bash", "-c", check_command], capture_output=True, check=False,  # noqa: S607
        env={"PATH": os.environ["PATH"], "CMDLINE": str(tmp_path / "missing.cmdline")},
    )
    assert ran.returncode != 0 and ran.stdout == b"", (ran.returncode, ran.stdout, ran.stderr)
    # What the gate says of the check, beside the command.
    flat = " ".join(section.split())
    for sentence in (
        "prints `-write-settles` once and exits 0 (it prints every argument of the running command that has "
        "`write-settles` in it, and exits nonzero unless there is one, the bare `-write-settles`, in the place "
        "that the unit gives it: after the seven flags that the unit passes before it, each with its value).",
        "A flag that takes a value takes the next argument whatever that is, so a `-write-settles` in another "
        "place can be a value that some flag took, and writes nothing.",
        "An argument ends at its NUL, so a line's end within one is made a carriage return before the NULs are "
        "made lines' ends: it begins no argument of its own.",
        "The line runs in a shell of its own with `pipefail`, so a read of the arguments that failed, also after "
        "it gave some of them, makes it exit nonzero.",
        "Where it prints anything else, or nothing, or does not exit 0, the gate does not hold.",
    ):
        assert sentence in flat, sentence


FAILS_UNREAD = "CLOUDSDK_COMPUTE_ALLOW_PARTIAL_ERROR=false "


def _lists(text: str) -> list[str]:
    """Each command of a fenced block that asks `gcloud` for a list, as one line."""
    blocks = re.findall(r"^ *```bash\n(.*?)^ *```$", text, re.MULTILINE | re.DOTALL)
    commands = [" ".join(command.split()) for block in blocks for command in block.replace("\\\n", " ").splitlines()]
    return [command for command in commands if "gcloud" in command.split() and "list" in command.split()]


def _lists_that_only_warn(text: str) -> list[str]:
    """Those of them that a zone or a scope which could not be read does not end with an error: by
    itself such a list exits 0 and warns, and prints nothing where warnings are not shown."""
    return [command for command in _lists(text) if not command.startswith(FAILS_UNREAD + "gcloud compute ")]


def test_a_list_that_could_not_read_a_zone_does_not_exit_0() -> None:
    """The hand-over takes a list that exits 0 and prints nothing as saying
    that nothing is there. So each list of the text is made so that a zone or a
    scope which it could not read ends it with an error."""
    section = _section()
    lists = _lists(section)
    assert [command.split()[1:5] for command in lists] == [
        ["gcloud", "compute", "instances", "list"],
        ["gcloud", "compute", "instance-groups", "unmanaged"],
        ["gcloud", "compute", "instances", "list"],
    ], lists
    assert _lists_that_only_warn(section) == []
    for other, found in (
        (section.replace(FAILS_UNREAD + "gcloud compute instance-groups", "gcloud compute instance-groups"), 1),
        (section.replace(FAILS_UNREAD, ""), 3),
        (section.replace(FAILS_UNREAD, "CLOUDSDK_COMPUTE_ALLOW_PARTIAL_ERROR=true "), 3),
        (section.replace(FAILS_UNREAD + "gcloud compute instances list", "gcloud compute instances list --verbosity=error"), 2),
    ):
        assert other != section and len(_lists_that_only_warn(other)) == found, found
    # A command that is no list is not one of them, with the setting or without.
    assert _lists("```bash\ngcloud compute instances describe NODE --zone=ZONE\n```\n") == []
    flat = " ".join(section.split())
    for sentence in (
        "Each list here is made with `CLOUDSDK_COMPUTE_ALLOW_PARTIAL_ERROR=false` before it, as it is written.",
        "With it such a list does not exit 0.",
    ):
        assert sentence in flat, sentence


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
    # That assignment is the root's only one of the pin, directly in a block of locals, and so is the
    # digests' map's: an assignment of the same text inside another value is no local's, and another
    # file, or a block of locals on one line, can give the local that Terraform reads.
    root = _root()
    assert tf.count(PIN) == 1 and _defines(root, PIN) and _defines(root, PINS_DIGESTS)
    nested = PIN.replace("  fastpath_release ", "    fastpath_release ")
    for other in (
        root.replace(PIN, "  next_release = {\n" + PIN + "  }\n") + f'locals {{\n  fastpath_release = "{RUNS}"\n}}\n',
        root.replace(PIN, "  next_release = {\n" + nested + "  }\n") + f'locals {{\n  fastpath_release = "{RUNS}"\n}}\n',
        root.replace(PIN, "  next_release = {\n" + PIN + "  }\n"),
        root + f'locals {{ fastpath_release = "{RUNS}" }}\n',
        root + f'locals {{\n  fastpath_release="{RUNS}"\n}}\n',
        root.replace(PIN, PIN + PIN),
        root.replace(PIN, ""),
        root.replace(PIN, "  next = [{\n" + PIN + "  }]\n"),
        root.replace(PIN, "") + "terraform {\n" + PIN + "}\n",
        root.replace(PIN, "}\nmodule \"other\" {\n" + PIN),
        root + 'locals {\n  fastpath_release_digests = {}\n}\n',
        root.replace(PINS_DIGESTS, "  other = {\n" + PINS_DIGESTS + "  }\n"),
        # The reviewed line inside a block comment, while another gives the local: with a comment between
        # its name and its sign, or in another file.
        root.replace(PIN, "  /*\n" + PIN + "  */\n" + f'  fastpath_release /* kept */ = "{RUNS}"\n'),
        root.replace(PIN, "  /*\n" + PIN + "  */\n") + f'locals {{\n  fastpath_release = "{RUNS}"\n}}\n',
        root.replace(PIN, PIN.replace(" = ", " /**/ = ") + PIN),
    ):
        assert other != root and not (_defines(other, PIN) and _defines(other, PINS_DIGESTS))
    # A comment that names the pin defines nothing, so the reviewed line is still the only definition.
    for named in (root.replace(PIN, f'  # fastpath_release = "{RUNS}"\n' + PIN),
                  root.replace(PIN, f'  /* fastpath_release = "{RUNS}" */\n' + PIN)):
        assert named != root and _defines(named, PIN)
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
        # The value that was read is kept inside another value, and a block of locals on one line gives the
        # local that Terraform reads.
        _root().replace(ONE_WORD[2], "  kept = {\n" + ONE_WORD[2] + "  }\n")
        + 'locals { fastpath_edge_token_secret = "projects/p/secrets/s/versions/1 -write-settles=false" }\n',
        _root() + 'locals { fastpath_edge_port = "8081 -write-settles=false" }\n',
        _root() + 'locals { gcp_project_id="quill -write-settles=false" }\n',
        _root().replace(ONE_WORD[0], "") + "terraform {\n" + ONE_WORD[0] + "}\n",
        _root().replace(ONE_WORD[1], "  kept = [\n" + ONE_WORD[1] + "  ]\n"),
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
