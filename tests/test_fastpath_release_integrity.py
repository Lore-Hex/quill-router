"""The fast path's release integrity: what a node and the load generator
install is checked against the release's SHA256SUMS and against the digests
infra/fastpath.tf pins beside the release, before anything is installed;
the release workflow never overwrites a published object and builds every
binary from an unmodified tree; the bucket keeps earlier generations.

Each check runs the real script (the startup template's install block, the
load generator's script, the workflow's steps) under bash with stubs for
gcloud, the metadata server and systemd-cat, against a directory standing
in for the bucket, and each refusal is paired with the case that passes."""

from __future__ import annotations

import hashlib
import itertools
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TF = ROOT / "infra" / "fastpath.tf"
SCRIPT = ROOT / "infra" / "fastpath_node_startup.sh.tftpl"
WORKFLOW = ROOT / ".github" / "workflows" / "fastpath-release.yml"
RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"

RELEASE = "0123456789abcdef0123456789abcdef01234567"
FILES = ("fastpath", "fastpathctl", "loadgen", "fastpathwatch", "load-mix.json")
TOOLS = ("loadgen", "fastpathwatch", "load-mix.json")
SHA256 = re.compile(r"[0-9a-f]{64}")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sums(files: dict[str, bytes]) -> bytes:
    """SHA256SUMS as the workflow writes it: sha256sum's text-mode lines."""
    return "".join(f"{_sha(data)}  {name}\n" for name, data in files.items()).encode()


def _release(**overrides: bytes) -> dict[str, bytes]:
    files = {name: f"{name} of {RELEASE}\n".encode() for name in FILES}
    files.update(overrides)
    return files


def _block(tf: str, kind: str, name: str) -> str:
    start = tf.index(f'resource "{kind}" "{name}" {{')
    end = tf.find("\n}\n", start)
    assert end > start
    return tf[start:end]


def _bash() -> str:
    bash = shutil.which("bash")
    assert bash
    return bash


def _env(tmp: Path, **extra: str) -> dict[str, str]:
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp), "TMPDIR": str(tmp), **extra}


# --- The pinned digests (infra/fastpath.tf) ----------------------------------


def _digest_entries(tf: str) -> list[tuple[str, str]]:
    """local.fastpath_release_digests as it is written: each entry's release
    and its body, in order, an entry that names a release a second time
    too. Terraform takes the last of such entries and says nothing."""
    start = tf.index("  fastpath_release_digests = {\n")
    end = tf.index("\n  }\n", start)
    return re.findall(r'^\s*"([^"]*)"\s*=\s*\{\n(.*?)^\s*\}$', tf[start:end], re.M | re.S)


def _digest_lines(tf: str) -> str:
    """The lines of local.fastpath_release_digests between its braces, without those that are a
    comment: Terraform reads nothing of a comment, an entry that is commented out least of all."""
    start = tf.index("  fastpath_release_digests = {\n") + len("  fastpath_release_digests = {\n")
    end = tf.index("\n  }\n", start) + 1
    return "".join(line for line in tf[start:end].splitlines(keepends=True)
                   if not line.strip().startswith(("#", "//")))


def _digest_keys(tf: str) -> list[str]:
    """Every release that local.fastpath_release_digests names in quotes, in
    order and however its entry is written: with a comment after its brace,
    or on one line, Terraform takes it all the same, and takes the last of
    two."""
    return re.findall(r'"([^"\n]*)"\s*[=:]\s*\{', _digest_lines(tf))


# One entry as every entry is written: its release in quotes, a brace, a value to a line, a brace.
ENTRY = re.compile(r'^    "[^"\n]*" = \{\n      fastpath   = "[^"\n]*"\n      sha256sums = "[^"\n]*"\n    \}\n', re.M)


def _digest_lines_unread(tf: str) -> list[str]:
    """The lines of the map that are no part of an entry written as every
    entry is. Terraform can read an entry in such a line that these readers
    would not: a release without its quotes, a value in brackets, a comment
    of another kind around what follows. So the map has none."""
    return [line.strip() for line in ENTRY.sub("", _digest_lines(tf)).splitlines() if line.strip()]


def _digests(tf: str) -> dict[str, dict[str, str]]:
    """local.fastpath_release_digests: each release's fastpath and
    sha256sums values, as written."""
    return {release: dict(re.findall(r'^\s*(\w+)\s*=\s*"([^"]*)"$', body, re.M))
            for release, body in _digest_entries(tf)}


def _digest_problems(tf: str) -> list[str]:
    """What is wrong with the pin's digests: none when the pinned release has
    an entry and every entry carries a well-formed fastpath and sha256sums."""
    pinned = re.search(r'^\s*fastpath_release\s*=\s*"([^"]*)"$', tf, re.M)
    if not pinned:
        return ["no fastpath_release pin"]
    digests = _digests(tf)
    problems = []
    listed = _digest_keys(tf)
    if listed != [release for release, _ in _digest_entries(tf)]:
        problems.append("an entry of digests is not written as the others are, a brace and then a value to a line")
    problems.extend(f"the map of digests has a line that is no entry's as every entry is written: {line}"
                    for line in _digest_lines_unread(tf))
    for release in sorted(set(listed)):
        if listed.count(release) != 1:
            problems.append(f"{release} has {listed.count(release)} entries of digests")
    if pinned.group(1) not in digests:
        problems.append(f"the pinned release {pinned.group(1)} has no digests")
    for release, entry in digests.items():
        if not re.fullmatch(r"[0-9a-f]{40}", release):
            problems.append(f"{release!r} is not a 40-character commit")
        if set(entry) != {"fastpath", "sha256sums"}:
            problems.append(f"{release} carries {sorted(entry)}, not fastpath and sha256sums")
        for name, digest in entry.items():
            if not SHA256.fullmatch(digest):
                problems.append(f"{release} {name} {digest!r} is not a sha256 digest")
    return problems


