"""The second region's minute cell check (docs/design/fast-admission-regions.md,
section 6): metadata by region, startup script unit generation and cleanup
(parsed as systemd reads unit files), log-based metric filter evaluation,
absence alert policy gating, and runbook queries."""

from __future__ import annotations

import hashlib
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.terraform_eval import Infra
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
PROTECTION_KEYS = (
    "DynamicUser",
    "CapabilityBoundingSet",
    "PrivateDevices",
    "ProtectControlGroups",
    "ProtectKernelModules",
    "ProtectKernelTunables",
)
# Systemd keys that couple one unit's failures or startup to another unit.
COUPLING_KEYS = ("Requires", "BindsTo", "PartOf", "Conflicts", "Before", "Upholds", "OnFailure")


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
    the same parsed structure.
    """
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        i += 1
        if not stripped or stripped[0] in ("#", ";"):
            continue
        # Join trailing-backslash continuations (skipping comment lines inside
        # a continuation, as systemd does).
        buf = raw
        while buf.endswith("\\") and not buf.endswith("\\\\"):
            buf = buf[:-1] + " "
            while i < len(lines):
                nxt = lines[i]
                i += 1
                if nxt.strip().startswith(("#", ";")):
                    continue
                buf += nxt.lstrip()
                break
        line = buf.strip()
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1].strip()
            assert name, f"empty section header: {line!r}"
            current = sections.setdefault(name, {})
            continue
        assert current is not None, f"assignment outside section: {line!r}"
        assert "=" in line, f"not a key=value line: {line!r}"
        key, value = line.split("=", 1)
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def parse_exec_argv(exec_start: str) -> tuple[str, dict[str, str | bool], list[str]]:
    """Split an ExecStart command line into (binary, flags, positionals),
    accepting Go flag spellings (-f v, -f=v, --f v, --f=v) in any order."""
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
                assert val in ("true", "false"), f"bad bool value {val!r}"
                flags[name] = val == "true"
            else:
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


class FakeNodeHost:
    """Runs the rendered startup script from attribute parsing through unit
    installation inside an isolated root directory using real bash."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.fs = tmp / "fs"
        self.opt = self.fs / "opt" / "fastpath"
        self.systemd = self.fs / "etc" / "systemd" / "system"
        self.systemd.mkdir(parents=True)
        self.bucket = tmp / "bucket"
        self.gcloud_log = tmp / "gcloud.log"
        self.systemctl_log = tmp / "systemctl.log"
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

    def preinstall_marker(self) -> dict[str, bytes]:
        self.opt.mkdir(parents=True, exist_ok=True)
        before = {"fastpath": b"earlier-fastpath\n", "release": b"earlier-release\n"}
        for name, data in before.items():
            (self.opt / name).write_bytes(data)
        (self.systemd / "fastpath.service").write_text("[Unit]\nDescription=earlier\n", encoding="utf-8")
        return before

    def run(
        self,
        script: str,
        metadata: dict[str, str],
        address: str,
    ) -> subprocess.CompletedProcess[str]:
        self._run_count += 1
        meta_dir = self.tmp / f"meta_{self._run_count}"
        meta_dir.mkdir()
        for key, value in metadata.items():
            (meta_dir / key).write_text(value, encoding="utf-8")
        self.gcloud_log.write_text("", encoding="utf-8")
        self.systemctl_log.write_text("", encoding="utf-8")

        body = script[script.index('edge_upstream="$(attribute '):]
        # Redirect filesystem writes into self.fs while keeping ExecStart paths
        # pointing at /opt/fastpath/... as systemd will read them.
        redirected = re.sub(r"(?<!ExecStart=)/opt/fastpath", str(self.opt), body)
        redirected = redirected.replace("/etc/systemd/system", str(self.systemd))

        standins = (
            'attribute() { if [ -e "$NODE/$1" ]; then cat "$NODE/$1"; fi; }\n'
            "systemd-cat() { cat >&2; }\n"
            "gcloud() {\n"
            '  [ "$1 $2" = "storage cp" ] || return 2\n'
            '  printf "%s\\n" "$3" >> "$GCLOUD_LOG"\n'
            '  local obj="$BUCKET_DIR/${3#gs://}"\n'
            '  [ -f "$obj" ] || { echo "missing $3" >&2; return 1; }\n'
            '  cp "$obj" "$4"\n'
            "}\n"
            "systemctl() {\n"
            '  printf "%s\\n" "$*" >> "$SYSTEMCTL_LOG"\n'
            '  case "$1" in\n'
            "    stop|disable)\n"
            '      [ -f "$SYSTEMD_DIR/$2" ] || return 5\n'
            "      ;;\n"
            "  esac\n"
            "  return 0\n"
            "}\n"
            f'address="{address}:8080"\n'
            'release="$(attribute fastpath-release)"\n'
        )
        bash = shutil.which("bash")
        assert bash
        return subprocess.run(  # noqa: S603 - bash on the repository's own script
            [bash, "-c", "set -euo pipefail\n" + standins + redirected],
            capture_output=True,
            text=True,
            check=False,
            env={
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "NODE": str(meta_dir),
                "BUCKET_DIR": str(self.bucket),
                "GCLOUD_LOG": str(self.gcloud_log),
                "SYSTEMCTL_LOG": str(self.systemctl_log),
                "SYSTEMD_DIR": str(self.systemd),
                "TMPDIR": str(self.tmp),
            },
        )

    def systemctl_calls(self) -> list[str]:
        return [line for line in self.systemctl_log.read_text(encoding="utf-8").splitlines() if line]

    def gcloud_calls(self) -> list[str]:
        return [line for line in self.gcloud_log.read_text(encoding="utf-8").splitlines() if line]


