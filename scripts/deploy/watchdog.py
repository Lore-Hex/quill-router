#!/usr/bin/env python3
"""Per-region post-deploy watchdog.

Polls https://trustedrouter.com/status.json every minute and decides,
per `target_region`, whether to roll that region back. Writes the list
of regions-to-rollback to `$GITHUB_OUTPUT` (key `rollback_regions`,
comma-separated) so the workflow's rollback step can target only the
failing regions.

Per-region status, `--slo-class router_core` (the control-plane canary):
only probes that pass through the control plane count: authorize, settle
and fallback. The synthetic monitor sends them to https://trustedrouter.com,
and each is attributed to the control-plane region whose Cloud Run serves the
path it hit (its `target_url`, whose host must be one the load balancer
serves), following the load balancer's routes:
  * `/v1/internal/gateway/authorize` goes to the multi-region control
    backend, which serves a monitor from its own region: `monitor_region`.
  * `/v1/internal/gateway/settle`, `/heartbeat` and `/refund` go to the
    terminal backend, whose only NEG is in us-central1: so every monitor's
    settle is us-central1's evidence. The route and hosts are read from the
    live URL map (`gcloud compute url-maps describe`), falling back with a
    warning to infra/; if the two disagree, settle is inconclusive.
Freshness decides what a row is evidence of. A fresh row (effective status
equals what it recorded, no older than CURRENT_SAMPLE_TTL_SECONDS) is
attributed by route as above. A row the status page reports `down` because
its probe went silent past its limit is evidence against the monitor's own
region only: each monitor ingests its samples through its own region's
control plane (TR_SYNTHETIC_INGEST_URL on the load balancer), so a broken
control plane there silences it; it is never credited to the region serving
settle. A late row in between (degraded) is not evidence and, as before,
never blocks. A settle row counts only while the same monitor's authorize row
is fresh and up: when a monitor's authorize fails it writes no settle, and
its last settle row must not be blamed on the region serving settle. A sample that depends on two stages served by different
regions counts for neither. A check that names a `target_region` is
attributed to it.
The enclave-only probes (`tls_health`, `attestation_nonce`) never call the
control plane, so for this verdict they are inconclusive, never failing: a
gateway drain must not roll back a control-plane release, and must not blind
its baseline. Nor is the published `router_core` SLO aggregate used, because
it blends those enclave probes in. A region with no attributable probe reads
`unknown`, which does not block (as before) but is announced with a warning
annotation. The synthetic monitors sample every three minutes and this
script does not require a sample to be newer than a traffic shift, so a
short watch can read a sample from before the shift.

`--slo-class control_plane` keeps the original reading: the SLO class's
`current_by_region`, falling back per missing region to `current.checks[]`.

Logic:
  - Poll once per minute for `--duration-min` minutes (default 10).
  - For each region, track a consecutive-down counter.
  - When ANY region reads "down" for `--rollback-after` consecutive
    minutes (default 3), that region is added to the rollback set,
    its counter resets, and the watchdog continues monitoring the
    other regions.
  - Exit 1 if at least one region is in the rollback set, else 0.

Why "down" and "trust_degraded" (not "degraded"): synthetics naturally
flap during a rolling update, so plain degraded is normal churn. But
trust_degraded means the attestation no longer verifies — for an
attested gateway that is the product being broken, not churn, so it
counts toward rollback exactly like down.

Why per-region: a deploy can break us-central1 but leave
europe-west4 healthy (e.g., bad regional secret rotation). Rolling
back globally over a single-region failure is overkill.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple

# This script also runs directly from a checkout during deploys.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from trusted_router.enclave_regions import ENCLAVE_REGIONS  # noqa: E402

# Worst-of: the per-region effective_status is the worst over its checks.
# `unknown` is treated as severity 0 for ranking but reported separately
# so the operator can tell "no signal" apart from "all healthy."
# trust_degraded ranks with down, not with degraded. For an ATTESTED
# gateway, "cannot prove what code is running" is the product failing —
# a deploy that ships an enclave whose attestation no longer verifies
# must roll back. Previously it folded into "degraded", and rollback
# fires only on "down", so an attestation regression could never
# trigger one.
SEVERITY = {"up": 0, "degraded": 1, "trust_degraded": 2, "down": 2}
# Statuses that count toward the consecutive-failure rollback counter.
ROLLBACK_STATUSES = frozenset({"down", "trust_degraded"})
# Keep the legacy payload fallback scoped just like the SLO-aware path.
# This script runs with stdlib Python in CI, without application dependencies.
SLO_PROBES = {
    "router_core": frozenset(
        {
            "tls_health",
            "attestation_nonce",
            "gateway_authorize",
            "gateway_settle",
            "gateway_authorize_settle",
            "provider_fallback",
        }
    ),
    "control_plane": frozenset({"control_plane_health"}),
}
# router_core probes that never reach the control plane: the enclave answers
# /health and /attestation itself. Inconclusive for a control-plane verdict.
GATEWAY_ONLY_PROBES = frozenset({"tls_health", "attestation_nonce"})
# router_core probes that pass through the control plane being canaried.
CONTROL_PLANE_ROUTER_CORE_PROBES = SLO_PROBES["router_core"] - GATEWAY_ONLY_PROBES
CONTROL_PLANE_TARGET = "control-plane"
REPO_ROOT = Path(__file__).resolve().parents[2]
TERMINAL_BACKEND_TF = REPO_ROOT / "infra" / "control_terminal_backend.tf"
# The terminal paths the load balancer sends to that backend (with or without
# the /v1 prefix); tests pin this list to infra/control_lb_url_map.tf.
TERMINAL_PATHS = ("/internal/gateway/settle", "/internal/gateway/heartbeat", "/internal/gateway/refund")
SETTLE_PATH = TERMINAL_PATHS[0]
HEARTBEAT_PATH = TERMINAL_PATHS[1]
_EDGE_WEIGHT_LOCALS = {
    SETTLE_PATH: "fastpath_edge_settle_weight",
    HEARTBEAT_PATH: "fastpath_edge_heartbeat_weight",
}
AUTHORIZE_PATH = "/internal/gateway/authorize"
# Stages a sample depends on when its target_url does not say.
DEFAULT_STAGES = {
    "gateway_authorize": frozenset({"authorize"}),
    "gateway_settle": frozenset({"settle"}),
    "gateway_authorize_settle": frozenset({"authorize", "settle"}),
    "provider_fallback": frozenset({"authorize", "settle"}),
}
UNREADABLE = "unreadable"
URL_MAP_NAME = "trusted-router-control-map"
SURFACE_MATCHER = "trusted-router-service-surfaces"
CONTROL_LB_URL_MAP_TF = REPO_ROOT / "infra" / "control_lb_url_map.tf"
FASTPATH_EDGE_BACKEND_TF = REPO_ROOT / "infra" / "fastpath_edge_backend.tf"
FASTPATH_TF = REPO_ROOT / "infra" / "fastpath.tf"
# status.py: two monitor cadences (180 s) plus a minute.
CURRENT_SAMPLE_TTL_SECONDS = 2 * 180 + 60
_warned_unknown: set[str] = set()
_routes_cache: list[Routes] = []


class Routes(NamedTuple):
    """Where the load balancer sends the control-plane probe paths."""

    terminal: str | None  # region serving /v1/internal/gateway/settle (and plain refund paths); None = monitor's region
    hosts: frozenset[str]  # hosts whose requests follow these routes
    unversioned_settle: str | None  # region serving unversioned /internal/gateway/settle; None = monitor's region
    unversioned_heartbeat: str | None = None  # region serving unversioned /internal/gateway/heartbeat; None = monitor's region
    versioned_heartbeat: str | None = None  # region serving /v1/internal/gateway/heartbeat; None = monitor's region


def terraform_lb_hosts(path: Path = CONTROL_LB_URL_MAP_TF) -> frozenset[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    match = re.search(r"hosts\s*=\s*\[([^\]]*)\]\s*path_matcher\s*=\s*\"" + SURFACE_MATCHER + "\"", text)
    return frozenset(re.findall(r'"([a-z0-9.-]+)"', match[1])) if match else frozenset()


def _backend_group_region(group: str) -> str | None:
    region = re.search(r"/regions/([a-z0-9-]+)/", group)
    if region:
        return region.group(1)
    zone = re.search(r"/zones/([a-z0-9-]+)-[a-z]/", group)
    if zone:
        return zone.group(1)
    return None


def _backend_regions(backend: Any) -> set[str] | None:
    if not isinstance(backend, dict):
        return None
    entries = backend.get("backends", [])
    if not isinstance(entries, list) or not entries:
        return None
    regions: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        region = _backend_group_region(str(entry.get("group") or ""))
        if region is None:
            return None
        regions.add(region)
    return regions


def live_routes(run: Any = subprocess.run, project: str | None = None) -> Routes:
    """Read the terminal route and its hosts from the live URL map."""
    project = project or os.environ.get("PROJECT_ID") or "quill-cloud-proxy"

    def describe(*args: str) -> dict:
        result = run(["gcloud", "compute", *args, "--global", f"--project={project}", "--format=json"],
                     capture_output=True, text=True, timeout=60, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"gcloud compute {args[0]} describe failed: {result.stderr.strip()[:200]}")
        return json.loads(result.stdout)

    backend_cache: dict[str, set[str] | None] = {}

    def describe_regions(link: str) -> set[str] | None:
        name = link.rsplit("/", 1)[-1]
        if name not in backend_cache:
            try:
                backend_cache[name] = _backend_regions(describe("backend-services", "describe", name))
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                # Keep the already read URL map so one backend failure only
                # makes rules referencing that backend unreadable.
                backend_cache[name] = None
        return backend_cache[name]

    def rule_region(rule: dict[str, Any]) -> str | None:
        service = rule.get("service")
        action = rule.get("routeAction")
        if service and action is not None:
            return UNREADABLE
        if service:
            regions = describe_regions(str(service))
            if regions is None:
                return UNREADABLE
            # A multi-region plain backend serves each monitor from its own region.
            return next(iter(regions)) if len(regions) == 1 else None
        if isinstance(action, dict):
            weighted = action.get("weightedBackendServices")
            if not isinstance(weighted, list) or not weighted:
                return UNREADABLE
            total_weight = 0
            split_regions: set[str] = set()
            for entry in weighted:
                if not isinstance(entry, dict):
                    return UNREADABLE
                link = entry.get("backendService")
                weight = entry.get("weight")
                if not isinstance(link, str) or not link or type(weight) is not int or weight < 0:
                    return UNREADABLE
                total_weight += weight
                if weight == 0:
                    continue
                regions = describe_regions(link)
                if regions is None or len(regions) != 1:
                    return UNREADABLE
                split_regions.update(regions)
            if total_weight <= 0 or len(split_regions) != 1:
                return UNREADABLE
            return next(iter(split_regions))
        return UNREADABLE

    url_map = describe("url-maps", "describe", URL_MAP_NAME)
    matcher = next(m for m in url_map["pathMatchers"] if m["name"] == SURFACE_MATCHER)
    hosts = frozenset(h for rule in url_map.get("hostRules", []) if rule.get("pathMatcher") == SURFACE_MATCHER
                      for h in rule.get("hosts", []))
    path_rules = matcher.get("pathRules", [])
    v1_rules = [r for r in path_rules if f"/v1{SETTLE_PATH}" in r.get("paths", [])]
    if len(v1_rules) > 1:
        v1_region: str | None = UNREADABLE
    elif not v1_rules:
        v1_region = None
    else:
        try:
            v1_region = rule_region(v1_rules[0])
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            v1_region = UNREADABLE

    def path_rule_region(path: str) -> str | None:
        rules = [r for r in path_rules if path in r.get("paths", [])]
        if len(rules) > 1:
            return UNREADABLE
        if not rules:
            return None
        if len(v1_rules) == 1 and rules[0] is v1_rules[0]:
            return v1_region
        try:
            return rule_region(rules[0])
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            # A failure or timeout describing another path's backend must not
            # hide failures or disagreements on the versioned
            # /v1/internal/gateway/settle probe route.
            return UNREADABLE

    return Routes(
        v1_region,
        hosts,
        path_rule_region(SETTLE_PATH),
        path_rule_region(HEARTBEAT_PATH),
        path_rule_region(f"/v1{HEARTBEAT_PATH}"),
    )


def load_routes(run: Any = subprocess.run) -> Routes:
    """Live URL map, cross-checked against infra/; cached for the process."""
    if _routes_cache:
        return _routes_cache[0]
    tf_terminal, tf_unv_settle, tf_unv_heartbeat, tf_v1_heartbeat = _terraform_terminal_regions(
        TERMINAL_BACKEND_TF, CONTROL_LB_URL_MAP_TF, FASTPATH_EDGE_BACKEND_TF, FASTPATH_TF,
    )
    tf_hosts = terraform_lb_hosts(CONTROL_LB_URL_MAP_TF)
    if os.environ.get("TR_WATCHDOG_LIVE_ROUTES") == "0":
        routes = Routes(tf_terminal, tf_hosts, tf_unv_settle, tf_unv_heartbeat, tf_v1_heartbeat)
    else:
        try:
            live = live_routes(run)
        except Exception as exc:  # noqa: BLE001 - any failure falls back to the reviewed Terraform
            print(f"::warning::watchdog: live URL map unreadable ({type(exc).__name__}: {exc}); "
                  "using the routes in infra/", flush=True)
            routes = Routes(tf_terminal, tf_hosts, tf_unv_settle, tf_unv_heartbeat, tf_v1_heartbeat)
        else:
            def check_live(label: str, live_val: str | None, tf_val: str | None) -> str | None:
                if live_val == UNREADABLE:
                    print(f"::warning::watchdog: the live URL map {label} route is unreadable; "
                          f"{label} evidence is inconclusive", flush=True)
                    return UNREADABLE
                if tf_val != UNREADABLE and tf_val != live_val:
                    print(f"::warning::watchdog: the live URL map serves {label} from {live_val} but infra/ says "
                          f"{tf_val}; {label} evidence is inconclusive until they agree", flush=True)
                    return UNREADABLE
                return live_val

            routes = Routes(
                check_live("settle", live.terminal, tf_terminal),
                live.hosts,
                check_live("unversioned settle", live.unversioned_settle, tf_unv_settle),
                check_live("unversioned heartbeat", live.unversioned_heartbeat, tf_unv_heartbeat),
                check_live("versioned heartbeat", live.versioned_heartbeat, tf_v1_heartbeat),
            )
    _routes_cache.append(routes)
    return routes


def _strip_tf_comments(text: str) -> str:
    return re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)


def _edge_backend_region(
    edge_backend_path: Path = FASTPATH_EDGE_BACKEND_TF,
    fastpath_path: Path = FASTPATH_TF,
    *,
    weight_local: str = "fastpath_edge_settle_weight",
) -> str | None:
    """The single region of fastpath_edge's zonal instance groups, or UNREADABLE."""
    try:
        edge_text = _strip_tf_comments(edge_backend_path.read_text(encoding="utf-8"))
        fastpath_text = _strip_tf_comments(fastpath_path.read_text(encoding="utf-8"))
    except OSError:
        return UNREADABLE
    weights = re.findall(rf"^\s*{re.escape(weight_local)}\s*=\s*(-?\d+)\s*$", edge_text, re.MULTILINE)
    if len(weights) != 1 or not 0 <= int(weights[0]) <= 100:
        return UNREADABLE
    if "for_each = google_compute_instance.fastpath_node" not in edge_text:
        return UNREADABLE
    node_block = re.search(
        r'^resource\s+"google_compute_instance"\s+"fastpath_node"\s*\{\n(.*?)^\}',
        fastpath_text,
        re.MULTILINE | re.DOTALL,
    )
    if node_block is None:
        return UNREADABLE
    raw_zones = re.findall(r'\bzone\s*=\s*"([^"]+)"', node_block.group(1))
    if not raw_zones:
        return UNREADABLE
    regions: set[str] = set()
    for zone in raw_zones:
        match = re.fullmatch(r"([a-z0-9-]+)-[a-z]", zone)
        if not match:
            return UNREADABLE
        regions.add(match.group(1))
    return regions.pop() if len(regions) == 1 else UNREADABLE