def test_the_pin_carries_well_formed_digests_for_the_pinned_release() -> None:
    tf = _read(TF)
    assert _digest_problems(tf) == []
    pinned = re.search(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"$', tf, re.M)
    assert pinned and pinned.group(1) in _digests(tf)


PIN = re.compile(r'^(\s*fastpath_release\s*=\s*")([0-9a-f]{40})("$)', re.M)


def _ways_back(tf: str) -> tuple[str, str]:
    """The two releases that the pin's comment names as a way back, whole:
    the one before this step, and the one that 17 and 18 run. Each has one
    entry of digests, and the pin is not the second, which does not take the
    flag that the unit of 19 and 20 passes."""
    comment = " ".join(line.strip().lstrip("#").strip() for line in tf.splitlines() if line.strip().startswith("#"))
    back = re.findall(r"The way back for this step alone, [^.]*?, is ([0-9a-f]{9}), which takes the flag that the "
                      r"unit of 19 and 20 passes and whose digests stay below\.", comment)
    runs = re.findall(r"is 17 and 18 as they run now, on ([0-9a-f]{9}), and only until one of them is touched", comment)
    assert len(back) == 1 and len(runs) == 1 and back != runs, (back, runs)
    whole = []
    for short in (*back, *runs):
        # Counted as they are written: a release that is listed twice is not one entry.
        entries = [release for release in _digest_keys(tf) if release.startswith(short)]
        assert len(entries) == 1, (short, entries)
        whole.append(entries[0])
    pinned = PIN.findall(tf)
    assert len(pinned) == 1 and pinned[0][1] in _digests(tf) and pinned[0][1] != whole[1], (pinned, whole)
    return whole[0], whole[1]


def _newest_way_back(tf: str) -> str:
    """The release that the newest entry above the pin names as its way
    back, whole, from that entry alone. It has one entry of digests, which
    a node needs to take it."""
    lines = tf.splitlines()
    at = next(i for i, line in enumerate(lines) if PIN.match(line))
    block = []
    for line in reversed(lines[:at]):
        if not line.strip().startswith("#"):
            break
        text = line.strip().lstrip("#").strip()
        block.append(text)
        # An entry begins with its release's short commit and its pull requests.
        if re.match(r"[0-9a-f]{9} \(", text):
            break
    entry = " ".join(reversed(block))
    named = re.findall(r"The way back is ([0-9a-f]{9})\b", entry)
    assert len(named) == 1 and not entry.startswith(named[0]), block
    entries = [release for release in _digest_keys(tf) if release.startswith(named[0])]
    assert len(entries) == 1, (named, entries)
    return entries[0]


def test_the_way_back_of_the_newest_pin_keeps_its_digests() -> None:
    """The newest entry above the pin names its way back, the release before
    it. A node refuses a release that the map has no digests for, so that way
    back holds only while its entry stays beside the pin's. In this file, going
    back is the pin's line changed to it, and nothing else. What has to be so
    before that is in the pin's own entry and in the deploy runbook."""
    tf = _read(TF)
    back = _newest_way_back(tf)
    assert _digest_problems(tf) == []
    gone_back = PIN.sub(lambda found: found.group(1) + back + found.group(3), tf)
    assert [found[1] for found in PIN.findall(gone_back)] == [back]
    assert _newest_way_back(gone_back) == back and _digest_problems(gone_back) == []


def test_a_rolled_node_is_healthy_at_the_balancer_before_the_next() -> None:
    """A node's ring row and owner can answer while its edge serves nothing
    yet, so the roll waits for the balancer to see the node healthy before
    it touches the other one."""
    deploy = _read(ROOT / "docs" / "runbooks" / "fastpath-deploy.md")
    pinned = " ".join(deploy.split("## Taking a pinned release", 1)[1].split("\n## ", 1)[0].split())
    assert (
        "Then wait for the balancer to say `HEALTHY` of it (`gcloud compute backend-services get-health "
        "tr-fastpath-edge-backend --global --project=quill-cloud-proxy`) before touching the next node, going "
        "back as going forward"
    ) in pinned


def test_the_releases_that_the_pin_goes_back_to_keep_their_digests() -> None:
    """A node refuses a release that the map has no digests for, so each of
    the two is a way back only while its entry stays, beside the pin's. And
    going back for this step alone is the pin's line changed to the first of
    them, with nothing else: the file as it is then holds to the same rules,
    so that change is not one that these tests refuse."""
    tf = _read(TF)
    back, runs = _ways_back(tf)
    assert back != runs and _digest_problems(tf) == []
    gone_back = PIN.sub(lambda found: found.group(1) + back + found.group(3), tf)
    assert [found[1] for found in PIN.findall(gone_back)] == [back]
    assert _ways_back(gone_back) == (back, runs) and _digest_problems(gone_back) == []
    # The release that 17 and 18 run is no pin for a unit that passes the flag.
    on_the_old = PIN.sub(lambda found: found.group(1) + runs + found.group(3), tf)
    with pytest.raises(AssertionError):
        _ways_back(on_the_old)
    # Nor is a release a way back that the map lists twice, the second time with another digest:
    # Terraform would take the second and say nothing.
    for release in (back, runs):
        (body,) = [body for listed, body in _digest_entries(tf) if listed == release]
        entry = f'    "{release}" = {{\n{body}    }}\n'
        assert tf.count(entry) == 1
        twice = tf.replace(entry, entry + entry.replace(_digests(tf)[release]["fastpath"], "0" * 64))
        assert [listed for listed, _ in _digest_entries(twice)].count(release) == 2
        with pytest.raises(AssertionError):
            _ways_back(twice)
        assert _digest_problems(twice) == [f"{release} has 2 entries of digests"]
        # However the second is written: with a comment after its brace, or on one line.
        digest = _digests(tf)[release]
        for other in (
            entry.replace("= {\n", "= { # again\n", 1).replace(digest["fastpath"], "0" * 64),
            f'    "{release}" = {{ fastpath = "{"0" * 64}", sha256sums = "{digest["sha256sums"]}" }}\n',
        ):
            also = tf.replace(entry, entry + other)
            assert [listed for listed, _ in _digest_entries(also)].count(release) == 1
            assert _digest_keys(also).count(release) == 2
            with pytest.raises(AssertionError):
                _ways_back(also)
            assert f"{release} has 2 entries of digests" in _digest_problems(also)
        # A second entry that no reader here counts, its release without quotes or in brackets, or its
        # value in brackets, is found by how it is written: the map has a line that is no entry's.
        values = f'      fastpath   = "{"0" * 64}"\n      sha256sums = "{digest["sha256sums"]}"\n'
        for other in (
            f"    {release} = {{\n{values}    }}\n",
            f'    ("{release}") = {{\n{values}    }}\n',
            f'    "{release}" = ({{\n{values}    }})\n',
            f'    /* */ "{release}" = {{\n{values}    }}\n',
        ):
            also = tf.replace(entry, entry + other)
            assert f"{release} has 2 entries of digests" not in _digest_problems(also) or "/*" in other
            unread = [p for p in _digest_problems(also) if p.startswith("the map of digests has a line that is no entry's")]
            assert unread and unread[0].endswith(other.splitlines()[0].strip()), (other, _digest_problems(also))
        # And an entry that is commented out is none: Terraform reads nothing of it.
        for sign in ("#", "//"):
            out = tf.replace(entry, entry + "".join(f"    {sign} {line.strip()}\n" for line in entry.splitlines()))
            assert out != tf and _digest_problems(out) == [] and _ways_back(out) == (back, runs)


def test_a_pin_without_its_digests_is_found() -> None:
    """The control: a pin moved without an entry, a short digest, an
    uppercase one and an entry missing sha256sums each fail the check."""
    tf = _read(TF)
    pinned = re.search(r'^(\s*fastpath_release\s*=\s*")([0-9a-f]{40})"$', tf, re.M)
    assert pinned
    entry = _digests(tf)[pinned.group(2)]
    moved = tf.replace(pinned.group(0), f'{pinned.group(1)}{"f" * 40}"')
    assert any("has no digests" in p for p in _digest_problems(moved)), _digest_problems(moved)
    short = tf.replace(entry["fastpath"], entry["fastpath"][:63])
    assert any("fastpath" in p and "not a sha256 digest" in p for p in _digest_problems(short))
    upper = tf.replace(entry["sha256sums"], entry["sha256sums"].upper())
    assert any("sha256sums" in p and "not a sha256 digest" in p for p in _digest_problems(upper))
    dropped = re.sub(rf'\n\s*sha256sums\s*=\s*"{entry["sha256sums"]}"', "", tf, count=1)
    assert any("not fastpath and sha256sums" in p for p in _digest_problems(dropped))


def test_the_digests_reach_the_instances_and_a_missing_one_fails_the_plan() -> None:
    """The node and the load generator take the pinned digests as instance
    attributes, looked up by the pinned release, and a precondition on each
    refuses a plan whose release has no well-formed pair."""
    tf = _read(TF)
    assert re.search(
        r"^\s*fastpath_release_sha256\s*=\s*try\(local\.fastpath_release_digests\[local\.fastpath_release\]\.fastpath, \"\"\)$",
        tf, re.M)
    assert re.search(
        r"^\s*fastpath_release_sums_sha256\s*=\s*try\(local\.fastpath_release_digests\[local\.fastpath_release\]\.sha256sums, \"\"\)$",
        tf, re.M)
    ok = tf[tf.index("fastpath_release_digests_ok = alltrue(["):]
    ok = ok[:ok.index("])")]
    for name in ("fastpath_release_sha256", "fastpath_release_sums_sha256"):
        assert f'can(regex("^[0-9a-f]{{64}}$", local.{name}))' in ok, name
    node = _block(tf, "google_compute_instance", "fastpath_node")
    loadgen = _block(tf, "google_compute_instance", "fastpath_loadgen")
    assert re.search(r"^\s*fastpath-release-sha256\s*=\s*local\.fastpath_release_sha256$", node, re.M)
    for block in (node, loadgen):
        assert re.search(r"^\s*fastpath-release-sums-sha256\s*=\s*local\.fastpath_release_sums_sha256$", block, re.M)
        assert re.search(r"precondition \{\n\s*condition\s*=\s*local\.fastpath_release_digests_ok\n", block)
        # Neither script reaches a running instance by a plan: a change to it
        # would replace the instance, which infra-apply refuses.
        assert "ignore_changes = [metadata_startup_script]" in block
    script = _read(SCRIPT)
    assert '"$(attribute fastpath-release-sha256)"' in script
    assert '"$(attribute fastpath-release-sums-sha256)"' in script
    assert '"$(attribute fastpath-release-sums-sha256 || true)"' in loadgen


def test_the_bucket_keeps_earlier_generations_and_every_live_release() -> None:
    """Versioning keeps what an overwrite or a delete replaced, and no rule
    deletes a live object: a release any pin may name stays readable."""
    bucket = _block(_read(TF), "google_storage_bucket", "fastpath_releases")
    assert re.search(r"versioning \{\n\s*enabled = true\n\s*\}", bucket)
    rules = re.findall(r"lifecycle_rule \{\n(.*?)\n  \}", bucket, re.S)
    assert rules
    for rule in rules:
        assert re.search(r'with_state\s*=\s*"ARCHIVED"', rule), rule
        days = re.search(r"days_since_noncurrent_time = (\d+)", rule)
        assert days and int(days.group(1)) >= 90, rule
    assert "retention_policy" not in bucket


# --- The node's install block (infra/fastpath_node_startup.sh.tftpl) ---------

_GCLOUD_DOWNLOAD = (
    'gcloud() {\n'
    '  [ "$1 $2" = "storage cp" ] || return 2\n'
    '  printf "%s\\n" "$3" >> "$CALLS"\n'
    '  local object="$BUCKET_DIR/${3#gs://}"\n'
    '  [ -f "$object" ] || { echo "no such object $3" >&2; return 1; }\n'
    '  cp "$object" "$4"\n'
    '}\n'
    "systemd-cat() { cat >&2; }\n"
)


def _install_block() -> str:
    """The node script's install block, rendered as Terraform renders it:
    from the install directory to the release file it writes."""
    script = _read(SCRIPT)
    start = script.index("install -d /opt/fastpath\n")
    end = script.index('echo "$release" > /opt/fastpath/release\n', start)
    block = script[start:end + len('echo "$release" > /opt/fastpath/release\n')]
    # The block's only interpolation is the bucket's name.
    assert set(re.findall(r"(?<!\$)\$\{(\w+)\}", block)) == {"release_bucket"}
    assert "%{" not in block.replace("%%{", "")
    return block.replace("${release_bucket}", "bucket").replace("$${", "${").replace("%%{", "%{")


class Node:
    def __init__(self, tmp: Path, files: dict[str, bytes], sums: bytes | None) -> None:
        self.tmp = tmp
        self.bucket = tmp / "bucket"
        self.opt = tmp / "opt"
        prefix = self.bucket / "bucket" / "fastpath" / RELEASE
        prefix.mkdir(parents=True)
        for name, data in files.items():
            (prefix / name).write_bytes(data)
        if sums is not None:
            (prefix / "SHA256SUMS").write_bytes(sums)
        self.calls = tmp / "calls"

    def preinstall(self) -> dict[str, bytes]:
        """A rebooted node's earlier install, which a refusal must leave."""
        self.opt.mkdir(parents=True, exist_ok=True)
        old = {name: f"old {name}\n".encode() for name in ("fastpath", "fastpathctl", "loadgen", "release")}
        for name, data in old.items():
            (self.opt / name).write_bytes(data)
        return old

    def installed(self) -> dict[str, bytes]:
        if not self.opt.exists():
            return {}
        return {p.name: p.read_bytes() for p in self.opt.iterdir() if p.is_file()}

    def run(self, release: str = RELEASE, **attributes: str) -> subprocess.CompletedProcess[str]:
        block = _install_block().replace("/opt/fastpath", str(self.opt))
        stub = (
            'attribute() { local name="A_${1//-/_}"; printf "%s" "${!name:-}"; }\n'
            + _GCLOUD_DOWNLOAD
            + f'release="{release}"\n'
        )
        env = _env(self.tmp, BUCKET_DIR=str(self.bucket), CALLS=str(self.calls),
                   **{"A_" + name.replace("-", "_"): value for name, value in attributes.items()})
        return subprocess.run(  # noqa: S603 - bash on the repository's own script
            [_bash(), "-c", "set -euo pipefail\n" + stub + block],
            capture_output=True, text=True, env=env, check=False,
        )


def _pins(files: dict[str, bytes], sums: bytes) -> dict[str, str]:
    return {"fastpath-release-sha256": _sha(files["fastpath"]), "fastpath-release-sums-sha256": _sha(sums)}


def _refused(ran: subprocess.CompletedProcess[str], why: str, release: str = RELEASE) -> None:
    assert ran.returncode == 1, (ran.stdout, ran.stderr)
    assert f"fastpath: release {release} failed verification: {why}" in ran.stderr, ran.stderr
    assert "; nothing installed, the unit not written or started" in ran.stderr, ran.stderr


def test_the_node_installs_a_release_that_matches_its_sums_and_pins(tmp_path: Path) -> None:
    files = _release()
    sums = _sums(files)
    node = Node(tmp_path, files, sums)
    ran = node.run(**_pins(files, sums))
    assert ran.returncode == 0, ran.stderr
    installed = node.installed()
    assert installed == {**files, "release": f"{RELEASE}\n".encode()}
    for name in FILES:
        assert (node.opt / name).stat().st_mode & 0o777 == 0o755, name
    # SHA256SUMS is read first, then each file; nothing is left staged.
    calls = node.calls.read_text().split()
    assert calls[0] == f"gs://bucket/fastpath/{RELEASE}/SHA256SUMS"
    assert calls[1:] == [f"gs://bucket/fastpath/{RELEASE}/{name}" for name in FILES]
    assert not list(node.opt.glob(".stage.*"))


def test_the_node_refuses_a_binary_its_sums_do_not_name(tmp_path: Path) -> None:
    """The bucket's binary overwritten, its SHA256SUMS not: refused, and a
    rebooted node's earlier install is left as it was."""
    files = _release()
    sums = _sums(files)
    node = Node(tmp_path, {**files, "fastpath": b"overwritten\n"}, sums)
    old = node.preinstall()
    ran = node.run(**_pins(files, sums))
    _refused(ran, f"fastpath has sha256 {_sha(b'overwritten' + bytes([10]))}, not SHA256SUMS's {_sha(files['fastpath'])}")
    assert node.installed() == old
    assert not list(node.opt.glob(".stage.*"))


def test_the_node_refuses_a_release_overwritten_with_new_sums(tmp_path: Path) -> None:
    """The release prefix overwritten whole, binary and a SHA256SUMS naming
    it: the pinned digest of SHA256SUMS refuses it."""
    files = _release()
    sums = _sums(files)
    forged = _release(fastpath=b"overwritten\n")
    node = Node(tmp_path, forged, _sums(forged))
    old = node.preinstall()
    ran = node.run(**_pins(files, sums))
    _refused(ran, f"its SHA256SUMS has sha256 {_sha(_sums(forged))}, not the pinned {_sha(sums)}")
    assert node.installed() == old


def test_the_node_holds_the_binary_to_its_own_pin(tmp_path: Path) -> None:
    """With SHA256SUMS's pin matching, the binary's own pin still refuses a
    fastpath other than the one pinned."""
    files = _release()
    sums = _sums(files)
    node = Node(tmp_path, files, sums)
    ran = node.run(**{**_pins(files, sums), "fastpath-release-sha256": "e" * 64})
    _refused(ran, f"fastpath has sha256 {_sha(files['fastpath'])}, not the pinned {'e' * 64}")
    assert node.installed() == {}


def test_the_node_refuses_a_release_without_readable_sums(tmp_path: Path) -> None:
    files = _release()
    sums = _sums(files)
    node = Node(tmp_path, files, None)
    old = node.preinstall()
    ran = node.run(**_pins(files, sums))
    _refused(ran, "its SHA256SUMS could not be read")
    assert node.installed() == old
    # Only SHA256SUMS was asked for.
    assert node.calls.read_text().split() == [f"gs://bucket/fastpath/{RELEASE}/SHA256SUMS"]


def test_the_node_refuses_a_listed_file_it_cannot_read_or_that_differs(tmp_path: Path) -> None:
    """A tool SHA256SUMS lists is checked like the binaries: missing or
    different, nothing is installed, the binaries included."""
    files = _release()
    sums = _sums(files)
    missing = {name: data for name, data in files.items() if name != "fastpathwatch"}
    node = Node(tmp_path / "missing", missing, sums)
    _refused(node.run(**_pins(files, sums)), "its SHA256SUMS lists fastpathwatch but fastpathwatch could not be read")
    assert node.installed() == {}
    node = Node(tmp_path / "differs", {**files, "loadgen": b"other\n"}, sums)
    _refused(node.run(**_pins(files, sums)), f"loadgen has sha256 {_sha(b'other' + bytes([10]))}")
    assert node.installed() == {}


def test_the_node_runs_a_release_without_the_tools_its_sums_do_not_list(tmp_path: Path) -> None:
    """A release from before P1 lists neither tool: the binaries install and
    the journal says the tools are not; the binaries themselves are needed."""
    files = {name: data for name, data in _release().items() if name not in TOOLS}
    sums = _sums(files)
    node = Node(tmp_path / "early", files, sums)
    ran = node.run(**_pins(files, sums))
    assert ran.returncode == 0, ran.stderr
    assert node.installed() == {**files, "release": f"{RELEASE}\n".encode()}
    for tool in TOOLS:
        assert f"release {RELEASE} carries no {tool}; P1's tools are not installed" in ran.stderr
    no_ctl = {name: data for name, data in _release().items() if name != "fastpathctl"}
    node = Node(tmp_path / "noctl", no_ctl, _sums(no_ctl))
    _refused(node.run(**_pins(no_ctl, _sums(no_ctl))), "its SHA256SUMS does not list fastpathctl")


def test_the_node_refuses_a_listing_that_is_not_one_digest(tmp_path: Path) -> None:
    files = _release()
    sums = _sums(files) + f"{'0' * 64}  fastpath\n".encode()
    node = Node(tmp_path, files, sums)
    _refused(node.run(**_pins(files, sums)), "its SHA256SUMS does not list one sha256 digest for fastpath")
    assert node.installed() == {}


def test_the_node_refuses_absent_or_malformed_pins(tmp_path: Path) -> None:
    files = _release()
    sums = _sums(files)
    pins = _pins(files, sums)
    node = Node(tmp_path, files, sums)
    for attribute in pins:
        for value in ("", "e" * 63, "E" * 64, "e" * 64 + " -roles auditor"):
            ran = node.run(**{**pins, attribute: value})
            _refused(ran, f"{attribute} is not a pinned sha256 digest")
    for release in ("", "0123456", RELEASE.upper(), RELEASE + "/../x"):
        _refused(node.run(release=release, **pins), "fastpath-release is not a 40-character commit", release)
    assert node.installed() == {}
    assert not node.calls.exists()


# --- The load generator's script (infra/fastpath.tf) -------------------------


def _loadgen_script() -> str:
    loadgen = _block(_read(TF), "google_compute_instance", "fastpath_loadgen")
    body = re.search(r"metadata_startup_script = <<-EOT\n(.*?)\n\s*EOT\n", loadgen, re.S)
    assert body
    script = textwrap.dedent(body.group(1))
    assert set(re.findall(r"(?<!\$)\$\{([\w.]+)\}", script)) == {"google_storage_bucket.fastpath_releases.name"}
    return script.replace("${google_storage_bucket.fastpath_releases.name}", "bucket").replace("$${", "${")


def _run_loadgen(tmp: Path, files: dict[str, bytes], sums: bytes | None, **attributes: str) -> tuple[
        subprocess.CompletedProcess[str], Path]:
    node = Node(tmp, files, sums)
    curl = (
        'curl() { local url="${*: -1}" name; name="A_${url##*/}"; name="${name//-/_}"; '
        '[ -n "${!name+x}" ] || return 22; printf "%s" "${!name}"; }\n'
    )
    script = _loadgen_script().replace("/opt/fastpath", str(node.opt))
    script = script.replace("#!/bin/bash\n", "#!/bin/bash\n" + curl + _GCLOUD_DOWNLOAD, 1)
    env = _env(tmp, BUCKET_DIR=str(node.bucket), CALLS=str(node.calls),
               **{"A_" + name.replace("-", "_"): value for name, value in attributes.items()})
    ran = subprocess.run(  # noqa: S603 - bash on the repository's own script
        [_bash(), "-c", script], capture_output=True, text=True, env=env, check=False,
    )
    return ran, node.opt


def test_the_load_generator_installs_only_verified_tools(tmp_path: Path) -> None:
    files = _release()
    sums = _sums(files)
    given = {"fastpath-release": RELEASE, "fastpath-release-sums-sha256": _sha(sums)}
    ran, opt = _run_loadgen(tmp_path / "ok", files, sums, **given)
    assert ran.returncode == 0, ran.stderr
    assert {p.name: p.read_bytes() for p in opt.iterdir() if p.is_file()} == {
        **{tool: files[tool] for tool in TOOLS}, "release": f"{RELEASE}\n".encode()}
    refusals = [
        ("differs", {**files, "loadgen": b"other\n"}, sums, given, "loadgen has sha256"),
        ("forged", _release(loadgen=b"other\n"), _sums(_release(loadgen=b"other\n")), given,
         "its SHA256SUMS has sha256"),
        ("nosums", files, None, given, "its SHA256SUMS could not be read"),
        ("unpinned", files, sums, {"fastpath-release": RELEASE},
         "fastpath-release-sums-sha256 is not a pinned sha256 digest"),
        ("short", files, sums, {**given, "fastpath-release-sums-sha256": "e" * 63},
         "fastpath-release-sums-sha256 is not a pinned sha256 digest"),
    ]
    for name, bucket, listed, attributes, why in refusals:
        ran, opt = _run_loadgen(tmp_path / name, bucket, listed, **attributes)
        assert ran.returncode == 1, (name, ran.stderr)
        assert "fastpath-loadgen: release" in ran.stderr and "nothing installed" in ran.stderr, (name, ran.stderr)
        assert why in ran.stderr, (name, ran.stderr)
        assert not opt.exists() or not [p for p in opt.iterdir() if p.is_file()], name


# --- The release workflow (.github/workflows/fastpath-release.yml) ------------


def _steps() -> dict[str, dict[str, object]]:
    workflow = yaml.safe_load(_read(WORKFLOW))
    return {step.get("name", step.get("uses", "")): step for step in workflow["jobs"]["release"]["steps"]}


def test_the_workflow_builds_outside_the_checkout_and_checks_each_binary() -> None:
    build = str(_steps()["Build the node's binaries"]["run"])
    assert "../release" not in _read(WORKFLOW)
    assert 'out="$RUNNER_TEMP/release"' in build
    builds = re.findall(r'go build -trimpath -ldflags="-s -w" -o "\$out/(\w+)" \./cmd/(\w+)', build)
    assert builds == [(name, name) for name in ("fastpath", "fastpathctl", "loadgen", "fastpathwatch")]
    assert "vcs.modified=false" in build and "vcs.revision=%s" in build


# As go: it builds in the module, asks git whether the tree is changed as it is then, and says of
# each binary, or of those below a folder, how it was built. What is no binary it refuses.
_AS_GO = r'''
import os, subprocess, sys
from pathlib import Path

commit, words = os.environ["COMMIT"], sys.argv[1:]
if words[0] == "build":
    if not Path("go.mod").is_file():
        sys.exit("go: no go.mod here")
    out = Path(words[words.index("-o") + 1])
    changed = subprocess.run(["git", "-C", os.environ["CHECKOUT"], "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
    out.write_text(f"{out.name} of {commit}\n" + "modified\n" * bool(changed))
elif words[:2] == ["version", "-m"] and words[2:]:
    refused = False
    for of in map(Path, words[2:]):
        for file in sorted(one for one in of.rglob("*") if one.is_file()) if of.is_dir() else [of]:
            if file.is_file() and f" of {commit}\n" in (text := file.read_text()):
                print(f"{file}: go1.26.10\n\tbuild\tvcs.revision={commit}\n\tbuild\tvcs.modified={str('modified' in text).lower()}")
            elif not of.is_dir():
                print(f"{file}: no binary", file=sys.stderr)
                refused = True
    sys.exit(refused)
else:
    sys.exit(f"go: {words}")
'''


def test_the_build_steps_sums_are_the_same_for_the_same_files(tmp_path: Path) -> None:
    """A release that is made again is compared with what the bucket has byte
    for byte, SHA256SUMS too: it has each file once and no other, in the order
    in which every release has had them."""
    files = _release(**{"load-mix.json": b"{}\n"})
    # The runner's own folder is not the checkout, and the step runs where the workflow says.
    runner, checkout = tmp_path / "runner", tmp_path / "checkout"
    tree = {"README.md": b"one\n", "fastpath/go.mod": b"module example\n", "fastpath/testdata/load-mix.json": files["load-mix.json"]}
    runner.mkdir()
    for name, data in tree.items():
        (checkout / name).parent.mkdir(parents=True, exist_ok=True)
        (checkout / name).write_bytes(data)
    workflow = yaml.safe_load(_read(WORKFLOW))
    step = _steps()["Build the node's binaries"]
    [where, *_] = [str(of["working-directory"]) for of in (
        step, *(one.get("defaults", {}).get("run", {}) for one in (workflow["jobs"]["release"], workflow)))
        if "working-directory" in of] or ["."]
    env = _env(tmp_path, RUNNER_TEMP=str(runner), CHECKOUT=str(checkout), COMMIT=RELEASE,
               PYTHON=sys.executable, AS_GO=str(tmp_path / "go.py"),
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    for words in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one"]):
        subprocess.run(["git", *words], cwd=checkout, env=env, check=True)  # noqa: S603, S607

    (tmp_path / "go.py").write_text(_AS_GO)
    ran = subprocess.run(  # noqa: S603 - bash on the repository's own workflow step
        [_bash(), "-c", 'set -eo pipefail\ngo() { "$PYTHON" "$AS_GO" "$@"; }\n' + str(step["run"])],
        capture_output=True, text=True, cwd=checkout / where, env=env, check=False)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    made = {path.name: path.read_bytes() for path in (runner / "release").iterdir()}
    assert made == {**files, "SHA256SUMS": _sums(files)}
    left = subprocess.run(["git", "status", "--porcelain", "--ignored"],  # noqa: S607
                          cwd=checkout, env=env, capture_output=True, text=True, check=True)
    assert left.stdout == ""


def _run_vcs_check(tmp: Path, infos: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """The build step's check of each binary's build information, with go
    version -m answering from the given text."""
    build = str(_steps()["Build the node's binaries"]["run"])
    check = build[build.index("for binary in fastpath fastpathctl loadgen fastpathwatch; do"):]
    (tmp / "info").mkdir(parents=True)
    for name, info in infos.items():
        (tmp / "info" / name).write_text(info)
    stub = 'go() { [ "$1 $2" = "version -m" ] || return 2; cat "$INFO/${3##*/}"; }\nout=/nonexistent\n'
    return subprocess.run(  # noqa: S603 - bash on the repository's own workflow step
        [_bash(), "-c", "set -eo pipefail\n" + stub + check], capture_output=True, text=True,
        env=_env(tmp, INFO=str(tmp / "info"), COMMIT=RELEASE), check=False,
    )


def _info(name: str, revision: str = RELEASE, modified: str = "false") -> str:
    return (f"/x/{name}: go1.26.10\n\tpath\texample/cmd/{name}\n\tbuild\t-trimpath=true\n\tbuild\tvcs=git\n"
            f"\tbuild\tvcs.revision={revision}\n\tbuild\tvcs.time=2026-11-16T00:00:00Z\n\tbuild\tvcs.modified={modified}\n")


def test_a_binary_built_from_a_modified_tree_is_not_released(tmp_path: Path) -> None:
    names = ("fastpath", "fastpathctl", "loadgen", "fastpathwatch")
    clean = _run_vcs_check(tmp_path / "clean", {name: _info(name) for name in names})
    assert clean.returncode == 0, clean.stdout + clean.stderr
    # The control: what fastpathctl reported when it was built into the
    # checkout after fastpath was written there, and a binary of another
    # commit, each stop the step.
    for case, infos in (
        ("modified", {**{name: _info(name) for name in names}, "fastpathctl": _info("fastpathctl", modified="true")}),
        ("revision", {**{name: _info(name) for name in names}, "loadgen": _info("loadgen", revision="f" * 40)}),
    ):
        ran = _run_vcs_check(tmp_path / case, infos)
        assert ran.returncode == 1, (case, ran.stdout)
        assert f"does not report vcs.revision={RELEASE} with vcs.modified=false" in ran.stdout, (case, ran.stdout)


class Upload:
    """The upload step, run with a gcloud that keeps the bucket in a directory
    and honours --if-generation-match=0 as Cloud Storage does."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.bucket = tmp / "bucket"
        self.buckets = str(yaml.safe_load(_read(WORKFLOW))["jobs"]["release"]["env"]["BUCKETS"])
        self.prefixes = [self.bucket / name / "fastpath" / RELEASE for name in self.buckets.split()]
        assert len(self.prefixes) == 2
        self.release = tmp / "runner" / "release"
        self.release.mkdir(parents=True)
        self.uploads = tmp / "uploads"
        self.files = _release()
        for name, data in self.files.items():
            (self.release / name).write_bytes(data)
        (self.release / "SHA256SUMS").write_bytes(_sums(self.files))

        self.whole = {**self.files, "SHA256SUMS": _sums(self.files)}

    def publish(self, bucket: int, name: str, data: bytes) -> None:
        self.prefixes[bucket].mkdir(parents=True, exist_ok=True)
        (self.prefixes[bucket] / name).write_bytes(data)

    def published(self) -> list[dict[str, bytes]]:
        """What each bucket holds of the release."""
        return [{p.name: p.read_bytes() for p in prefix.iterdir()} if prefix.exists() else {} for prefix in self.prefixes]

    def uploaded(self) -> list[tuple[int, str]]:
        """The run's uploads, in order: the bucket's place, and the file."""
        lines = self.uploads.read_text().split() if self.uploads.exists() else []
        return [(self.prefixes.index((self.bucket / line).parent), Path(line).name) for line in lines]

    def run(self, hide_existing: bool = False) -> subprocess.CompletedProcess[str]:
        """hide_existing: the existence check misses every object, as a run
        racing another for the same commit would, so only the upload's
        precondition stands between the run and an overwrite."""
        stub = (
            'gcloud() {\n'
            '  [ "$1 $2" = "storage cp" ] || return 2\n'
            '  shift 2\n'
            '  local guarded=""\n'
            '  if [ "$1" = "--if-generation-match=0" ]; then guarded=1; shift; fi\n'
            '  case "$1" in\n'
            '    gs://*)\n'
            '      [ -z "$HIDE" ] && [ -f "$BUCKET_DIR/${1#gs://}" ] || return 1\n'
            '      cp "$BUCKET_DIR/${1#gs://}" "$2" ;;\n'
            '    *)\n'
            '      [ -n "$guarded" ] || { echo "an upload without a precondition" >&2; return 3; }\n'
            '      local object="$BUCKET_DIR/${2#gs://}"\n'
            '      [ ! -e "$object" ] || { echo "412 Precondition Failed: $2" >&2; return 1; }\n'
            '      mkdir -p "$(dirname "$object")"\n'
            '      cp "$1" "$object"\n'
            '      printf "%s\\n" "${2#gs://}" >> "$UPLOADS" ;;\n'
            '  esac\n'
            '}\n'
        )
        run = str(_steps()["Upload the release"]["run"])
        env = _env(self.tmp, BUCKET_DIR=str(self.bucket), UPLOADS=str(self.uploads), HIDE="1" if hide_existing else "",
                   RUNNER_TEMP=str(self.tmp / "runner"), BUCKETS=self.buckets,
                   COMMIT=RELEASE, GITHUB_STEP_SUMMARY=str(self.tmp / "summary"))
        return subprocess.run(  # noqa: S603 - bash on the repository's own workflow step
            [_bash(), "-c", stub + run], capture_output=True, text=True, env=env, check=False,
        )


def _in(bucket: int, *names: str) -> list[tuple[int, str]]:
    return [(bucket, name) for name in names]


def _in_their_order(uploaded: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """The files of a bucket in the order of FILES, whatever order they were sent
    in; what comes before or after the sums, or in another bucket's turn, stays."""
    found: list[tuple[int, str]] = []
    for turn, of in itertools.groupby(uploaded, lambda one: (one[0], one[1] == "SHA256SUMS")):
        sent = list(of)
        found += sent if turn[1] else sorted(sent, key=lambda one: FILES.index(one[1]))
    return found


def test_the_workflow_publishes_a_new_release_with_its_sums_last(tmp_path: Path) -> None:
    """To each region's bucket, the first region's whole before the next."""
    upload = Upload(tmp_path)
    ran = upload.run()
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert _in_their_order(upload.uploaded()) == [*_in(0, *FILES, "SHA256SUMS"), *_in(1, *FILES, "SHA256SUMS")]
    assert upload.published() == [upload.whole] * 2
    assert f"published fastpath/{RELEASE}" in (tmp_path / "summary").read_text()


def test_the_workflow_leaves_an_identical_release_alone_and_completes_a_partial_one(tmp_path: Path) -> None:
    again = Upload(tmp_path / "again")
    assert again.run().returncode == 0
    again.uploads.unlink()
    ran = again.run()
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert again.uploaded() == []
    assert ran.stdout.count("byte-identical; left alone") == 12
    assert again.published() == [again.whole] * 2
    for whole, bucket in ((), 0), ((0,), 1), ((1,), 0):
        partial = Upload(tmp_path / f"partial-{bucket}-{len(whole)}")
        for complete in whole:
            for name, data in partial.whole.items():
                partial.publish(complete, name, data)
        partial.publish(bucket, "fastpath", partial.files["fastpath"])
        ran = partial.run()
        assert ran.returncode == 0, ran.stdout + ran.stderr
        rest = [] if whole else _in(1, *FILES, "SHA256SUMS")
        assert _in_their_order(partial.uploaded()) == [*_in(bucket, *FILES[1:], "SHA256SUMS"), *rest]
        assert partial.published() == [partial.whole] * 2


def test_the_workflow_never_overwrites_a_published_object(tmp_path: Path) -> None:
    """A published object that differs fails the run and stays as it was,
    whether the existence check sees it or a race hides it from the check
    (the upload's precondition refuses it then)."""
    for hide, bucket in itertools.product((False, True), (0, 1)):
        upload = Upload(tmp_path / f"hide-{hide}-{bucket}")
        upload.publish(bucket, "fastpathctl", b"published earlier\n")
        ran = upload.run(hide_existing=hide)
        assert ran.returncode == 1, (hide, bucket, ran.stdout)
        if hide:
            assert "412 Precondition Failed" in ran.stderr, ran.stderr
        else:
            # The comparison stops the run itself, before any upload is tried.
            assert f"fastpath/{RELEASE}/fastpathctl is already published and differs from this build" in ran.stdout
            assert "412" not in ran.stderr, ran.stderr
        assert upload.published()[bucket]["fastpathctl"] == b"published earlier\n"
        # SHA256SUMS, last, was not published there: that region's nodes refuse the
        # release. The other bucket has it whole or not at all.
        assert "SHA256SUMS" not in upload.published()[bucket]
        assert (bucket, "fastpathctl") not in upload.uploaded()
        assert upload.published()[1 - bucket] == (upload.whole if bucket else {})


def test_the_workflow_refuses_a_build_its_own_sums_do_not_match(tmp_path: Path) -> None:
    upload = Upload(tmp_path)
    (upload.release / "loadgen").write_bytes(b"changed after the sums\n")
    ran = upload.run()
    assert ran.returncode == 1
    assert upload.uploaded() == [] and upload.published() == [{}, {}]


# --- The pin process (docs/runbooks/fastpath-deploy.md) -----------------------


def test_the_runbook_says_how_to_fill_the_digests() -> None:
    runbook = _read(RUNBOOK)
    section = runbook[runbook.index("## Pinning a release"):]
    section = section[:section.index("\n## ")]
    for phrase in ("fastpath_release_digests", "SHA256SUMS", "sha256sums", "fastpath-release-sha256",
                   "fastpath-release-sums-sha256", "gcloud storage cat"):
        assert phrase in section, phrase
    assert "gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/COMMIT/SHA256SUMS" in section
    # The pin process in P0's runbook points at it.
    assert "Pinning a release" in _read(ROOT / "docs" / "runbooks" / "fastpath-p0.md")


def test_the_tests_sums_are_what_sha256sum_writes(tmp_path: Path) -> None:
    """The control for every case above: the SHA256SUMS these tests write is
    byte for byte what the workflow's sha256sum writes."""
    files = _release()
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    written = subprocess.run(  # noqa: S603 - sha256sum on files written here
        [_bash(), "-c", "sha256sum fastpath fastpathctl loadgen fastpathwatch load-mix.json"],
        cwd=tmp_path, capture_output=True, check=True, env=_env(tmp_path),
    ).stdout
    assert written == _sums(files)