def _second_region_node(infra: Infra | None = None, name: str = "east") -> tuple[str, dict[str, str], str]:
    inf = infra or _fleet()
    node = inf.of(NODE)[name]
    script = node.get("metadata_startup_script")
    bucket = next(iter(set(re.findall(r"gs://([a-z0-9-]+)/", script))))
    return script, dict(node.get("metadata")), bucket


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


# --- Startup script: unit generation, validation and cleanup -----------------


def test_startup_script_writes_check_units_when_set(tmp_path: Path) -> None:
    script, meta, bucket = _second_region_node()
    host = FakeNodeHost(tmp_path)
    _, pins = host.seed_release(bucket, _release_files(with_loadgen=True))
    meta.update(pins)

    ran = host.run(script, meta, ADDRESS["east"])
    assert (ran.returncode, ran.stderr) == (0, ""), ran.stderr

    main_unit = parse_systemd_unit((host.systemd / "fastpath.service").read_text(encoding="utf-8"))
    check_service = parse_systemd_unit((host.systemd / "fastpath-check.service").read_text(encoding="utf-8"))
    check_timer = parse_systemd_unit((host.systemd / "fastpath-check.timer").read_text(encoding="utf-8"))

    # fastpath-check.service: oneshot, 60s start timeout, main unit's user and
    # protection settings, and no coupling that could stop, restart or slow
    # fastpath.service.
    svc = check_service["Service"]
    assert svc["Type"] == ["oneshot"]
    assert svc["TimeoutStartSec"] == ["60"]
    assert "Restart" not in svc
    for key in PROTECTION_KEYS:
        assert svc[key] == main_unit["Service"][key], key
    for key in COUPLING_KEYS:
        assert key not in check_service.get("Unit", {}), key
    assert "fastpath-check" not in (host.systemd / "fastpath.service").read_text(encoding="utf-8")

    (exec_start,) = svc["ExecStart"]
    binary, flags, positionals = parse_exec_argv(exec_start)
    assert binary == "/opt/fastpath/loadgen"
    assert positionals == []
    assert flags == {
        "check": True,
        "front": f"http://{ADDRESS['east']}:8080",
        "edge": f"http://{ADDRESS['east']}:8081",
        "workspace": SYNTHETIC_WORKSPACE,
    }

    # fastpath-check.timer: every minute with systemd randomized delay, firing
    # fastpath-check.service (singleton oneshot prevents overlapping runs).
    timer = check_timer["Timer"]
    assert timer["OnCalendar"] in (["*-*-* *:*:00"], ["minutely"])
    assert timer["Unit"] == ["fastpath-check.service"]
    assert timer.get("Persistent", ["no"]) in (["no"], ["false"])
    (delay,) = timer["RandomizedDelaySec"]
    delay_m = re.fullmatch(r"(\d+)s?", delay)
    assert delay_m and 1 <= int(delay_m.group(1)) < 60
    assert timer.get("FixedRandomDelay") in (["yes"], ["true"])
    assert check_timer["Install"]["WantedBy"] == ["timers.target"]

    # Timer enabled after daemon-reload; service itself is never started
    # synchronously so a failing check cannot fail startup.
    calls = host.systemctl_calls()
    assert "enable --now fastpath" in calls
    assert "enable --now fastpath-check.timer" in calls
    assert calls.index("enable --now fastpath") < calls.index("enable --now fastpath-check.timer")
    assert all(not c.startswith("start fastpath-check.service") for c in calls)
    assert all("enable --now fastpath-check.service" != c for c in calls)