def _tf_terminal_block_region(
    block: str,
    c1_region: str,
    edge_backend_path: Path,
    fastpath_path: Path,
    *,
    weight_local: str | None = None,
) -> str | None:
    if "for_each = local.terminal_c1_route_enabled ? [1] : []" not in block:
        return UNREADABLE
    has_service = re.search(r"\bservice\s*=", block) is not None
    has_action = re.search(r"\broute_action\s*\{", block) is not None
    if has_service and not has_action:
        services = re.findall(r"\bservice\s*=\s*([^\n]+)", block)
        if [s.strip() for s in services] == ["google_compute_backend_service.control_terminal_c1.id"]:
            return c1_region
        return UNREADABLE
    if has_action and not has_service and weight_local is not None:
        weighted = re.findall(
            r"weighted_backend_services\s*\{\s*backend_service\s*=\s*([^\n]+?)\s*weight\s*=\s*([^\n]+?)\s*\}",
            block,
        )
        expected = {
            ("google_compute_backend_service.control_terminal_c1.id", f"100 - local.{weight_local}"),
            ("google_compute_backend_service.fastpath_edge.id", f"local.{weight_local}"),
        }
        if len(weighted) != 2 or {(b.strip(), w.strip()) for b, w in weighted} != expected:
            return UNREADABLE
        edge_region = _edge_backend_region(edge_backend_path, fastpath_path, weight_local=weight_local)
        if edge_region == UNREADABLE or edge_region != c1_region:
            return UNREADABLE
        return c1_region
    return UNREADABLE


