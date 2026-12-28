"""The second region's minute check (docs/design/fast-admission-regions.md, section
6): which nodes have it, what the startup script sets up, the metric of its good
lines, the policy on their absence, and the runbooks' queries."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import datetime
from fractions import Fraction
from functools import partial
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.patience import HANG
from tests.terraform_eval import Infra
from tests.test_fastpath_p1 import _source_at
from tests.test_fastpath_region_nodes import ADDRESS, NODE, _fleet
from tests.test_logging_sampling import (
    EXCLUSIONS,
    PROJECT_LOGS,
    _filter,
    matches,
    matches_either_way,
)

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_WORKSPACE = "8b682b96-d8ef-4631-b0ee-bbf41816f1f8"
RELEASE = "0123456789abcdef0123456789abcdef01234567"
ALL_FILES = ("fastpath", "fastpathctl", "loadgen", "fastpathwatch", "load-mix.json")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sums(files: dict[str, bytes]) -> bytes:
    return "".join(f"{_sha(data)}  {name}\n" for name, data in files.items()).encode()


def _release_files(*, with_loadgen: bool = True) -> dict[str, bytes]:
    names = ALL_FILES if with_loadgen else tuple(n for n in ALL_FILES if n != "loadgen")
    return {name: f"{name} of {RELEASE}\n".encode() for name in names}


def parse_systemd_unit(text: str) -> dict[str, dict[str, list[str]]]:
    """Parse a systemd unit file into {section: {key: [values...]}}.

    Follows systemd.syntax(7) comment lines (# or ;) and trailing-backslash
    line continuations so harmless rewrites (line wrapping, key order) produce
    the same parsed structure. It refuses what systemd and Python may read each in
    a way of its own: a control character anywhere, any but a plain character
    outside of a comment, and a section's name that does not stand alone on its line.
    """
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f]", text), f"a control character: {text!a}"
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    lines = text.split("\n")
    comment = re.compile(r" *(?:[#;].*)?")
    for line in lines:
        assert comment.fullmatch(line) or line.isascii(), f"not in plain characters: {line!a}"
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if comment.fullmatch(raw):
            continue
        # Join trailing-backslash continuations (skipping comment lines inside
        # a continuation, as systemd does).
        buf = raw
        while buf.endswith("\\") and not buf.endswith("\\\\"):
            buf = buf[:-1] + " "
            while i < len(lines):
                nxt = lines[i]
                i += 1
                if re.match(r" *[#;]", nxt):
                    continue
                buf += nxt.lstrip()
                break
        line = buf.strip()
        if line.startswith("[") and line.endswith("]"):
            name = raw[1:-1]
            assert re.fullmatch(r"\[[A-Za-z]+\]", raw), f"no section's name: {raw!r}"
            current = sections.setdefault(name, {})
            continue
        assert current is not None, f"assignment outside section: {line!r}"
        assert "=" in line, f"not a key=value line: {line!r}"
        key, value = line.split("=", 1)
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


GO_TRUE = frozenset({"1", "t", "T", "true", "TRUE", "True"})
GO_FALSE = frozenset({"0", "f", "F", "false", "FALSE", "False"})


def parse_exec_argv(exec_start: str) -> tuple[str, dict[str, str | bool], list[str]]:
    """Split an ExecStart command line into (binary, flags, positionals),
    accepting Go flag spellings (-f v, -f=v, --f v, --f=v) in any order."""
    # systemd reads an escape, a specifier and a variable in ways of its own.
    assert not set(exec_start) & set("\\%$"), f"not as it stands: {exec_start!r}"
    tokens = shlex.split(exec_start)
    assert tokens, "empty ExecStart"
    binary = tokens[0]
    bool_flags = {"check"}
    value_flags = {"front", "edge", "workspace"}
    flags: dict[str, str | bool] = {}
    positionals: list[str] = []
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        if tok == "--":
            positionals.extend(tokens[idx:])
            break
        if not tok.startswith("-") or tok == "-":
            positionals.append(tok)
            continue
        body = tok[2:] if tok.startswith("--") else tok[1:]
        if "=" in body:
            name, val = body.split("=", 1)
            assert name not in flags, f"duplicate flag {name!r}"
            if name in bool_flags:
                # As Go's strconv.ParseBool reads one.
                assert val in GO_TRUE | GO_FALSE, f"bad bool value {val!r}"
                flags[name] = val in GO_TRUE
            else:
                assert name in value_flags, f"unexpected flag {tok!r} in ExecStart"
                flags[name] = val
        elif body in bool_flags:
            assert body not in flags, f"duplicate flag {body!r}"
            flags[body] = True
        elif body in value_flags:
            assert body not in flags, f"duplicate flag {body!r}"
            assert idx < len(tokens), f"flag -{body} missing value"
            flags[body] = tokens[idx]
            idx += 1
        else:
            raise AssertionError(f"unexpected flag {tok!r} in ExecStart")
    return binary, flags, positionals


class _Metadata(BaseHTTPRequestHandler):
    """The metadata server, by each of its names. It answers only a request that has
    its header, and keeps each path that is asked for before the service serves, by
    whichever method and with whatever query."""

    server: _MetadataServer

    def parse_request(self) -> bool:
        read = super().parse_request()
        if read and not (self.server.log / "serving").exists():
            self.server.asked.add(self._asked().removeprefix("attributes/"))
        return read

    def _asked(self) -> str:
        return urlsplit(self.path).path.removeprefix("/computeMetadata/v1/instance/")

    def do_GET(self) -> None:
        asked = self._asked()
        code, body = 404, "an error page"
        if self.headers["Host"].removesuffix(":80") not in ("metadata.google.internal", "metadata", "169.254.169.254"):
            code = 421
        elif self.headers["Metadata-Flavor"] != "Google":
            code = 403
        elif urlsplit(self.path).query not in ("", "alt=text"):
            code = 400
        elif asked == f"attributes/{self.server.failing}":
            code = 500
        elif asked in self.server.answers:
            code, body = 200, self.server.answers[asked]
        self.send_response(code)
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, format: str, *args: Any) -> None:
        pass


class _MetadataServer(ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, answers: dict[str, str], log: Path, failing: str) -> None:
        super().__init__(("127.0.0.1", 0), _Metadata)
        self.answers, self.log, self.failing = answers, log, failing
        self.asked: set[str] = set()


class FakeNodeHost:
    """Runs the rendered startup script, all of it, inside an isolated root
    directory using real bash."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.fs = tmp / "fs"
        self.opt = self.fs / "opt" / "fastpath"
        self.systemd = self.fs / "etc" / "systemd" / "system"
        self.systemd.mkdir(parents=True)
        self.bucket = tmp / "bucket"
        # systemd's own state: a unit is what it was at the last daemon-reload,
        # and one that runs is what it was when it was started.
        self.loaded: dict[str, str] = {}
        self.active: dict[str, str] = {}
        self.enabled: set[str] = set()
        self.started: list[str] = []
        self.asked_before_serving: set[str] = set()
        # The priority of each text that the script says once it has started the service.
        self.said: list[str] = []
        self._run_count = 0

    def seed_release(self, bucket_name: str, files: dict[str, bytes]) -> tuple[bytes, dict[str, str]]:
        sums = _sums(files)
        prefix = self.bucket / bucket_name / "fastpath" / RELEASE
        if prefix.exists():
            shutil.rmtree(prefix)
        prefix.mkdir(parents=True)
        for name, data in files.items():
            (prefix / name).write_bytes(data)
        (prefix / "SHA256SUMS").write_bytes(sums)
        pins = {
            "fastpath-release": RELEASE,
            "fastpath-release-sha256": _sha(files["fastpath"]),
            "fastpath-release-sums-sha256": _sha(sums),
        }
        return sums, pins

    def run(
        self,
        script: str,
        metadata: dict[str, str],
        address: str,
        failing: str = "",
    ) -> subprocess.CompletedProcess[str]:
        self._run_count += 1
        log = self.tmp / f"systemctl_{self._run_count}"
        log.mkdir()

        redirected = (
            script.replace("/opt/fastpath", str(self.opt))
            .replace("/etc/systemd/system", str(self.systemd))
            .replace("/etc/google-cloud-ops-agent", str(self.fs / "etc" / "google-cloud-ops-agent"))
        )

        standins = (
            # No wait takes time. curl is the machine's own, and reaches the metadata
            # server above whatever it is asked for, for as long as a hang may take.
            "sleep() { :; }\n"
            "curl() {\n"
            "  local one given=() ended=no\n"
            '  for one in "$@"; do\n'
            '    if [ "$one" = -- ] && [ "$ended" = no ]; then given+=(--max-time "$HANG"); ended=yes; fi\n'
            '    given+=("$one")\n'
            "  done\n"
            '  if [ "$ended" = no ]; then given+=(--max-time "$HANG"); fi\n'
            '  command curl --connect-to "::127.0.0.1:$PORT" "${given[@]}"\n'
            "}\n"
            "systemd-cat() {\n"
            '  local text; text="$(cat)"\n'
            '  if [ -e "$LOG/serving" ] && [[ "$text" == *[![:space:]]* ]]; then printf "%s\\n" "$*" >> "$LOG/said"; fi\n'
            '  [ "$FAILING" != systemd-cat ]\n'
            "}\n"
            "gcloud() {\n"
            '  [ "$1 $2" = "storage cp" ] || return 2\n'
            '  local obj="$BUCKET_DIR/${3#gs://}"\n'
            '  [ -f "$obj" ] || { echo "missing $3" >&2; return 1; }\n'
            '  cp "$obj" "$4"\n'
            "}\n"
            # Each call is kept with the unit files as they are then. A unit without
            # a file can't be stopped, disabled or enabled, and $FAILING fails once
            # the service has been started.
            "calls=100\n"
            "systemctl() {\n"
            '  local rc=0 verb="" now="" waits=yes serves="" agent="" takes="" word words=() units=()\n'
            '  for word in "$@"; do\n'
            '    case "$takes$word" in\n'
            '      google-cloud-ops-agent*) agent=yes; continue ;;\n'
            "      -p|--property) takes=yes ;;\n"
            '      yes*) takes="" ;;\n'
            "      --now) now=yes ;;\n"
            '      --no-block) waits="" ;;\n'
            "      -*) ;;\n"
            '      *) if [ -z "$verb" ]; then verb="$word"; else units+=("$word"); fi ;;\n'
            "    esac\n"
            '    words+=("$word")\n'
            "  done\n"
            # The Ops Agent runs, and goes on running. What a call names beside it is asked for.
            '  if [ -n "$agent" ] && [ "${#units[@]}" = 0 ]; then\n'
            '    case "$verb" in show) echo 0; return 0 ;; restart|is-active) return 0 ;; esac\n'
            "  fi\n"
            '  set -- "${words[@]}"\n'
            '  calls=$((calls + 1)); cp -R "$SYSTEMD_DIR" "$LOG/$calls"\n'
            '  for word in ${units[@]+"${units[@]}"}; do\n'
            '    case "$word" in *.*) ;; *) word="$word.service" ;; esac\n'
            '    [ -e "$LOG/serving" ] || echo "$word" >> "$LOG/asked"\n'
            '    if [ ! -f "$SYSTEMD_DIR/$word" ]; then rc=5; fi\n'
            '    if [ "$word" = fastpath.service ]; then serves=yes; fi\n'
            "  done\n"
            '  if [ -e "$LOG/serving" ] && [ "$verb" = "$FAILING" ]; then rc=1; fi\n'
            '  case "$verb$now" in start|restart|enableyes) if [ "$serves$waits" = yesyes ]; then touch "$LOG/serving"; fi ;; esac\n'
            '  printf "%s\\n" "$rc" "$@" > "$LOG/$calls.call"\n'
            '  return "$rc"\n'
            "}\n"
        )
        bash = shutil.which("bash")
        assert bash
        answers = {f"attributes/{name}": value for name, value in metadata.items()}
        with _MetadataServer({**answers, "network-interfaces/0/ip": address}, log, failing) as server:
            serves = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            serves.start()
            try:
                ran = subprocess.run(  # noqa: S603 - bash on the repository's own script
                    [bash, "-c", standins + redirected],
                    capture_output=True,
                    text=True,
                    check=False,
                    env={
                        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                        "HOME": str(self.tmp),
                        "PORT": str(server.server_address[1]),
                        "HANG": str(HANG),
                        "BUCKET_DIR": str(self.bucket),
                        "LOG": str(log),
                        "FAILING": failing,
                        "SYSTEMD_DIR": str(self.systemd),
                        "TMPDIR": str(self.tmp),
                    },
                )
            finally:
                server.shutdown()
                serves.join()
        asked = log / "asked"
        assert not re.search(r"command not found|No such file", ran.stderr), ran.stderr
        self.asked_before_serving = server.asked | (
            set(asked.read_text(encoding="utf-8").split()) if asked.exists() else set())
        said = log / "said"
        self.said = [_priority(line) for line in said.read_text(encoding="utf-8").splitlines()] if said.exists() else []
        self._systemd_does(log)
        return ran

    def boot(self) -> None:
        """The machine starts: systemd reads its units, and starts the enabled ones."""
        self.loaded = self._read(self.systemd)
        self.active = {unit: self.loaded[unit] for unit in self.enabled if unit in self.loaded}

    def _read(self, folder: Path) -> dict[str, str]:
        """The units of a folder, with the paths that they have on a node."""
        return {p.name: p.read_text(encoding="utf-8").replace(str(self.opt), "/opt/fastpath") for p in folder.iterdir()}

    def _systemd_does(self, log: Path) -> None:
        self.started = []
        for call in sorted(log.glob("*.call")):
            rc, *words = call.read_text(encoding="utf-8").splitlines()
            options = {word for word in words if word.startswith("-")}
            verb, *units = [word for word in words if word not in options]
            units = [unit if "." in unit else f"{unit}.service" for unit in units]
            # Whatever else a call may be, this doesn't know what it does.
            assert options <= {"--now", "--no-block", "--quiet", "-q"}, words
            assert verb in {"daemon-reload", "enable", "disable", "start", "stop", "restart", "try-restart"}, words
            if rc != "0":
                continue
            # Both change the links of a unit's file as it is, and read all units again.
            files = self._read(call.with_suffix(""))
            if verb == "enable":
                self.enabled |= {unit for unit in units if "Install" in parse_systemd_unit(files[unit])}
            if verb == "disable":
                self.enabled -= set(units)
            if verb in ("daemon-reload", "enable", "disable"):
                self.loaded = files
            now = "--now" in options
            for unit in units:
                ran = unit in self.active
                if verb in ("stop", "restart", "try-restart") or verb == "disable" and now:
                    self.active.pop(unit, None)
                if verb in ("start", "restart") or verb == "try-restart" and ran or verb == "enable" and now:
                    if unit not in self.active:
                        # A unit that systemd has not read yet is read as it starts.
                        self.active[unit] = self.loaded.setdefault(unit, files[unit])
                        self.started.append(unit)

    def units(self) -> tuple[set[str], set[str], set[str]]:
        """The units that run, those that systemd knows, and those with a file."""
        return set(self.active), set(self.loaded), {p.name for p in self.systemd.iterdir()}


SERVICE, TIMER, CHECK = "fastpath.service", "fastpath-check.timer", "fastpath-check.service"
SERVES_ALONE = ({SERVICE}, {SERVICE}, {SERVICE})
EVERY_MINUTE = {"minutely", "*:*", "*:*:00", "*:0/1", "*-*-* *:*:00"}


PRIORITIES = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")


def _priority(words: str) -> str:
    """A systemd-cat call's priority, which is info where it gives none."""
    given = re.findall(r"(?:^| )(?:-p ?|--priority[= ])(\w+)", words)
    return PRIORITIES[int(given[-1])] if given and given[-1].isdigit() else given[-1] if given else "info"


def _warns(said: list[str]) -> bool:
    return any(priority in PRIORITIES[:5] for priority in said)


def _seconds(text: str) -> float:
    """A time span of systemd.time(7) in seconds."""
    units = {"us": 1e-6, "\u00b5s": 1e-6, "\u03bcs": 1e-6, "usec": 1e-6, "ms": 1e-3, "msec": 1e-3, "": 1, "s": 1, "sec": 1, "second": 1, "seconds": 1, "m": 60, "min": 60, "minute": 60, "minutes": 60,
             "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600}
    span = r"(\d+(?:\.\d+)?)\s*([a-z\u00b5\u03bc]*)"
    parts = re.findall(span, text)
    assert parts and not re.sub(span, "", text).strip(), text
    return sum(float(number) * units[unit] for number, unit in parts)


def _duration(text: str) -> Fraction:
    """A duration as Monitoring takes it, in seconds."""
    assert re.fullmatch(r"\d+(\.\d{1,9})?s", text), text
    return Fraction(text[:-1])


def _flag(text: str) -> bool:
    """A boolean of systemd.syntax(7)."""
    said = {"1": True, "yes": True, "true": True, "on": True, "0": False, "no": False, "false": False, "off": False}
    return said[text.lower()]


def _listed(values: list[str]) -> list[str]:
    """What is left of a list, which an empty assignment empties."""
    left: list[str] = []
    for value in values:
        left = [*left, value] if value else []
    return left


# What systemd takes a setting for that a unit doesn't give, of the settings that
# the check's two units may give at all: any other one, or another section, has to
# be thought about here first.
DEFAULTS: dict[str, dict[str, Any]] = {
    CHECK: {
        "Unit": {"Description": "", "Documentation": ""},
        "Service": {
            "Type": "simple", "ExecStart": [], "RemainAfterExit": "no", "Restart": "no", "TimeoutStartSec": "90s",
            "DynamicUser": "no", "CapabilityBoundingSet": ["every one"], "PrivateDevices": "no",
            "ProtectControlGroups": "no", "ProtectKernelModules": "no", "ProtectKernelTunables": "no",
        },
    },
    TIMER: {
        "Unit": {"Description": "", "Documentation": ""},
        "Timer": {"OnCalendar": [], "Unit": CHECK, "AccuracySec": "1min", "RandomizedDelaySec": "0",
                  "FixedRandomDelay": "no", "Persistent": "no"},
        "Install": {"WantedBy": []},
    },
}


def _goes_by(name: str, text: str) -> dict[str, dict[str, Any]]:
    """The settings that systemd goes by: of a list all of them since an empty one,
    of anything else the last one, and its own default for one that is not given or
    is given empty."""
    given = parse_systemd_unit(text)
    assert set(given) <= set(DEFAULTS[name]), given.keys()
    settings = {}
    for section, defaults in DEFAULTS[name].items():
        assigned = given.get(section, {})
        assert set(assigned) <= set(defaults), assigned.keys()
        settings[section] = {
            key: default if key not in assigned else
            _listed(assigned[key]) if isinstance(default, list) else assigned[key][-1] or default
            for key, default in defaults.items()}
    return settings


def _node(name: str) -> tuple[str, dict[str, str], str]:
    node = _fleet().of(NODE)[name]
    script = node.get("metadata_startup_script")
    bucket = next(iter(set(re.findall(r"gs://([a-z0-9-]+)/", script))))
    return script, dict(node.get("metadata")), bucket


# Each zone that a node of the second region may be in.
ZONES = ("us-east4-a", "us-east4-b", "us-east4-c")


def _journal_entry(
    message: str,
    *,
    unit: str | None = "fastpath-check.service",
    zone: str = "us-east4-b",
    log_name: str = PROJECT_LOGS + "fastpath_journal",
    severity: str = "INFO",
    payload_field: str = "MESSAGE",
) -> dict[str, Any]:
    labels: dict[str, str] = {"compute.googleapis.com/resource_name": "tr-fastpath-east-1"}
    if unit is not None:
        labels["unit"] = unit
    return {
        "logName": log_name,
        "resource": {"type": "gce_instance", "labels": {"instance_id": "1", "zone": zone}},
        "labels": labels,
        "jsonPayload": {payload_field: message},
        "severity": severity,
    }


# --- What the startup script sets up ------------------------------------------


def _start(host: FakeNodeHost, node: str = "east", *, loadgen: bool = True, failing: str = "",
           without: str = "", **given: str) -> list[str]:
    """One start of a node, whose service has to be up, and started once and before
    its check is looked at, whatever becomes of that. Returns the priorities of what
    was said from then on."""
    script, meta, bucket = _node(node)
    _, pins = host.seed_release(bucket, _release_files(with_loadgen=loadgen))
    meta = {key: value for key, value in meta.items() if not (without and key.startswith(without))}
    host.boot()
    served = SERVICE in host.active
    ran = host.run(script, {**meta, **pins, **{k.replace("_", "-"): v for k, v in given.items()}}, ADDRESS[node], failing)
    assert ran.returncode == 0, ran.stderr
    assert SERVICE in host.active
    assert SERVICE in host.enabled
    assert host.started.count(SERVICE) == (0 if served else 1)
    # Of the metadata server, or of systemd.
    assert not host.asked_before_serving & {"fastpath-cell-check", CHECK, TIMER}
    return host.said


@pytest.mark.xdist_group("fastpath-pinned-source")
def test_the_pinned_release_takes_the_checks_command_while_the_second_region_has_a_node() -> None:
    """Each check of a node there runs the load generator that is pinned. The file of
    that release has the command that its own tests ran with its flags
    (TestCellCheckTakesTheNodesCommand), and it is published only when they passed. The
    unit is held to the file that is here (below). While the region has no node, a
    release from before the file may be pinned, as on the way back."""
    infra, name = Infra(), "fastpath/testdata/cell_check_command_v1.json"
    if any(_is_second(node) for node in infra.of(NODE).values()):
        there, here = (parse_exec_argv(shlex.join(["loadgen", *json.loads(text)])) for text in (
            _source_at(infra.local("fastpath_release"), name), (ROOT / name).read_text(encoding="utf-8")))
        assert there == here


@pytest.mark.parametrize("node", ["east", "east-plain"])
def test_a_node_of_the_second_region_checks_itself_every_minute(tmp_path: Path, node: str) -> None:
    host = FakeNodeHost(tmp_path)
    assert _start(host, node) == []
    # The timer runs from now on, and the start waits for no check.
    assert host.units() == ({SERVICE, TIMER}, {SERVICE, TIMER, CHECK}, {SERVICE, TIMER, CHECK})
    at_first = dict(host.loaded)

    host.boot()
    assert set(host.active) == {SERVICE, TIMER}
    assert host.loaded == at_first

    assert len(parse_systemd_unit(host.loaded[CHECK])["Service"]["ExecStart"]) == 1
    check, timer = (_goes_by(unit, host.loaded[unit]) for unit in (CHECK, TIMER))
    service = check["Service"]
    (command,) = service.pop("ExecStart")
    assert parse_exec_argv(command) == ("/opt/fastpath/loadgen", {
        "check": True, "front": f"http://{ADDRESS[node]}:8080", "edge": f"http://{ADDRESS[node]}:8081",
        "workspace": SYNTHETIC_WORKSPACE}, [])
    # And as the file that the program's own test runs has it (TestCellCheckTakesTheNodesCommand).
    words = json.loads((ROOT / "fastpath/testdata/cell_check_command_v1.json").read_text(encoding="utf-8"))
    ran = shlex.join(["/opt/fastpath/loadgen", *words]).replace(ADDRESS["east"], ADDRESS[node])
    assert parse_exec_argv(ran) == parse_exec_argv(command)
    # A oneshot, so that no two run at once, which has ended when it exits, so that
    # the timer starts the next. It ends by itself in 45 seconds.
    assert service.pop("Type") == "oneshot"
    assert service.pop("Restart") == "no"
    assert 45 < _seconds(service.pop("TimeoutStartSec")) <= 60
    assert not _flag(service.pop("RemainAfterExit"))
    # As little as it needs: no user of its own to keep, no capability, no device.
    assert service.pop("CapabilityBoundingSet") == []
    assert {key: _flag(value) for key, value in service.items()} == dict.fromkeys((
        "DynamicUser", "PrivateDevices", "ProtectControlGroups", "ProtectKernelModules", "ProtectKernelTunables"), True)

    every = timer["Timer"]
    assert every["Unit"] == CHECK
    assert every["OnCalendar"] and set(every["OnCalendar"]) <= EVERY_MINUTE
    assert _seconds(every["AccuracySec"]) <= 60
    # A node's own delay, the same each time, so that its checks stay a minute apart.
    assert _seconds(every["RandomizedDelaySec"]) < 60
    assert _flag(every["FixedRandomDelay"]) or not _seconds(every["RandomizedDelaySec"])
    assert "timers.target" in " ".join(timer["Install"]["WantedBy"]).split()

    # The service has no word on them either.
    main = parse_systemd_unit(host.loaded[SERVICE])
    assert not any("fastpath-check" in value for part in main.values() for key, values in part.items()
                   if key not in ("Description", "Documentation") for value in values)


@pytest.mark.parametrize("earlier", [False, True])
@pytest.mark.parametrize("node, given", [
    ("one", {}),
    ("east", {"without": "fastpath-cell-check"}),
    ("east", {"fastpath_cell_check": ""}),
])
def test_a_node_without_the_attribute_has_no_check_and_keeps_none(
    tmp_path: Path, earlier: bool, node: str, given: dict[str, str],
) -> None:
    host = FakeNodeHost(tmp_path)
    if earlier:
        _start(host)
    assert _start(host, node, **given) == []
    assert host.units() == SERVES_ALONE


@pytest.mark.parametrize("earlier", [False, True])
@pytest.mark.parametrize("given", [
    {"loadgen": False},
    {"without": "fastpath-edge-"},
    *({"fastpath_cell_check": wrong} for wrong in (
        SYNTHETIC_WORKSPACE.upper(),
        SYNTHETIC_WORKSPACE[:-1] + "F",
        SYNTHETIC_WORKSPACE[:-1] + "g",
        SYNTHETIC_WORKSPACE.replace("-", ""),
        SYNTHETIC_WORKSPACE[:-1],
        SYNTHETIC_WORKSPACE + "0",
        SYNTHETIC_WORKSPACE + " -front http://other",
        # Two lines, of which one alone would do.
        SYNTHETIC_WORKSPACE + "\nUser=root",
        "true\n" + SYNTHETIC_WORKSPACE,
    )),
])
def test_a_check_that_cannot_be_set_up_is_said_and_the_node_serves(
    tmp_path: Path, earlier: bool, given: dict[str, Any],
) -> None:
    host = FakeNodeHost(tmp_path)
    if earlier:
        _start(host)
    assert _warns(_start(host, **given))
    assert host.units() == SERVES_ALONE
    assert host.enabled == {SERVICE}


@pytest.mark.parametrize("loadgen", [True, False])
@pytest.mark.parametrize("earlier", [False, True])
@pytest.mark.parametrize("failing", ["fastpath-cell-check", "daemon-reload", "enable"])
def test_a_node_serves_when_a_step_of_its_check_fails(
    tmp_path: Path, failing: str, earlier: bool, loadgen: bool,
) -> None:
    host = FakeNodeHost(tmp_path)
    if earlier:
        _start(host)
    assert _warns(_start(host, failing=failing, loadgen=loadgen))
    assert set(host.active) == {SERVICE}
    assert host.enabled == {SERVICE}


def test_a_node_starts_when_it_cannot_even_say_that_its_check_failed(tmp_path: Path) -> None:
    host = FakeNodeHost(tmp_path)
    assert _start(host, failing="systemd-cat", fastpath_cell_check="none")
    assert host.units() == SERVES_ALONE


def test_systemd_parser_tolerates_harmless_rewrites() -> None:
    """Reordering flags, using -flag=value, or continuing a line with \\ must
    parse to the same sections, keys and argv."""
    rewritten = (
        "[Service]\n"
        "# comment\n"
        "Type = oneshot\n"
        "ExecStart=/opt/fastpath/loadgen \\\n"
        "  -workspace=" + SYNTHETIC_WORKSPACE + " \\\n"
        "  -edge http://10.150.0.2:8081 \\\n"
        "  -front http://10.150.0.2:8080 \\\n"
        "  -check\n"
    )
    parsed = parse_systemd_unit(rewritten)
    assert parsed["Service"]["Type"] == ["oneshot"]
    binary, flags, pos = parse_exec_argv(parsed["Service"]["ExecStart"][0])
    assert binary == "/opt/fastpath/loadgen"
    assert pos == []
    assert flags == {
        "check": True,
        "front": "http://10.150.0.2:8080",
        "edge": "http://10.150.0.2:8081",
        "workspace": SYNTHETIC_WORKSPACE,
    }


@pytest.mark.parametrize(("word", "read"), [("-check=1", True), ("--check=T", True), ("-check=false", False)])
def test_a_commands_switch_is_read_as_go_reads_it(word: str, read: bool) -> None:
    assert parse_exec_argv(f"loadgen {word}") == ("loadgen", {"check": read}, [])


@pytest.mark.parametrize("words", [
    "-check=yes", "-check=", "-chek", "-chek=true", "-fronts=http://a", "-front", "-front=a -front b", "-check=\\t", "-front=%H", "-front=$A"])
def test_a_command_that_is_not_plainly_the_checks_is_refused(words: str) -> None:
    with pytest.raises(AssertionError):
        parse_exec_argv(f"loadgen {words}")


@pytest.mark.parametrize("text", ["[Service ]\nType=oneshot\n", " [Service]\n", "[]\n", "[Service]\nType=oneshot\u00a0\n", "[Service]\nType=\toneshot\n"])
def test_a_unit_that_systemd_may_read_otherwise_is_refused(text: str) -> None:
    with pytest.raises(AssertionError):
        parse_systemd_unit(text)


# --- Terraform evaluation via tests/terraform_eval.py ------------------------


def _is_second(node: Any) -> bool:
    return bool(node.get("zone").startswith("us-east4-"))


def test_the_second_regions_nodes_alone_have_the_check() -> None:
    for infra in (Infra(), _fleet()):
        for name, node in infra.of(NODE).items():
            given = {key: value for key, value in node.get("metadata").items() if key == "fastpath-cell-check"}
            assert given == ({"fastpath-cell-check": SYNTHETIC_WORKSPACE} if _is_second(node) else {}), name
    assert _node("east")[1]["fastpath-cell-check"] == SYNTHETIC_WORKSPACE

    # The workspace that the enabler keeps enabled.
    lists = (ROOT / "scripts" / "deploy" / "fastpath_lists.sh").read_text(encoding="utf-8")
    for name, there in (("TR_FASTPATH_ENABLER_INCLUDE", True), ("TR_FASTPATH_PILOT_EXCLUDE", False)):
        listed = re.search(rf'^{name}="([^"]+)"$', lists, re.M)
        assert listed
        assert (SYNTHETIC_WORKSPACE in [item.strip() for item in listed.group(1).split(",")]) is there, name


def test_the_policy_is_on_while_the_second_region_has_a_node() -> None:
    spec = {"machine_type": "e2-standard-4", "cache_wait": ""}
    fleets = [Infra(), *(Infra(each={NODE: {f"node-{n}": {"zone": zone, **spec} for n, zone in enumerate(zones)}})
                         for zones in ((), ("us-central1-b",), ("us-east4-c",), ("us-central1-a", "us-east4-b")))]
    for infra in fleets:
        nodes = infra.of(NODE).values()
        policy = infra.of("google_monitoring_alert_policy.fastpath_cell_check_absent")
        assert policy.get("enabled") is any(_is_second(node) for node in nodes)


def test_metric_and_alert_policy_configuration() -> None:
    infra = Infra()
    metric = infra.of("google_logging_metric.fastpath_cell_check_ok")
    policy = infra.of("google_monitoring_alert_policy.fastpath_cell_check_absent")
    neighbour = infra.of("google_monitoring_alert_policy.fastpath_fleet_audit_absent")

    # Metric: counter delta INT64 labelled by nothing extra.
    assert metric.get("project") == infra.local("gcp_project_id")
    assert metric.get("name") == "fastpath_cell_check_ok"
    # One that is disabled counts nothing, and says nothing of that.
    assert "disabled" not in metric.body.given or metric.get("disabled") is False
    assert "label_extractors" not in metric.body.given
    assert "value_extractor" not in metric.body.given
    (desc,) = metric.blocks("metric_descriptor")
    assert desc.get("metric_kind") == "DELTA"
    assert desc.get("value_type") == "INT64"
    assert desc.get("unit") == "1"
    assert desc.blocks("labels") == []

    assert policy.get("project") == neighbour.get("project")
    assert policy.get("combiner") == "OR"
    assert policy.get("severity") == neighbour.get("severity") == "ERROR"
    assert policy.get("notification_channels") == neighbour.get("notification_channels")
    assert policy.get("display_name").startswith("TR Fast path:")
    # No data is the fault itself, so that an incident must not close for want of it.
    (strategy,) = policy.blocks("alert_strategy")
    assert _duration(strategy.get("auto_close")) == 7 * 24 * 3600

    (cond,) = policy.blocks("conditions")
    assert cond.blocks("condition_threshold") == []
    assert cond.blocks("condition_matched_log") == []
    (absent,) = cond.blocks("condition_absent")
    (agg,) = absent.blocks("aggregations")
    # A quarter of an hour with the time that a point stays in the window, each
    # as Monitoring takes it: whole minutes, two of them at the least, and one.
    silent, window = _duration(absent.get("duration")), _duration(agg.get("alignment_period"))
    assert silent + window == 900 and silent >= 120 and silent % 60 == 0 and window >= 60
    assert agg.get("per_series_aligner") == "ALIGN_SUM"
    assert agg.get("cross_series_reducer") == "REDUCE_SUM"
    assert "group_by_fields" not in agg.body.given
    (trig,) = absent.blocks("trigger")
    assert trig.get("count") == 1

    assert _clauses(absent.get("filter")) == {
        'resource.type="gce_instance"',
        'metric.type="logging.googleapis.com/user/fastpath_cell_check_ok"',
        'resource.labels.zone=starts_with("us-east4-")',
    }

    (doc,) = policy.blocks("documentation")
    assert "docs/runbooks/fastpath-alerts.md" in doc.get("content")


# --- Log metric filter against made-up log entries ---------------------------


@pytest.mark.parametrize("zone", ZONES)
def test_metric_filter_matches_only_good_check_lines(zone: str) -> None:
    entry = partial(_journal_entry, zone=zone)
    metric_filter = Infra().of("google_logging_metric.fastpath_cell_check_ok").get("filter")

    # Good lines, including zero and longer took_ms values.
    assert matches(metric_filter, entry("fastpath cell check: ok=true took_ms=42"))
    assert matches(metric_filter, entry("fastpath cell check: ok=true took_ms=0"))
    assert matches(metric_filter, entry("fastpath cell check: ok=true took_ms=1234567890123"))

    # Bad line.
    assert not matches(
        metric_filter,
        entry('fastpath cell check: ok=false took_ms=42 what={"stream":{"ok":false,"outcome":"authorize_failed"}}'),
    )
    # Same words from another unit or missing unit.
    assert not matches(metric_filter, entry("fastpath cell check: ok=true took_ms=42", unit="fastpath.service"))
    assert not matches(metric_filter, entry("fastpath cell check: ok=true took_ms=42", unit="other.service"))
    assert not matches(metric_filter, entry("fastpath cell check: ok=true took_ms=42", unit=None))

    # Words that only contain it (not at start, no trailing space, extra suffix).
    assert not matches(metric_filter, entry("note: fastpath cell check: ok=true took_ms=42"))
    assert not matches(metric_filter, entry("2026/12/27 00:00:00 fastpath cell check: ok=true took_ms=42"))
    assert not matches(metric_filter, entry("fastpath cell check: ok=true2 took_ms=42"))
    assert not matches(metric_filter, entry("fastpath cell check: ok=true"))
    assert not matches(metric_filter, entry("fastpath cell check: ok=true took_ms="))
    assert not matches(metric_filter, entry("fastpath cell check: ok=true took_ms=soon"))
    assert not matches(metric_filter, entry("fastpath cell check: ok=true garbage"))
    assert not matches(metric_filter, entry("fastpath cell check: ok=true took_ms=42 what={}"))
    assert not matches(metric_filter, entry("fastpath cell check: ok=true\ttook_ms=42"))
    assert not matches(metric_filter, entry("line1\nfastpath cell check: ok=true took_ms=42"))

    # Wrong log or wrong field casing.
    assert not matches(
        metric_filter,
        entry("fastpath cell check: ok=true took_ms=42", log_name=PROJECT_LOGS + "syslog"),
    )
    assert not matches(
        metric_filter,
        entry("fastpath cell check: ok=true took_ms=42", payload_field="message"),
    )


@pytest.mark.parametrize("zone", ZONES)
def test_no_logging_exclusion_or_ops_agent_filter_drops_cell_check_lines(zone: str) -> None:
    entry = partial(_journal_entry, zone=zone)
    good = entry("fastpath cell check: ok=true took_ms=17")
    bad = entry('fastpath cell check: ok=false took_ms=17 what={"edge":{"ok":false,"outcome":"bad_status","status":503}}')
    for name in EXCLUSIONS:
        flt = _filter(name)
        assert not matches_either_way(flt, good), name
        assert not matches_either_way(flt, bad), name

    # The Ops Agent's own exclude_logs rule must not drop fastpath-check.service lines.
    startup = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    (agent_rule,) = re.findall(r"match_any:\n\s+- '([^']+)'", startup)
    for line in (good, bad):
        raw = {
            **line,
            "jsonPayload": {**line["jsonPayload"], "_SYSTEMD_UNIT": "fastpath-check.service"},
        }
        assert not matches(agent_rule, raw)


# --- The runbooks' queries ----------------------------------------------------


APPLIED, NOW = "2026-12-01T02:03:04Z", "2026-12-01T03:14:15Z"


def _runs(tmp_path: Path, runbook: str, about: str) -> list[list[str]]:
    """The arguments that a runbook's blocks about something hand to gcloud and to
    curl, as Bash makes them out of the text at one time, far from UTC's."""
    text = (ROOT / "docs" / "runbooks" / runbook).read_text(encoding="utf-8")
    blocks = [block for block in re.findall(r"```bash\n(.*?)```", text, re.S) if about in block]
    bash = shutil.which("bash")
    assert bash and blocks
    log, date = tmp_path / "said", tmp_path / "date.py"
    date.write_text(
        "import sys\n"
        "from datetime import datetime, timedelta\n"
        "utc = [w for w in sys.argv[1:] if w in ('-u', '--utc', '--universal')]\n"
        "(form,) = [w for w in sys.argv[1:] if w not in utc]\n"
        "assert form[0] == '+'\n"
        f"now = datetime.fromisoformat({NOW!r}) + timedelta(hours=0 if utc else 5)\n"
        "print(now.strftime(form[1:].replace('%F', '%Y-%m-%d').replace('%T', '%H:%M:%S')))\n", encoding="utf-8")
    standins = (
        'note() { printf "%s\\0" "$@" >> "$LOG"; printf "\\n\\0" >> "$LOG"; }\n'
        # A token is asked for in two words, with gcloud's --quiet wherever it stands.
        "gcloud() {\n"
        '  local word words=(); for word in "$@"; do case "$word" in -q|--quiet) ;; *) words+=("$word") ;; esac; done\n'
        '  case "${#words[@]}|${words[*]}" in "2|auth print-access-token") echo a-token ;;\n'
        '  *"|auth"*) return 2 ;; *) note gcloud "$@" ;; esac; }\n'
        'curl() { note curl "$@"; }\n'
        'date() { "$PYTHON" -I "$DATE" "$@"; }\n'
    )
    for block in blocks:
        subprocess.run(  # noqa: S603 - bash on the repository's own runbook
            [bash, "-euc", standins + block], check=True, stdin=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "LOG": str(log), "APPLY_TIME": APPLIED,
                 "PYTHON": sys.executable, "DATE": str(date)})
    calls = log.read_text(encoding="utf-8").split("\0\n\0")
    return [call.split("\0") for call in calls if call]


def _arguments(words: list[str], flags: str = "", options: str = "") -> argparse.Namespace:
    """A call's words in whatever order: its flags, its options with their values,
    and the rest, and none that isn't named here."""
    parser = argparse.ArgumentParser(allow_abbrev=False, add_help=False, exit_on_error=False)
    for names in flags.split():
        parser.add_argument(*names.split("|"), action="store_true")
    for names in options.split():
        parser.add_argument(*names.split("|"), action="append", default=[])
    parser.add_argument("rest", nargs="*")
    return parser.parse_intermixed_args(words)


# What the runbooks' queries print of an entry, compared whole: only gcloud reads its
# own formats, and it is not on every machine that runs this. Another one is tried
# with gcloud before it is put here; without any, gcloud shows whole entries.
SHOWN: tuple[list[str], ...] = ([], ["json"], ["yaml"], ['table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'])


@pytest.mark.parametrize("runbook, good", [("fastpath-alerts.md", False), ("fastpath-deploy.md", True)])
def test_the_runbooks_query_finds_the_second_regions_lines(tmp_path: Path, runbook: str, good: bool) -> None:
    ((command, *words),) = _runs(tmp_path, runbook, "fastpath cell check: ")
    asked = _arguments(words, options="--project --freshness --limit --format --order")
    logging, read, query = asked.rest
    assert (command, logging, read, asked.project) == ("gcloud", "logging", "read", ["quill-cloud-proxy"])
    assert [re.sub(r"\s*([(),])\s*", r"\1", form.strip()) for form in asked.format] in SHOWN
    lines = {True: "fastpath cell check: ok=true took_ms=9", False: "fastpath cell check: ok=false took_ms=9 what={}"}
    for zone in ZONES:
        assert matches(query, _journal_entry(lines[good], zone=zone))
        assert not matches(query, _journal_entry(lines[not good], zone=zone))
    for zone in "abcf":
        assert not matches(query, _journal_entry(lines[good], zone=f"us-central1-{zone}"))
    assert not matches(query, _journal_entry(lines[good], unit="fastpath.service"))


def test_the_new_cells_gate_asks_monitoring_for_a_point_since_the_apply(tmp_path: Path) -> None:
    """An absence policy watches a series only once it has seen a point of it, so
    a line in the journal doesn't say that it would page."""
    ((command, *words),) = _runs(tmp_path, "fastpath-deploy.md", "fastpath_cell_check_ok")
    call = _arguments(words, "-s|--silent -S|--show-error -f|--fail -G|--get", "-H|--header --data-urlencode --url")
    # A GET, whose data are its query: without -G, curl posts them.
    assert command == "curl" and call.get
    assert [*call.url, *call.rest] == ["https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries"]
    (header,) = call.header
    assert re.fullmatch(r"(?i:authorization):[ \t]*Bearer a-token[ \t]*", header)
    asked = [word.split("=", 1) for word in call.data_urlencode]
    read: dict[str, Callable[[str], Any]] = {
        "filter": _clauses, "interval.startTime": _instant, "interval.endTime": _instant,
    }
    # The points that the policy itself looks at.
    policy = Infra().of("google_monitoring_alert_policy.fastpath_cell_check_absent")
    (condition,) = policy.blocks("conditions")
    (absent,) = condition.blocks("condition_absent")
    assert sorted((name, read.get(name, str)(value)) for name, value in asked) == [
        ("filter", _clauses(absent.get("filter"))),
        ("interval.endTime", _instant(NOW)),
        ("interval.startTime", _instant(APPLIED)),
        ("view", "HEADERS"),
    ]


def _instant(text: str) -> tuple[datetime, Fraction]:
    """A time as Monitoring takes it (RFC 3339, to the nanosecond): its second, and
    the part of one."""
    form = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d{1,9})?(Z|[+-][01]\d:[0-5]\d|[+-]2[0-3]:[0-5]\d)", text)
    assert form, text
    return datetime.fromisoformat(form[1] + form[3]), Fraction(f"0{form[2] or ''}")


def _clauses(monitoring_filter: str) -> set[str]:
    return {re.sub(r"\s*=\s*", "=", part.strip()) for part in re.split(r"\s+AND\s+", monitoring_filter)}