@pytest.mark.parametrize("absent_mode", ["omitted", "empty"])
def test_startup_script_writes_no_check_units_when_unset(tmp_path: Path, absent_mode: str) -> None:
    script, meta, bucket = _second_region_node()
    if absent_mode == "omitted":
        meta.pop("fastpath-cell-check", None)
    else:
        meta["fastpath-cell-check"] = ""
    host = FakeNodeHost(tmp_path)
    _, pins = host.seed_release(bucket, _release_files(with_loadgen=True))
    meta.update(pins)

    ran = host.run(script, meta, ADDRESS["east"])
    assert (ran.returncode, ran.stderr) == (0, ""), ran.stderr
    assert (host.systemd / "fastpath.service").exists()
    assert not (host.systemd / "fastpath-check.service").exists()
    assert not (host.systemd / "fastpath-check.timer").exists()
    assert not any("enable --now fastpath-check.timer" in c for c in host.systemctl_calls())


def test_startup_script_cleans_up_earlier_timer_when_unset_on_second_start(tmp_path: Path) -> None:
    script, meta, bucket = _second_region_node()
    host = FakeNodeHost(tmp_path)
    _, pins = host.seed_release(bucket, _release_files(with_loadgen=True))
    meta.update(pins)

    first = host.run(script, meta, ADDRESS["east"])
    assert first.returncode == 0, first.stderr
    assert (host.systemd / "fastpath-check.service").exists()
    assert (host.systemd / "fastpath-check.timer").exists()

    second_meta = {k: v for k, v in meta.items() if k != "fastpath-cell-check"}
    second = host.run(script, second_meta, ADDRESS["east"])
    assert (second.returncode, second.stderr) == (0, ""), second.stderr
    assert (host.systemd / "fastpath.service").exists()
    assert not (host.systemd / "fastpath-check.service").exists()
    assert not (host.systemd / "fastpath-check.timer").exists()

    calls = host.systemctl_calls()
    assert "stop fastpath-check.timer" in calls
    assert "disable fastpath-check.timer" in calls
    assert calls[-1] == "daemon-reload"
    assert not any("enable --now fastpath-check.timer" in c for c in calls)


@pytest.mark.parametrize("bad_uuid", [
    SYNTHETIC_WORKSPACE.upper(),
    "8B682b96-d8ef-4631-b0ee-bbf41816f1f8",
    "8b682b96-D8ef-4631-b0ee-bbf41816f1f8",
    "8b682b96-d8ef-4631-B0ee-bbf41816f1f8",
    "8b682b96-d8ef-4631-b0ee-bbf41816f1fF",
    "8b682b96-d8ef-4631-b0ee-bbf41816f1fG",
    "8b682b96-d8ef-4631-b0ee-bbf41816f1fg",
    "8b682b96d8ef4631b0eebbf41816f1f8",
    "8b682b96-d8ef-4631-b0ee-bbf41816f1f",
    "8b682b96-d8ef-4631-b0ee-bbf41816f1f80",
    " " + SYNTHETIC_WORKSPACE,
    SYNTHETIC_WORKSPACE + " ",
    SYNTHETIC_WORKSPACE + " -front http://evil",
    "true",
    "not-a-uuid",
    # Two-line values must never slip past a line-anchored regex.
    SYNTHETIC_WORKSPACE + "\n-front http://evil",
    "bad\n" + SYNTHETIC_WORKSPACE,
    SYNTHETIC_WORKSPACE + "\n" + SYNTHETIC_WORKSPACE,
    SYNTHETIC_WORKSPACE + "\n ",
])
def test_startup_script_refuses_bad_uuid_or_two_lines_before_install(
    tmp_path: Path, bad_uuid: str,
) -> None:
    script, meta, bucket = _second_region_node()
    host = FakeNodeHost(tmp_path)
    _, pins = host.seed_release(bucket, _release_files(with_loadgen=True))
    before = host.preinstall_marker()
    meta.update(pins)
    meta["fastpath-cell-check"] = bad_uuid

    ran = host.run(script, meta, ADDRESS["east"])
    assert ran.returncode == 1, (bad_uuid, ran.stdout, ran.stderr)
    assert "fastpath-cell-check is a lower-case UUID" in ran.stderr
    assert host.gcloud_calls() == []
    assert host.systemctl_calls() == []
    assert {p.name: p.read_bytes() for p in host.opt.iterdir() if p.is_file()} == before
    assert not (host.systemd / "fastpath-check.service").exists()
    assert not (host.systemd / "fastpath-check.timer").exists()