def _terraform_terminal_regions(
    path: Path = TERMINAL_BACKEND_TF,
    url_map_path: Path = CONTROL_LB_URL_MAP_TF,
    edge_backend_path: Path = FASTPATH_EDGE_BACKEND_TF,
    fastpath_path: Path = FASTPATH_TF,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return (versioned settle, unversioned settle, unversioned heartbeat,
    versioned heartbeat) regions from infra/."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return UNREADABLE, UNREADABLE, UNREADABLE, UNREADABLE
    enabled = re.findall(r"^\s*terminal_c1_route_enabled\s*=\s*(true|false)\s*$", text, re.MULTILINE)
    regions = set(re.findall(r"/regions/([a-z0-9-]+)/networkEndpointGroups/", text))
    if len(enabled) != 1 or len(regions) != 1:
        return UNREADABLE, UNREADABLE, UNREADABLE, UNREADABLE
    if enabled[0] == "false":
        return None, None, None, None
    c1_region = regions.pop()
    try:
        url_map_text = _strip_tf_comments(url_map_path.read_text(encoding="utf-8"))
    except OSError:
        return UNREADABLE, UNREADABLE, UNREADABLE, UNREADABLE
    matcher_match = re.search(r'name\s*=\s*"' + re.escape(SURFACE_MATCHER) + r'"', url_map_text)
    if matcher_match is None:
        return UNREADABLE, UNREADABLE, UNREADABLE, UNREADABLE
    matcher = url_map_text[matcher_match.end():].split("\n  }\n", 1)[0]
    blocks = re.findall(r'^    (?:dynamic "path_rule"|path_rule) \{\n(.*?)^    \}', matcher, re.MULTILINE | re.DOTALL)
    v1_blocks = [b for b in blocks if f'"/v1{SETTLE_PATH}"' in b]
    v1_region = (
        _tf_terminal_block_region(v1_blocks[0], c1_region, edge_backend_path, fastpath_path)
        if len(v1_blocks) == 1
        else UNREADABLE
    )
    v1_hb_blocks = [b for b in blocks if f'"/v1{HEARTBEAT_PATH}"' in b]
    if not v1_hb_blocks:
        v1_hb_region: str | None = None
    elif len(v1_hb_blocks) > 1:
        v1_hb_region = UNREADABLE
    elif len(v1_blocks) == 1 and v1_hb_blocks[0] == v1_blocks[0]:
        v1_hb_region = v1_region
    else:
        v1_hb_region = _tf_terminal_block_region(
            v1_hb_blocks[0], c1_region, edge_backend_path, fastpath_path,
        )

    def tf_unversioned_region(target_path: str) -> str | None:
        found = [b for b in blocks if f'"{target_path}"' in b]
        if len(found) != 1:
            return UNREADABLE
        if len(v1_blocks) == 1 and found[0] == v1_blocks[0]:
            return v1_region
        return _tf_terminal_block_region(
            found[0],
            c1_region,
            edge_backend_path,
            fastpath_path,
            weight_local=_EDGE_WEIGHT_LOCALS[target_path],
        )

    return v1_region, tf_unversioned_region(SETTLE_PATH), tf_unversioned_region(HEARTBEAT_PATH), v1_hb_region


def terminal_route_region(
    path: Path = TERMINAL_BACKEND_TF,
    url_map_path: Path = CONTROL_LB_URL_MAP_TF,
    edge_backend_path: Path = FASTPATH_EDGE_BACKEND_TF,
    fastpath_path: Path = FASTPATH_TF,
) -> str | None:
    """us-central1 when the versioned terminal route is on, None when off,
    UNREADABLE when its own Terraform rule cannot be read."""
    return _terraform_terminal_regions(path, url_map_path, edge_backend_path, fastpath_path)[0]


def unversioned_settle_route_region(
    path: Path = TERMINAL_BACKEND_TF,
    url_map_path: Path = CONTROL_LB_URL_MAP_TF,
    edge_backend_path: Path = FASTPATH_EDGE_BACKEND_TF,
    fastpath_path: Path = FASTPATH_TF,
) -> str | None:
    """us-central1 when unversioned /internal/gateway/settle is on (plain or
    split between control_terminal_c1 and fastpath_edge), None when off,
    UNREADABLE when its Terraform or edge split cannot be read."""
    return _terraform_terminal_regions(path, url_map_path, edge_backend_path, fastpath_path)[1]


def unversioned_heartbeat_route_region(
    path: Path = TERMINAL_BACKEND_TF,
    url_map_path: Path = CONTROL_LB_URL_MAP_TF,
    edge_backend_path: Path = FASTPATH_EDGE_BACKEND_TF,
    fastpath_path: Path = FASTPATH_TF,
) -> str | None:
    """us-central1 when unversioned /internal/gateway/heartbeat is on (plain or
    split between control_terminal_c1 and fastpath_edge), None when off,
    UNREADABLE when its Terraform or edge split cannot be read."""
    return _terraform_terminal_regions(path, url_map_path, edge_backend_path, fastpath_path)[2]


def versioned_heartbeat_route_region(
    path: Path = TERMINAL_BACKEND_TF,
    url_map_path: Path = CONTROL_LB_URL_MAP_TF,
    edge_backend_path: Path = FASTPATH_EDGE_BACKEND_TF,
    fastpath_path: Path = FASTPATH_TF,
) -> str | None:
    """us-central1 when /v1/internal/gateway/heartbeat is routed to
    control_terminal_c1, None when it falls through to the regional backend,
    UNREADABLE when its own Terraform rule cannot be read."""
    return _terraform_terminal_regions(path, url_map_path, edge_backend_path, fastpath_path)[3]


def normalize_watchdog_status(status: object) -> str:
    text = str(status or "").lower()
    if text == "up":
        return "up"
    if text == "down":
        return "down"
    if text == "trust_degraded":
        return "trust_degraded"
    if text in {"degraded", "routing_degraded"}:
        return "degraded"
    return "unknown"


def fetch_per_region(
    url: str,
    regions: Iterable[str],
    timeout: int = 10,
    *,
    slo_class: str = "router_core",
) -> dict[str, str]:
    """Return {region: 'up'|'degraded'|'down'|'unknown'} for each requested region.

    A region maps to `unknown` when status.json had no checks targeting
    it. That distinguishes "monitor blackout" (status fetch ok, region
    has no recent probes) from a real "up" reading.
    """
    regions = tuple(regions)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - deploy script uses operator-provided HTTPS status URL.
            payload = json.load(response)
        data = payload.get("data", {})
        slo_region_status = (
            data.get("slo_classes", {}).get(slo_class, {}).get("current_by_region", {})
        )
        checks = data.get("current", {}).get("checks", []) or []
    except Exception as exc:
        print(f"  watchdog: status fetch error: {exc}", flush=True)
        # Fetch error -> unknown for every region (doesn't increment
        # the down counter; deploys aren't the suspect for an LB blip).
        return {region: "unknown" for region in regions}

    if slo_class == "router_core":
        return control_plane_per_region(checks, regions, load_routes())

    out: dict[str, str] = {}
    if isinstance(slo_region_status, dict):
        for region in regions:
            row = slo_region_status.get(region)
            if isinstance(row, dict):
                out[region] = normalize_watchdog_status(row.get("status"))

    # Keep the worst STATUS, not the worst severity int. down and
    # trust_degraded share severity 2, so ranking by int and mapping back
    # collapses trust_degraded into down — and the caller needs the
    # distinction to report WHY it rolled back (an attestation regression
    # reads very differently from an unreachable region).
    worst: dict[str, str] = {}
    for check in checks:
        if not isinstance(check, dict) or check.get("probe_type") not in SLO_PROBES.get(
            slo_class, ()
        ):
            continue
        target = (check or {}).get("target_region")
        status = normalize_watchdog_status(
            (check or {}).get("effective_status") or (check or {}).get("status")
        )
        if not target or not status:
            continue
        if target not in regions:
            continue
        sev = SEVERITY.get(status)
        if sev is None:
            continue
        if sev > SEVERITY.get(worst.get(target, ""), -1):
            worst[target] = status
    return {region: out.get(region, worst.get(region, "unknown")) for region in regions}


def sample_stages(check: dict) -> frozenset[str]:
    """Which control-plane stages a sample's status depends on."""
    raw_path = urllib.parse.urlsplit(str(check.get("target_url") or "")).path
    if raw_path == SETTLE_PATH:
        # Unversioned /internal/gateway/settle follows its weighted split rule.
        return frozenset({"unversioned_settle"})
    if raw_path == HEARTBEAT_PATH:
        # Unversioned /internal/gateway/heartbeat follows its weighted split rule.
        return frozenset({"unversioned_heartbeat"})
    if raw_path == f"/v1{HEARTBEAT_PATH}":
        # Versioned /v1/internal/gateway/heartbeat follows its own path rule.
        return frozenset({"versioned_heartbeat"})
    path = raw_path.removeprefix("/v1")
    if path in TERMINAL_PATHS:
        # /v1/internal/gateway/settle and refunds follow the plain terminal
        # rule. A settle sample is written only after its authorize succeeded,
        # so its status is the terminal call's.
        return frozenset({"settle"})
    if path == AUTHORIZE_PATH:
        return frozenset({"authorize"})
    return DEFAULT_STAGES.get(str(check.get("probe_type")), frozenset())


def fresh(check: dict) -> bool:
    """A sample the monitor wrote recently, not one the status page has aged."""
    recorded = normalize_watchdog_status(check.get("status"))
    effective = normalize_watchdog_status(check.get("effective_status") or check.get("status"))
    age = check.get("age_seconds")
    young = age is None or (isinstance(age, (int, float)) and age <= CURRENT_SAMPLE_TTL_SECONDS)
    return recorded == effective and young


def control_plane_region(check: dict, routes: Routes, authorize_up: set[str] | None = None) -> str | None:
    """The control-plane region that served a check, or None if unattributable.

    `authorize_up` holds the monitors whose authorize row is fresh and up; a
    settle-stage sample from any other monitor is not attributed.
    """
    target_region = check.get("target_region")
    if target_region:
        return str(target_region)
    monitor = check.get("monitor_region")
    if check.get("target") != CONTROL_PLANE_TARGET or not monitor:
        return None
    if urllib.parse.urlsplit(str(check.get("target_url") or "")).hostname not in routes.hosts:
        return None
    stages = sample_stages(check)
    if (
        stages & {"settle", "unversioned_settle", "unversioned_heartbeat", "versioned_heartbeat"}
        and authorize_up is not None
        and monitor not in authorize_up
    ):
        return None
    served = set()
    for stage in stages:
        if stage == "settle":
            if routes.terminal == UNREADABLE:
                return None
            served.add(routes.terminal or str(monitor))
        elif stage == "unversioned_settle":
            if routes.unversioned_settle == UNREADABLE:
                return None
            served.add(routes.unversioned_settle or str(monitor))
        elif stage == "unversioned_heartbeat":
            if routes.unversioned_heartbeat == UNREADABLE:
                return None
            served.add(routes.unversioned_heartbeat or str(monitor))
        elif stage == "versioned_heartbeat":
            if routes.versioned_heartbeat == UNREADABLE:
                return None
            served.add(routes.versioned_heartbeat or str(monitor))
        else:
            served.add(str(monitor))
    # A sample that crossed two regions cannot be blamed on either.
    return served.pop() if len(served) == 1 else None


def control_plane_per_region(checks: Iterable[object], regions: Iterable[str], routes: Routes) -> dict[str, str]:
    """Worst fresh control-plane probe status per region; enclave-only probes never count."""
    regions = tuple(regions)
    rows = [check for check in checks if isinstance(check, dict)]
    authorize_up = {
        str(check["monitor_region"]) for check in rows
        if check.get("probe_type") == "gateway_authorize" and check.get("target") == CONTROL_PLANE_TARGET
        and check.get("monitor_region") and fresh(check)
        and normalize_watchdog_status(check.get("status")) == "up"
    }
    worst: dict[str, str] = {}
    inconclusive: dict[str, set[str]] = {}
    stale = 0
    for check in rows:
        probe_type = check.get("probe_type")
        if probe_type in GATEWAY_ONLY_PROBES:
            region = check.get("target_region")
            if region in regions:
                inconclusive.setdefault(str(region), set()).add(str(probe_type))
            continue
        if probe_type not in CONTROL_PLANE_ROUTER_CORE_PROBES:
            continue
        status = normalize_watchdog_status(check.get("effective_status") or check.get("status"))
        if not fresh(check):
            if status != "down":
                # Late (older than the TTL, under the silent limit): not
                # evidence, and non-blocking as it always was.
                stale += 1
                continue
            # Silent past the status page's limit while other probes report.
            # Each monitor ingests its samples through its own region's
            # control plane, so a broken control plane there silences it:
            # that is evidence against the monitor's own region only, never
            # the region serving its settle route.
            region = check.get("target_region") or (
                check.get("monitor_region") if check.get("target") == CONTROL_PLANE_TARGET else None)
        else:
            region = control_plane_region(check, routes, authorize_up)
        if region not in regions or status == "unknown":
            continue
        if SEVERITY[status] > SEVERITY.get(worst.get(region, ""), -1):
            worst[region] = status
    if stale:
        print(f"  watchdog: {stale} stale control-plane row(s) not counted (dead or late monitor)", flush=True)
    if routes.terminal == UNREADABLE and "terminal" not in _warned_unknown:
        _warned_unknown.add("terminal")
        print("::warning::watchdog: the terminal route is unknown; settle evidence is inconclusive", flush=True)
    if routes.unversioned_settle == UNREADABLE and "unversioned_settle" not in _warned_unknown:
        _warned_unknown.add("unversioned_settle")
        print("::warning::watchdog: the unversioned settle route is unknown; unversioned settle evidence is inconclusive", flush=True)
    if routes.unversioned_heartbeat == UNREADABLE and "unversioned_heartbeat" not in _warned_unknown:
        _warned_unknown.add("unversioned_heartbeat")
        print("::warning::watchdog: the unversioned heartbeat route is unknown; unversioned heartbeat evidence is inconclusive", flush=True)
    if routes.versioned_heartbeat == UNREADABLE and "versioned_heartbeat" not in _warned_unknown:
        _warned_unknown.add("versioned_heartbeat")
        print("::warning::watchdog: the versioned heartbeat route is unknown; versioned heartbeat evidence is inconclusive", flush=True)
    for region in regions:
        if region in inconclusive:
            print(f"  watchdog: {region}: {', '.join(sorted(inconclusive[region]))} are enclave-only; "
                  "not counted for a control-plane verdict", flush=True)
        if region not in worst and region not in _warned_unknown:
            _warned_unknown.add(region)
            print(f"::warning::watchdog: {region}: no control-plane probe is attributable to this region; "
                  "its canary verdict is unknown and does not block", flush=True)
    return {region: worst.get(region, "unknown") for region in regions}


def write_output(key: str, value: str) -> None:
    """Append a key=value line to $GITHUB_OUTPUT if defined.

    Falls back to stdout marker line for local runs.
    """
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")
    else:
        print(f"::output::{key}={value}", flush=True)


def wait_for_start_gate(path: str, timeout_sec: int) -> None:
    """Wait until the traffic-shift caller releases the polling window.

    Baseline grace and capture happen before this wait, so callers can overlap
    that fixed startup cost with a Cloud Run traffic update. The minute loop
    remains behind the gate, preserving the complete configured watch window
    after the traffic update has finished.
    """
    gate = Path(path)
    deadline = time.monotonic() + timeout_sec
    while not gate.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"watchdog start gate was not released within {timeout_sec}s: {gate}"
            )
        time.sleep(0.1)