def test_startup_script_refuses_check_without_edge_before_install(tmp_path: Path) -> None:
    script, meta, bucket = _second_region_node()
    # Strip edge and edge-dependent snapshot/policy attributes so edge_flags is empty.
    for key in list(meta):
        if key.startswith("fastpath-edge-"):
            del meta[key]
    host = FakeNodeHost(tmp_path)
    _, pins = host.seed_release(bucket, _release_files(with_loadgen=True))
    before = host.preinstall_marker()
    meta.update(pins)

    ran = host.run(script, meta, ADDRESS["east"])
    assert ran.returncode == 1, (ran.stdout, ran.stderr)
    assert "fastpath-cell-check needs the edge" in ran.stderr
    assert host.gcloud_calls() == []
    assert host.systemctl_calls() == []
    assert {p.name: p.read_bytes() for p in host.opt.iterdir() if p.is_file()} == before
    assert not (host.systemd / "fastpath-check.service").exists()
    assert not (host.systemd / "fastpath-check.timer").exists()


def test_startup_script_warns_and_writes_no_timer_when_release_has_no_loadgen(tmp_path: Path) -> None:
    script, meta, bucket = _second_region_node()
    host = FakeNodeHost(tmp_path)

    # First install a release WITH loadgen so an earlier timer and /opt/fastpath/loadgen exist.
    _, pins_with = host.seed_release(bucket, _release_files(with_loadgen=True))
    first = host.run(script, {**meta, **pins_with}, ADDRESS["east"])
    assert first.returncode == 0, first.stderr
    assert (host.systemd / "fastpath-check.timer").exists()

    # Now start with a release whose SHA256SUMS omits loadgen.
    _, pins_without = host.seed_release(bucket, _release_files(with_loadgen=False))
    second = host.run(script, {**meta, **pins_without}, ADDRESS["east"])
    assert second.returncode == 0, second.stderr
    assert f"release {RELEASE} carries no loadgen; P1's tools are not installed" in second.stderr
    assert (host.systemd / "fastpath.service").exists()
    assert not (host.systemd / "fastpath-check.service").exists()
    assert not (host.systemd / "fastpath-check.timer").exists()
    calls = host.systemctl_calls()
    assert "enable --now fastpath" in calls
    assert "stop fastpath-check.timer" in calls
    assert "disable fastpath-check.timer" in calls
    assert not any("enable --now fastpath-check.timer" in c for c in calls)


def test_first_region_node_has_no_cell_check(tmp_path: Path) -> None:
    infra = _fleet()
    node = infra.of(NODE)["one"]
    meta = dict(node.get("metadata"))
    assert "fastpath-cell-check" not in meta
    script = node.get("metadata_startup_script")
    bucket = next(iter(set(re.findall(r"gs://([a-z0-9-]+)/", script))))

    host = FakeNodeHost(tmp_path)
    _, pins = host.seed_release(bucket, _release_files(with_loadgen=True))
    meta.update(pins)

    ran = host.run(script, meta, ADDRESS["one"])
    assert (ran.returncode, ran.stderr) == (0, ""), ran.stderr
    assert (host.systemd / "fastpath.service").exists()
    assert not (host.systemd / "fastpath-check.service").exists()
    assert not (host.systemd / "fastpath-check.timer").exists()
    assert not any("enable --now fastpath-check.timer" in c for c in host.systemctl_calls())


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


# --- Terraform evaluation via tests/terraform_eval.py ------------------------


def test_metadata_by_region_and_synthetic_workspace_match_fastpath_lists() -> None:
    # Today's fleet is all us-central1: no node carries fastpath-cell-check.
    today = Infra()
    for name, node in today.of(NODE).items():
        assert node.get("zone").startswith("us-central1-"), name
        assert "fastpath-cell-check" not in node.get("metadata"), name

    # A mixed fleet gives fastpath-cell-check to us-east4 alone.
    mixed = _fleet()
    for name, node in mixed.of(NODE).items():
        region = node.get("zone").rsplit("-", 1)[0]
        if region == "us-east4":
            assert node.get("metadata").get("fastpath-cell-check") == SYNTHETIC_WORKSPACE, name
        else:
            assert "fastpath-cell-check" not in node.get("metadata"), name

    # Cross-check with scripts/deploy/fastpath_lists.sh: the two are one.
    lists_sh = (ROOT / "scripts" / "deploy" / "fastpath_lists.sh").read_text(encoding="utf-8")
    assert today.local("fastpath_cell_check_workspace") == SYNTHETIC_WORKSPACE
    m_include = re.search(r'^TR_FASTPATH_ENABLER_INCLUDE="([^"]+)"$', lists_sh, re.M)
    m_exclude = re.search(r'^TR_FASTPATH_PILOT_EXCLUDE="([^"]+)"$', lists_sh, re.M)
    assert m_include and m_exclude
    include_ids = [item.strip() for item in m_include.group(1).split(",") if item.strip()]
    exclude_ids = [item.strip() for item in m_exclude.group(1).split(",") if item.strip()]
    assert SYNTHETIC_WORKSPACE in include_ids
    assert SYNTHETIC_WORKSPACE not in exclude_ids


def test_alert_policy_enabled_follows_second_region_nodes() -> None:
    policy_name = "google_monitoring_alert_policy.fastpath_cell_check_absent"

    # Today's nodes: all us-central1 -> policy is off.
    today = Infra()
    assert today.local("fastpath_second_region_has_nodes") is False
    assert today.of(policy_name).get("enabled") is False

    # Adding one second-region node to a made-up fleet turns the policy on.
    with_one_east = Infra(each={NODE: {
        "tr-fastpath-21": {"zone": "us-central1-a", "machine_type": "e2-standard-4", "cache_wait": "100ms"},
        "tr-fastpath-east-1": {"zone": "us-east4-b", "machine_type": "e2-standard-4", "cache_wait": "100ms"},
    }})
    assert with_one_east.local("fastpath_second_region_has_nodes") is True
    assert with_one_east.of(policy_name).get("enabled") is True

    # Only second-region nodes -> on; only first-region or empty -> off.
    only_east = Infra(each={NODE: {
        "east": {"zone": "us-east4-c", "machine_type": "e2-standard-4", "cache_wait": ""},
    }})
    assert only_east.of(policy_name).get("enabled") is True

    only_first = Infra(each={NODE: {
        "one": {"zone": "us-central1-b", "machine_type": "e2-standard-4", "cache_wait": ""},
    }})
    assert only_first.of(policy_name).get("enabled") is False

    empty = Infra(each={NODE: {}})
    assert empty.of(policy_name).get("enabled") is False