def read_baseline(path: str, regions: Iterable[str]) -> dict[str, str]:
    """Read a baseline snapshot captured by an earlier watchdog process."""
    with Path(path).open(encoding="utf-8") as handle:
        document = json.load(handle)
    if not isinstance(document, dict):
        raise ValueError("baseline document must be an object")
    baseline: dict[str, str] = {}
    for region in regions:
        status = document.get(region, "unknown")
        normalized = normalize_watchdog_status(status)
        if normalized == "unknown" and status != "unknown":
            raise ValueError(f"invalid baseline status for {region}: {status!r}")
        baseline[region] = normalized
    return baseline


def write_baseline(path: str, baseline: dict[str, str]) -> None:
    """Atomically persist a baseline for a post-shift watchdog invocation."""
    destination = Path(path)
    temporary = destination.with_name(destination.name + f".tmp.{os.getpid()}")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(baseline, handle, separators=(",", ":"), sort_keys=True)
        handle.write("\n")
    temporary.replace(destination)


def wait_baseline_grace(seconds: int, start_ns: int | None) -> None:
    remaining = float(seconds)
    if start_ns is not None:
        now = time.monotonic_ns()
        if not 0 < start_ns <= now:
            raise ValueError("invalid local monotonic start for baseline grace")
        remaining -= (now - start_ns) / 1_000_000_000
        print(f"watchdog: pre-cutover baseline grace: {max(0.0, remaining):.2f}s remaining of {seconds}s", flush=True)
    if remaining > 0:
        time.sleep(remaining)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration-min", type=int, default=10)
    parser.add_argument("--rollback-after", type=int, default=3)
    parser.add_argument(
        "--regions",
        default=",".join(ENCLAVE_REGIONS),
        help="Comma-separated list of target regions to monitor.",
    )
    parser.add_argument(
        "--status-url",
        default="https://trustedrouter.com/status.json",
    )
    parser.add_argument(
        "--slo-class",
        default="router_core",
        choices=("router_core", "control_plane"),
        help="SLO class to evaluate for rollback. Default: router_core.",
    )
    parser.add_argument(
        "--baseline-grace-sec",
        type=int,
        default=30,
        help=(
            "Wait this long before the first poll, then capture a "
            "baseline of regions that are ALREADY 'down' before the "
            "deploy is the suspect. Pre-existing flap (e.g. a flaky "
            "upstream provider that's broken globally) is held "
            "constant: a region whose status was 'down' in the "
            "baseline doesn't accrue 'consecutive_down' counts. "
            "Only NEW downs (regions that flipped from up/degraded "
            "to down after the canary) count toward rollback. This "
            "lets us keep an aggressive --rollback-after of 1 (block "
            "any deploy-introduced regression) without false-positive "
            "rollbacks when the underlying probe is already failing."
        ),
    )
    parser.add_argument(
        "--skip-baseline",
        action="store_true",
        help=(
            "Hotfix flag: skip baseline and use raw 'down' counting. "
            "Used by the emergency-fix workflow path that must ship "
            "regardless of pre-existing badness."
        ),
    )
    parser.add_argument(
        "--start-gate-file",
        default="",
        help=(
            "Optional path that must exist before the minute polling window starts. "
            "Baseline grace/capture still runs immediately, allowing staged traffic "
            "updates to overlap the 30-second startup cost."
        ),
    )
    parser.add_argument(
        "--start-gate-timeout-sec",
        type=int,
        default=600,
        help="Maximum wait for --start-gate-file before failing closed.",
    )
    parser.add_argument(
        "--baseline-input",
        default="",
        help=(
            "Read a baseline captured before the traffic shift instead of paying "
            "the baseline grace in this process. Ignored with --skip-baseline."
        ),
    )
    parser.add_argument(
        "--baseline-output",
        default="",
        help=(
            "Atomically write the captured baseline for a later watchdog process. "
            "Use --duration-min 0 for a baseline-only invocation."
        ),
    )
    parser.add_argument(
        "--baseline-grace-start-ns", type=int,
        help="Same-host monotonic timestamp after the 50%% shift, for the pre-cutover baseline only.",
    )
    args = parser.parse_args()
    if args.baseline_grace_start_ns is not None and (
        args.duration_min != 0 or not args.baseline_output or args.skip_baseline or args.start_gate_file
    ):
        parser.error("--baseline-grace-start-ns requires a standalone pre-cutover baseline capture")
    if args.baseline_input and args.baseline_output:
        parser.error("--baseline-input and --baseline-output are mutually exclusive")

    regions = [r.strip() for r in args.regions.split(",") if r.strip()]
    consecutive_down = {region: 0 for region in regions}
    rollback_set: set[str] = set()

    # Baseline: the set of regions that were ALREADY 'down' before the
    # deploy. The canary watchdog is interested in whether the new
    # revision INTRODUCED a regression — not whether some unrelated
    # upstream is currently broken. Regions in the baseline-down set
    # are excluded from rollback accounting unless their status
    # transitions further (today: still treat as down — but we won't
    # blame the deploy for them).
    baseline_down: set[str] = set()
    if not args.skip_baseline:
        if args.baseline_input:
            try:
                baseline_snapshot = read_baseline(args.baseline_input, regions)
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
                print(f"watchdog: invalid baseline input: {exc}", file=sys.stderr)
                write_output("rollback_regions", ",".join(sorted(regions)))
                return 1
        else:
            wait_baseline_grace(args.baseline_grace_sec, args.baseline_grace_start_ns)
            baseline_snapshot = fetch_per_region(
                args.status_url,
                regions,
                slo_class=args.slo_class,
            )
        baseline_down = {r for r, s in baseline_snapshot.items() if s == "down"}
        if baseline_down:
            print(
                f"watchdog: baseline 'down' regions (not blamed on deploy): "
                f"{sorted(baseline_down)}",
                flush=True,
            )
    else:
        baseline_snapshot = {region: "unknown" for region in regions}

    if args.baseline_output:
        try:
            write_baseline(args.baseline_output, baseline_snapshot)
        except OSError as exc:
            print(f"watchdog: could not write baseline output: {exc}", file=sys.stderr)
            write_output("rollback_regions", ",".join(sorted(regions)))
            return 1

    if args.start_gate_file:
        if args.start_gate_timeout_sec <= 0:
            parser.error("--start-gate-timeout-sec must be positive")
        print(
            "watchdog: baseline ready; waiting for traffic shift to complete",
            flush=True,
        )
        try:
            wait_for_start_gate(args.start_gate_file, args.start_gate_timeout_sec)
        except TimeoutError as exc:
            print(f"watchdog: {exc}", file=sys.stderr, flush=True)
            write_output("rollback_regions", ",".join(sorted(regions)))
            return 1

    print(
        f"watchdog: polling {args.status_url} every 60s for {args.duration_min} min; "
        f"per-region {args.slo_class} rollback if 'down' for {args.rollback_after} consecutive minutes "
        f"AND not already 'down' before the deploy; regions={regions}",
        flush=True,
    )
    for minute in range(1, args.duration_min + 1):
        time.sleep(60)
        per_region = fetch_per_region(args.status_url, regions, slo_class=args.slo_class)
        line = f"  minute {minute}:"
        for region in regions:
            status = per_region.get(region, "unknown")
            if region in rollback_set:
                line += f"  {region}=ROLLED_BACK"
                continue
            # Only count "down" as deploy-caused if the region was
            # healthy in the baseline. If it was already down, the
            # deploy isn't the suspect; leave the counter at 0 so
            # we don't roll back over a pre-existing condition.
            if status in ROLLBACK_STATUSES and region not in baseline_down:
                consecutive_down[region] += 1
            else:
                consecutive_down[region] = 0
            tag = f"{status}({consecutive_down[region]})"
            if region in baseline_down:
                tag += "[baseline]"
            line += f"  {region}={tag}"
            if consecutive_down[region] >= args.rollback_after:
                rollback_set.add(region)
                print(
                    f"  watchdog: ROLLBACK {region} — 'down' for {consecutive_down[region]} consecutive minutes "
                    f"(was {'down' if region in baseline_down else 'healthy'} pre-deploy)",
                    flush=True,
                )
        print(line, flush=True)
        # If every region is rolled back, no point continuing the watch.
        if rollback_set == set(regions):
            break

    rollback_list = ",".join(sorted(rollback_set))
    write_output("rollback_regions", rollback_list)
    if rollback_set:
        print(f"watchdog: rolling back regions: {rollback_list}", flush=True)
        return 1
    print("watchdog: deploy healthy across all regions", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