def test_metric_and_alert_policy_configuration() -> None:
    infra = Infra()
    metric = infra.of("google_logging_metric.fastpath_cell_check_ok")
    policy = infra.of("google_monitoring_alert_policy.fastpath_cell_check_absent")
    neighbour = infra.of("google_monitoring_alert_policy.fastpath_fleet_audit_absent")

    # Metric: counter delta INT64 labelled by nothing extra.
    assert metric.get("project") == infra.local("gcp_project_id")
    assert metric.get("name") == "fastpath_cell_check_ok"
    assert "label_extractors" not in metric.body.given
    assert "value_extractor" not in metric.body.given
    (desc,) = metric.blocks("metric_descriptor")
    assert desc.get("metric_kind") == "DELTA"
    assert desc.get("value_type") == "INT64"
    assert desc.get("unit") == "1"
    assert desc.blocks("labels") == []

    # Policy matches neighbour fastpath_fleet_audit_absent on channel, severity
    # and auto_close.
    assert policy.get("project") == neighbour.get("project")
    assert policy.get("combiner") == "OR"
    assert policy.get("severity") == neighbour.get("severity") == "ERROR"
    assert policy.get("notification_channels") == neighbour.get("notification_channels")
    assert policy.get("display_name").startswith("TR Fast path:")
    (strategy,) = policy.blocks("alert_strategy")
    (neighbour_strategy,) = neighbour.blocks("alert_strategy")
    assert strategy.get("auto_close") == neighbour_strategy.get("auto_close") == "1800s"

    # Condition: absence of passing check lines across all second-region nodes
    # for 15 minutes (900s), aligned at 60s and summed across nodes so a single
    # bad minute alerts nobody.
    (cond,) = policy.blocks("conditions")
    assert cond.blocks("condition_threshold") == []
    assert cond.blocks("condition_matched_log") == []
    (absent,) = cond.blocks("condition_absent")
    assert absent.get("duration") == "900s"
    (agg,) = absent.blocks("aggregations")
    assert agg.get("alignment_period") == "60s"
    assert agg.get("per_series_aligner") == "ALIGN_SUM"
    assert agg.get("cross_series_reducer") == "REDUCE_SUM"
    assert "group_by_fields" not in agg.body.given
    (trig,) = absent.blocks("trigger")
    assert trig.get("count") == 1

    clauses = {part.strip() for part in absent.get("filter").split(" AND ")}
    assert clauses == {
        'resource.type = "gce_instance"',
        'metric.type = "logging.googleapis.com/user/fastpath_cell_check_ok"',
        'resource.labels.zone = starts_with("us-east4-")',
    }

    (doc,) = policy.blocks("documentation")
    assert "docs/runbooks/fastpath-alerts.md" in doc.get("content")


# --- Log metric filter against made-up log entries ---------------------------


def test_metric_filter_matches_only_good_check_lines() -> None:
    metric_filter = Infra().of("google_logging_metric.fastpath_cell_check_ok").get("filter")

    # Good lines, including zero and longer took_ms values.
    assert matches(metric_filter, _journal_entry("fastpath cell check: ok=true took_ms=42"))
    assert matches(metric_filter, _journal_entry("fastpath cell check: ok=true took_ms=0"))
    assert matches(metric_filter, _journal_entry("fastpath cell check: ok=true took_ms=1234567890123"))

    # Bad line.
    assert not matches(
        metric_filter,
        _journal_entry('fastpath cell check: ok=false took_ms=42 what={"stream":{"ok":false,"outcome":"authorize_failed"}}'),
    )
    # Same words from another unit or missing unit.
    assert not matches(metric_filter, _journal_entry("fastpath cell check: ok=true took_ms=42", unit="fastpath.service"))
    assert not matches(metric_filter, _journal_entry("fastpath cell check: ok=true took_ms=42", unit="other.service"))
    assert not matches(metric_filter, _journal_entry("fastpath cell check: ok=true took_ms=42", unit=None))

    # Words that only contain it (not at start, no trailing space, extra suffix).
    assert not matches(metric_filter, _journal_entry("note: fastpath cell check: ok=true took_ms=42"))
    assert not matches(metric_filter, _journal_entry("2026/12/27 00:00:00 fastpath cell check: ok=true took_ms=42"))
    assert not matches(metric_filter, _journal_entry("fastpath cell check: ok=true2 took_ms=42"))
    assert not matches(metric_filter, _journal_entry("fastpath cell check: ok=true"))
    assert not matches(metric_filter, _journal_entry("fastpath cell check: ok=true\ttook_ms=42"))
    assert not matches(metric_filter, _journal_entry("line1\nfastpath cell check: ok=true took_ms=42"))

    # Wrong log or wrong field casing.
    assert not matches(
        metric_filter,
        _journal_entry("fastpath cell check: ok=true took_ms=42", log_name=PROJECT_LOGS + "syslog"),
    )
    assert not matches(
        metric_filter,
        _journal_entry("fastpath cell check: ok=true took_ms=42", payload_field="message"),
    )


def test_no_logging_exclusion_or_ops_agent_filter_drops_cell_check_lines() -> None:
    good = _journal_entry("fastpath cell check: ok=true took_ms=17")
    bad = _journal_entry('fastpath cell check: ok=false took_ms=17 what={"edge":{"ok":false,"outcome":"bad_status","status":503}}')
    for name in EXCLUSIONS:
        flt = _filter(name)
        assert not matches_either_way(flt, good), name
        assert not matches_either_way(flt, bad), name

    # The Ops Agent's own exclude_logs rule must not drop fastpath-check.service lines.
    startup = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    (agent_rule,) = re.findall(r"match_any:\n\s+- '([^']+)'", startup)
    for entry in (good, bad):
        raw = {
            **entry,
            "jsonPayload": {**entry["jsonPayload"], "_SYSTEMD_UNIT": "fastpath-check.service"},
        }
        assert not matches(agent_rule, raw)


# --- Runbook and design doc checks ------------------------------------------


def test_runbook_queries_and_docs() -> None:
    alerts_md = (ROOT / "docs" / "runbooks" / "fastpath-alerts.md").read_text(encoding="utf-8")
    deploy_md = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    design_md = (ROOT / "docs" / "design" / "fast-admission-regions.md").read_text(encoding="utf-8")

    # Alerts runbook section and its ok=false query.
    assert "## The second region's cell check" in alerts_md
    section = alerts_md.split("## The second region's cell check", 1)[1].split("\n## ", 1)[0]
    section_text = " ".join(section.split())
    assert "TR Fast path: second region cell check silent" in section_text
    assert "No customer traffic is affected while no balancer leads to `us-east4`" in section_text
    for part in ("`stream`", "`refund`", "`edge`"):
        assert part in section_text
    (alerts_query,) = re.findall(r"gcloud logging read '([^']+)'", section)
    assert 'labels.unit="fastpath-check.service"' in alerts_query
    assert "us-east4-" in alerts_query
    assert matches(alerts_query, _journal_entry('fastpath cell check: ok=false took_ms=9 what={}', zone="us-east4-b"))
    assert matches(alerts_query, _journal_entry('fastpath cell check: ok=false took_ms=9 what={}', zone="us-east4-c"))
    assert not matches(alerts_query, _journal_entry("fastpath cell check: ok=true took_ms=9", zone="us-east4-b"))
    assert not matches(alerts_query, _journal_entry('fastpath cell check: ok=false took_ms=9 what={}', zone="us-central1-a"))
    assert not matches(
        alerts_query,
        _journal_entry('fastpath cell check: ok=false took_ms=9 what={}', unit="fastpath.service", zone="us-east4-b"),
    )

    # Deploy runbook section and its ok=true query.
    assert "## The second region's check" in deploy_md
    deploy_sec = deploy_md.split("## The second region's check", 1)[1].split("\n## ", 1)[0]
    deploy_text = " ".join(deploy_sec.split())
    assert "-check" in deploy_text
    (deploy_query,) = re.findall(r"gcloud logging read '([^']+)'", deploy_sec)
    assert matches(deploy_query, _journal_entry("fastpath cell check: ok=true took_ms=9", zone="us-east4-b"))
    assert not matches(deploy_query, _journal_entry('fastpath cell check: ok=false took_ms=9 what={}', zone="us-east4-b"))
    assert not matches(deploy_query, _journal_entry("fastpath cell check: ok=true took_ms=9", zone="us-central1-a"))
    assert not matches(
        deploy_query,
        _journal_entry("fastpath cell check: ok=true took_ms=9", unit="fastpath.service", zone="us-east4-b"),
    )

    # Design doc section 6 and step 8 of section 9.
    sec6 = " ".join(design_md.split("## 6. How the second cell is known to work", 1)[1].split("\n## ", 1)[0].split())
    assert "loadgen -check" in sec6
    assert "holds no token" in sec6
    assert "step 11" in sec6
    sec9 = design_md.split("## 9. The steps", 1)[1].split("\n## ", 1)[0]
    assert "| 8 |" in sec9 and "-check" in sec9
