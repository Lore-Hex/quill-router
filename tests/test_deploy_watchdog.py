from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_watchdog() -> Any:
    path = Path(__file__).resolve().parents[1] / "scripts" / "deploy" / "watchdog.py"
    spec = importlib.util.spec_from_file_location("trusted_router_deploy_watchdog", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResponse(io.BytesIO):
    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


@pytest.mark.parametrize(("start", "expected"), [
    (None, [30.0]), (95_000_000_000, [25.0]), (40_000_000_000, []),
])
def test_final_baseline_credits_only_elapsed_settling_time(monkeypatch, start, expected) -> None:
    watchdog = _load_watchdog()
    sleeps: list[float] = []
    monkeypatch.setattr(watchdog.time, "monotonic_ns", lambda: 100_000_000_000)
    monkeypatch.setattr(watchdog.time, "sleep", sleeps.append)
    watchdog.wait_baseline_grace(30, start)
    assert sleeps == expected
    with pytest.raises(ValueError):
        watchdog.wait_baseline_grace(30, 101_000_000_000)


PROBE_PATHS = {"gateway_authorize": "authorize", "gateway_settle": "settle",
               "provider_fallback": "settle", "gateway_authorize_settle": "authorize-settle"}


def _cp(status: str, monitor: str = "us-central1", probe: str = "gateway_authorize", **extra: Any) -> dict:
    """A fresh control-plane check exactly as status.json publishes it (no target_region)."""
    return {"probe_type": probe, "target": "control-plane", "target_region": None,
            "target_url": f"https://trustedrouter.com/v1/internal/gateway/{PROBE_PATHS.get(probe, 'other')}",
            "monitor_region": monitor, "status": status, "effective_status": status, "age_seconds": 40, **extra}


def _routes(
    watchdog: Any,
    terminal: Any = "us-central1",
    unversioned_settle: Any = ...,
    unversioned_heartbeat: Any = ...,
    versioned_heartbeat: Any = ...,
) -> Any:
    unv_settle = terminal if unversioned_settle is ... else unversioned_settle
    unv_heartbeat = terminal if unversioned_heartbeat is ... else unversioned_heartbeat
    v1_heartbeat = terminal if versioned_heartbeat is ... else versioned_heartbeat
    return watchdog.Routes(terminal, watchdog.terraform_lb_hosts(), unv_settle, unv_heartbeat, v1_heartbeat)


@pytest.fixture(autouse=True)
def _routes_from_terraform(monkeypatch) -> None:
    # Unit tests never call gcloud; live URL map reading has its own tests.
    monkeypatch.setenv("TR_WATCHDOG_LIVE_ROUTES", "0")


def _gw(status: str, region: str = "us-central1", probe: str = "tls_health", target: str | None = None) -> dict:
    """An enclave-only check (canonical or regional target)."""
    return {"probe_type": probe, "target": target or region, "target_region": region,
            "monitor_region": "us-central1", "status": status, "effective_status": status}


def _serve(monkeypatch, watchdog: Any, *payloads: dict) -> list[str]:
    queue = list(payloads)
    urls: list[str] = []

    def fake_urlopen(url: str, timeout: int) -> _FakeResponse:
        urls.append(url)
        payload = queue.pop(0) if len(queue) > 1 else queue[0]
        return _FakeResponse(json.dumps(payload).encode())

    monkeypatch.setattr(watchdog.urllib.request, "urlopen", fake_urlopen)
    return urls


def test_control_plane_slo_class_still_prefers_its_published_region_status(monkeypatch) -> None:
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, {"data": {
        "slo_classes": {"control_plane": {"current_by_region": {
            "us-central1": {"status": "up"}, "europe-west4": {"status": "down"}}}},
        # Fallback shape says the opposite; the SLO shape should win.
        "current": {"checks": [
            {"target_region": "us-central1", "probe_type": "control_plane_health", "effective_status": "down"},
            {"target_region": "europe-west4", "probe_type": "control_plane_health", "effective_status": "up"},
        ]},
    }})
    assert watchdog.fetch_per_region(
        "https://trustedrouter.com/status.json", ["us-central1", "europe-west4"], slo_class="control_plane",
    ) == {"us-central1": "up", "europe-west4": "down"}


def test_router_core_ignores_the_blended_slo_aggregate(monkeypatch) -> None:
    # The published router_core aggregate mixes enclave-only probes in, so it
    # cannot speak for the control plane; only control-plane checks do.
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, {"data": {
        "slo_classes": {"router_core": {"current_by_region": {
            "us-central1": {"status": "down"}, "europe-west4": {"status": "up"}}}},
        "current": {"checks": [_cp("up", "us-central1"), _cp("down", "europe-west4")]},
    }})
    assert watchdog.fetch_per_region(
        "https://trustedrouter.com/status.json", ["us-central1", "europe-west4"],
    ) == {"us-central1": "up", "europe-west4": "down"}


def test_control_plane_checks_are_attributed_to_their_monitor_region_and_normalized(monkeypatch) -> None:
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, {"data": {"current": {"checks": [
        _cp("routing_degraded", "us-central1", "provider_fallback"),
        _cp("up", "us-central1"),
        _cp("up", "europe-west4"),
    ]}}})
    assert watchdog.fetch_per_region(
        "https://trustedrouter.com/status.json", ["us-central1", "europe-west4"],
    ) == {"us-central1": "degraded", "europe-west4": "up"}


@pytest.mark.parametrize("regional_status", ["up", "down", "trust_degraded", "degraded", "unknown"])
def test_an_explicit_target_region_attributes_a_control_plane_check(monkeypatch, regional_status) -> None:
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, {"data": {
        "slo_classes": {"router_core": {"current_by_region": {
            "global": {"status": "up"}, "us-central1": {"status": "up"}, "europe-west4": {"status": "unknown"}}}},
        "current": {"checks": [
            {"target_region": "us-east4", "probe_type": "gateway_settle", "status": regional_status},
            _cp("up", "us-central1"),
            _cp("up", "europe-west4"),
        ]},
    }})
    assert watchdog.fetch_per_region(
        "https://status.example", iter(["us-central1", "us-east4", "europe-west4", "southamerica-east1"]),
    ) == {
        "us-central1": "up",
        "us-east4": regional_status,
        "europe-west4": "up",
        # No control-plane probe reaches it: inconclusive, never green.
        "southamerica-east1": "unknown",
    }


def test_trust_degraded_is_preserved_not_folded_into_degraded(monkeypatch) -> None:
    """A probe that cannot prove what it talked to is BROKEN, not churn.

    trust_degraded used to normalize to "degraded", and rollback fires
    only on "down", so such a regression could ship and never trigger a
    rollback.
    """
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, {"data": {"current": {"checks": [
        {"target_region": "eu-west-3", "probe_type": "gateway_settle", "status": "trust_degraded",
         "effective_status": "trust_degraded"},
        _cp("up", "us-central1"),
    ]}}})
    assert watchdog.fetch_per_region(
        "https://aws.trustedrouter.com/status.json", ["eu-west-3", "us-central1"],
    ) == {"eu-west-3": "trust_degraded", "us-central1": "up"}


def test_rollback_statuses_cover_down_and_trust_degraded() -> None:
    watchdog = _load_watchdog()
    assert "down" in watchdog.ROLLBACK_STATUSES
    assert "trust_degraded" in watchdog.ROLLBACK_STATUSES
    # Plain degraded stays out: synthetics flap during a rolling update.
    assert "degraded" not in watchdog.ROLLBACK_STATUSES
    assert "up" not in watchdog.ROLLBACK_STATUSES
    assert "unknown" not in watchdog.ROLLBACK_STATUSES


@pytest.mark.parametrize(
    "slo_class,core_probe",
    [
        ("router_core", "gateway_authorize"),
        ("control_plane", "control_plane_health"),
    ],
)
@pytest.mark.parametrize(
    "other_probe",
    [
        "openai_sdk_pong",
        "responses_pong",
        "image_generation",
        "video_generation",
        "provider_benchmark",
        "",
        "future_probe",
    ],
)
@pytest.mark.parametrize("canonical_slo_present", [False, True])
def test_legacy_watchdog_does_not_blend_other_probes_into_release_health(
    monkeypatch,
    slo_class: str,
    core_probe: str,
    other_probe: str,
    canonical_slo_present: bool,
) -> None:
    watchdog = _load_watchdog()
    payload = {
        "data": {
            "current": {
                "checks": [
                    {"target_region": "us-central1", "probe_type": core_probe, "status": "up"},
                    {"target_region": "us-central1", "probe_type": other_probe, "status": "down"},
                    {"target_region": "europe-west4", "probe_type": other_probe, "status": "down"},
                ]
            }
        }
    }
    if canonical_slo_present:
        payload["data"]["slo_classes"] = {slo_class: {"current_by_region": {"global": {"status": "up"}}}}
    monkeypatch.setattr(
        watchdog.urllib.request,
        "urlopen",
        lambda *_a, **_k: _FakeResponse(json.dumps(payload).encode()),
    )
    assert watchdog.fetch_per_region(
        "https://status.example", ["us-central1", "europe-west4"], slo_class=slo_class
    ) == {
        "us-central1": "up",
        "europe-west4": "unknown",
    }


@pytest.mark.parametrize(
    "probe",
    ["gateway_authorize", "gateway_settle", "gateway_authorize_settle", "provider_fallback"],
)
@pytest.mark.parametrize("attribution", ["target_region", "monitor_region"])
@pytest.mark.parametrize("canonical_slo_present", [False, True])
def test_control_plane_failures_keep_blocking(monkeypatch, probe: str, attribution: str,
                                             canonical_slo_present: bool) -> None:
    watchdog = _load_watchdog()
    check = ({"target_region": "us-central1", "probe_type": probe, "status": "down"}
             if attribution == "target_region" else _cp("down", "us-central1", probe))
    checks = [check]
    if attribution == "monitor_region" and probe != "gateway_authorize":
        checks.append(_cp("up", "us-central1"))  # the same monitor's authorize is fresh and up
    payload: dict[str, Any] = {"data": {"current": {"checks": checks}}}
    if canonical_slo_present:
        payload["data"]["slo_classes"] = {"router_core": {"current_by_region": {"global": {"status": "up"}}}}
    _serve(monkeypatch, watchdog, payload)
    assert watchdog.fetch_per_region("https://status.example", ["us-central1"]) == {"us-central1": "down"}


@pytest.mark.parametrize("probe", ["tls_health", "attestation_nonce"])
@pytest.mark.parametrize("status", ["down", "trust_degraded"])
@pytest.mark.parametrize("target", ["canonical", "us-central1"])
def test_enclave_only_probes_are_inconclusive_for_the_control_plane(
        monkeypatch, capsys, probe: str, status: str, target: str) -> None:
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, {"data": {"current": {"checks": [_gw(status, "us-central1", probe, target)]}}})
    assert watchdog.fetch_per_region("https://status.example", ["us-central1"]) == {"us-central1": "unknown"}
    assert "enclave-only" in capsys.readouterr().out


def test_another_regions_control_plane_is_not_blamed_on_this_one(monkeypatch) -> None:
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, {"data": {"current": {"checks": [
        _cp("down", "europe-west4"), _cp("up", "us-central1"),
        # No monitor region: the serving control plane is unknown.
        {"probe_type": "gateway_settle", "target": "control-plane", "target_region": None, "status": "down"},
    ]}}})
    assert watchdog.fetch_per_region("https://status.example", ["us-central1"]) == {"us-central1": "up"}


# The live status.json shape on 2026-11-13 (one row per probe/target/monitor).
LIVE_CHECKS = [
    *[_gw("up", region, probe, target)
      for probe in ("tls_health", "attestation_nonce")
      for region, target in (("us-central1", "canonical"), ("us-central1", "us-central1"),
                             ("europe-west4", "europe-west4"), ("us-east4", "us-east4"), ("us-west1", "us-west1"))],
    *[_cp("up", monitor, probe)
      for probe in ("gateway_authorize", "gateway_settle", "provider_fallback")
      for monitor in ("us-central1", "europe-west4")],
    *[{"probe_type": pong, "target": region, "target_region": region, "monitor_region": "us-central1", "status": "up"}
      for pong in ("openai_sdk_pong", "responses_pong")
      for region in ("us-central1", "europe-west4", "us-east4", "us-west1")],
]


def test_live_shape_gives_control_plane_evidence_where_a_monitor_runs(monkeypatch) -> None:
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, {"data": {
        "slo_classes": {"router_core": {"current_by_region": {"global": {"status": "up"}, "us-central1": {"status": "up"}}}},
        "current": {"checks": LIVE_CHECKS}}})
    assert watchdog.fetch_per_region(
        "https://status.example", ["us-central1", "europe-west4", "us-east4", "southamerica-east1"],
    ) == {"us-central1": "up", "europe-west4": "up", "us-east4": "unknown", "southamerica-east1": "unknown"}


LIVE_FIXTURE = ROOT / "tests" / "fixtures" / "watchdog" / "status-2026-11-13.json"


def _live(**flips: str) -> dict:
    """The real status.json of 2026-11-13, with chosen probe@monitor rows set."""
    payload = json.loads(LIVE_FIXTURE.read_text())
    for check in payload["data"]["current"]["checks"]:
        status = flips.get(f"{check['probe_type']}@{check.get('monitor_region')}")
        if status:
            check["status"] = check["effective_status"] = status
    return payload


def test_live_settle_rows_are_served_by_us_central1_terminals(monkeypatch) -> None:
    watchdog = _load_watchdog()
    payload = _live()
    settle = [c for c in payload["data"]["current"]["checks"] if c["probe_type"] == "gateway_settle"]
    assert {c["monitor_region"] for c in settle} == {"us-central1", "europe-west4"}
    assert all(c["target_url"].endswith("/v1/internal/gateway/settle") for c in settle)
    for check in settle:
        assert watchdog.control_plane_region(check, _routes(watchdog, watchdog.terminal_route_region())) == "us-central1"
    authorize = [c for c in payload["data"]["current"]["checks"] if c["probe_type"] == "gateway_authorize"]
    assert {watchdog.control_plane_region(c, _routes(watchdog)) for c in authorize} == {"us-central1", "europe-west4"}


@pytest.mark.parametrize("flips", [
    {"gateway_settle@us-central1": "down", "gateway_settle@europe-west4": "down"},
    {"gateway_settle@europe-west4": "down"},
])
def test_live_shape_us_central1_settle_fault_rolls_back_us_central1_not_europe(
        monkeypatch, tmp_path: Path, flips: dict) -> None:
    # Review case: Europe's monitor settles through the us-central1 terminal
    # backend, so a settle fault there is us-central1's, never europe-west4's.
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, _live(), _live(**flips))
    monkeypatch.setattr(watchdog.time, "sleep", lambda _s: None)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--regions", "us-central1,europe-west4", "--duration-min", "3",
                                      "--rollback-after", "2", "--slo-class", "router_core", "--baseline-grace-sec", "0"])
    assert watchdog.main() == 1
    assert "rollback_regions=us-central1\n" in output.read_text()


def test_live_shape_europe_authorize_fault_rolls_back_europe(monkeypatch, tmp_path: Path) -> None:
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, _live(), _live(**{"gateway_authorize@europe-west4": "down"}))
    monkeypatch.setattr(watchdog.time, "sleep", lambda _s: None)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--regions", "us-central1,europe-west4", "--duration-min", "3",
                                      "--rollback-after", "2", "--slo-class", "router_core", "--baseline-grace-sec", "0"])
    assert watchdog.main() == 1
    assert "rollback_regions=europe-west4\n" in output.read_text()


def test_terminal_route_is_read_from_terraform_and_matches_the_url_map_and_probes() -> None:
    watchdog = _load_watchdog()
    assert watchdog.terminal_route_region() == "us-central1"
    url_map = re.sub(r"^\s*#.*$", "", (ROOT / "infra" / "control_lb_url_map.tf").read_text(), flags=re.MULTILINE)
    matcher = url_map.split('name            = "trusted-router-service-surfaces"', 1)[1].split("\n  }\n", 1)[0]
    blocks = re.findall(r'^    dynamic "path_rule" \{\n(.*?)^    \}', matcher, re.MULTILINE | re.DOTALL)
    assert len(blocks) == 2
    plain_block, settle_block = blocks
    for block in blocks:
        assert "for_each = local.terminal_c1_route_enabled ? [1] : []" in block
        # Authorize is not a terminal path: the probe's /v1 authorize falls to
        # the regional control backend.
        assert watchdog.AUTHORIZE_PATH not in block
    assert "service = google_compute_backend_service.control_terminal_c1.id" in plain_block
    assert '"/internal/gateway/settle"' not in plain_block
    assert '"/v1/internal/gateway/settle"' in plain_block
    for path in watchdog.TERMINAL_PATHS[1:]:
        assert f'"{path}"' in plain_block and f'"/v1{path}"' in plain_block
    assert 'paths = ["/internal/gateway/settle"]' in settle_block
    assert "google_compute_backend_service.control_terminal_c1.id" in settle_block
    assert "google_compute_backend_service.fastpath_edge.id" in settle_block
    probes = (ROOT / "src" / "trusted_router" / "synthetic" / "probes.py").read_text()
    assert 'f"{base}/v1/internal/gateway/authorize"' in probes
    assert 'f"{base}/v1/internal/gateway/settle"' in probes


@pytest.mark.parametrize("enabled,expected", [("true", "us-central1"), ("false", None)])
def test_terminal_route_flag_controls_settle_attribution(tmp_path: Path, enabled: str, expected) -> None:
    watchdog = _load_watchdog()
    tf = tmp_path / "control_terminal_backend.tf"
    source = (ROOT / "infra" / "control_terminal_backend.tf").read_text()
    tf.write_text(source.replace("terminal_c1_route_enabled = true", f"terminal_c1_route_enabled = {enabled}"))
    terminal = watchdog.terminal_route_region(tf)
    assert terminal == expected
    settle = _cp("down", "europe-west4", "gateway_settle")
    assert watchdog.control_plane_region(settle, _routes(watchdog, terminal)) == (expected or "europe-west4")


def test_unreadable_terminal_route_makes_settle_inconclusive(tmp_path: Path, capsys) -> None:
    watchdog = _load_watchdog()
    assert watchdog.terminal_route_region(tmp_path / "missing.tf") == watchdog.UNREADABLE
    checks = [_cp("down", "us-central1", "gateway_settle"), _cp("up", "us-central1")]
    assert watchdog.control_plane_region(checks[0], _routes(watchdog, watchdog.UNREADABLE)) is None
    assert watchdog.control_plane_region(checks[1], _routes(watchdog, watchdog.UNREADABLE)) == "us-central1"
    assert watchdog.control_plane_per_region(checks, ["us-central1"], _routes(watchdog, watchdog.UNREADABLE)) == {"us-central1": "up"}
    assert "settle evidence is inconclusive" in capsys.readouterr().out


@pytest.mark.parametrize("url,expected", [
    ("https://trustedrouter.com/v1/internal/gateway/authorize", "europe-west4"),
    ("https://trustedrouter.com/v1/internal/gateway/settle", "us-central1"),
    (None, None),
])
def test_fallback_is_attributed_by_the_stage_it_reports(url, expected) -> None:
    watchdog = _load_watchdog()
    check = _cp("routing_degraded", "europe-west4", "provider_fallback", target_url=url)
    assert watchdog.control_plane_region(check, _routes(watchdog)) == expected


def test_a_sample_crossing_two_regions_is_unattributable_unless_they_coincide() -> None:
    watchdog = _load_watchdog()
    assert watchdog.control_plane_region(_cp("down", "europe-west4", "gateway_authorize_settle"), _routes(watchdog)) is None
    assert watchdog.control_plane_region(_cp("down", "us-central1", "gateway_authorize_settle"), _routes(watchdog)) == "us-central1"


def test_explicit_target_region_beats_monitor_region() -> None:
    watchdog = _load_watchdog()
    check = _cp("down", "us-central1", "gateway_authorize")
    check["target_region"] = "us-east4"
    assert watchdog.control_plane_per_region([check], ["us-central1", "us-east4"], _routes(watchdog)) == {
        "us-central1": "unknown", "us-east4": "down"}


@pytest.mark.parametrize("order", ["unknown_first", "up_first"])
def test_an_unknown_check_never_hides_an_up_one(order: str) -> None:
    watchdog = _load_watchdog()
    checks = [_cp("no_signal", "us-central1"), _cp("up", "us-central1")]
    if order == "up_first":
        checks.reverse()
    assert watchdog.control_plane_per_region(checks, ["us-central1"], _routes(watchdog)) == {"us-central1": "up"}


@pytest.mark.parametrize("target", ["canonical", "us-central1", None, "rotation"])
def test_only_control_plane_targets_are_attributed_by_monitor(target) -> None:
    watchdog = _load_watchdog()
    check = _cp("down", "us-central1", "gateway_authorize")
    check["target"] = target
    assert watchdog.control_plane_per_region([check], ["us-central1"], _routes(watchdog)) == {"us-central1": "unknown"}


def test_unknown_regions_get_one_warning_annotation_each(capsys) -> None:
    watchdog = _load_watchdog()
    checks = [_cp("up", "us-central1")]
    for _ in range(3):
        assert watchdog.control_plane_per_region(checks, ["us-central1", "us-east4", "southamerica-east1"],
                                                 _routes(watchdog))["us-east4"] == "unknown"
    out = capsys.readouterr().out
    for region in ("us-east4", "southamerica-east1"):
        assert out.count(f"::warning::watchdog: {region}: no control-plane probe") == 1
    assert "::warning::watchdog: us-central1" not in out


def _with(checks: list[dict], **changes: str) -> dict:
    """LIVE_CHECKS with some (probe, attribution region) rows set to a status."""
    rows = []
    for check in checks:
        row = dict(check)
        region = row["target_region"] or row["monitor_region"]
        status = changes.get(f"{row['probe_type']}@{region}")
        if status:
            row["status"] = row["effective_status"] = status
        rows.append(row)
    return {"data": {"current": {"checks": rows}}}


def _run_canary(monkeypatch, tmp_path: Path, watchdog: Any, *payloads: dict,
                extra: tuple[str, ...] = ()) -> tuple[int, str]:
    _serve(monkeypatch, watchdog, *payloads)
    monkeypatch.setattr(watchdog.time, "sleep", lambda _s: None)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    # The primary control-plane canary, as deploy-production.yml runs it.
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--regions", "us-central1", "--duration-min", "3",
                                      "--rollback-after", "2", "--slo-class", "router_core",
                                      "--baseline-grace-sec", "0", *extra])
    code = watchdog.main()
    return code, output.read_text()


def test_simulated_control_plane_regression_now_rolls_the_canary_back(monkeypatch, tmp_path: Path) -> None:
    # Every enclave probe stays green while the canaried control plane fails
    # authorize and settle. The old verdict read only the enclave probes and
    # passed this release.
    watchdog = _load_watchdog()
    healthy = _with(LIVE_CHECKS)
    broken = _with(LIVE_CHECKS, **{"gateway_authorize@us-central1": "down", "gateway_settle@us-central1": "down"})
    code, output = _run_canary(monkeypatch, tmp_path, watchdog, healthy, broken)
    assert code == 1
    assert "rollback_regions=us-central1" in output


def test_simulated_gateway_drain_no_longer_rolls_the_control_plane_back(monkeypatch, tmp_path: Path) -> None:
    # A gateway rollout drains and replaces us-central1's enclaves during the
    # control-plane canary; the control plane itself stays healthy.
    watchdog = _load_watchdog()
    healthy = _with(LIVE_CHECKS)
    drained = _with(LIVE_CHECKS, **{"tls_health@us-central1": "down", "attestation_nonce@us-central1": "down"})
    code, output = _run_canary(monkeypatch, tmp_path, watchdog, healthy, drained)
    assert code == 0
    assert "rollback_regions=\n" in output


def test_gateway_drain_during_the_baseline_does_not_blind_the_canary(monkeypatch, tmp_path: Path) -> None:
    # The baseline used to be captured from the blended verdict: a region that
    # read down because its enclaves were draining was excluded from rollback.
    watchdog = _load_watchdog()
    drained = _with(LIVE_CHECKS, **{"tls_health@us-central1": "down", "attestation_nonce@us-central1": "down"})
    broken = _with(LIVE_CHECKS, **{"tls_health@us-central1": "down", "attestation_nonce@us-central1": "down",
                                   "gateway_authorize@us-central1": "down"})
    code, output = _run_canary(monkeypatch, tmp_path, watchdog, drained, broken)
    assert code == 1
    assert "rollback_regions=us-central1" in output


def test_normalize_maps_routing_degraded_but_not_trust_degraded() -> None:
    watchdog = _load_watchdog()
    assert watchdog.normalize_watchdog_status("routing_degraded") == "degraded"
    assert watchdog.normalize_watchdog_status("trust_degraded") == "trust_degraded"
    assert watchdog.normalize_watchdog_status("down") == "down"
    assert watchdog.normalize_watchdog_status("anything else") == "unknown"


def test_trust_degraded_ranks_with_down_in_severity() -> None:
    watchdog = _load_watchdog()
    assert watchdog.SEVERITY["trust_degraded"] == watchdog.SEVERITY["down"]
    assert watchdog.SEVERITY["trust_degraded"] > watchdog.SEVERITY["degraded"]


def test_watchdog_baseline_artifact_round_trips_atomically(tmp_path: Path) -> None:
    watchdog = _load_watchdog()
    artifact = tmp_path / "baseline.json"

    watchdog.write_baseline(
        str(artifact),
        {"us-central1": "up", "europe-west4": "down"},
    )

    assert watchdog.read_baseline(str(artifact), ["us-central1", "europe-west4", "us-east4"]) == {
        "us-central1": "up",
        "europe-west4": "down",
        "us-east4": "unknown",
    }
    assert not list(tmp_path.glob("baseline.json.tmp.*"))


def _run_staged_probe(
    tmp_path: Path,
    *,
    console_code: str,
    session_code: str,
    resolved_tag_revision: str = "new-rev",
    remove_failures: int = 0,
    remove_always_fails: bool = False,
    remove_leaves_tag: bool = False,
    traffic_shift_failure_pct: int | None = None,
    watchdog_exit: int = 0,
    service_ingress: str = "all",
    drain_revision: str = "old-rev",
    drain_watchdog_exit: int = 0,
    old_min_instances: str = "2",
    drain_minutes: str = "15",
    existing_drain_revision: str = "",
    interrupt_drain: bool = False,
    drain_remove_fails: bool = False,
    rollback_fails: bool = False,
    region: str = "us-central1",
    mutex_assert_failure_at: int | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    call_log = tmp_path / "calls.log"
    call_log.write_text("")
    mutex_assert_count = tmp_path / "mutex-assert-count"
    mutex_assert_count.write_text("0\n")
    tag_state = tmp_path / "tag-state"
    tag_state.write_text("")
    drain_state = tmp_path / "drain-state"
    drain_state.write_text(existing_drain_revision)
    remove_failures_state = tmp_path / "remove-failures"
    remove_failures_state.write_text(f"{remove_failures}\n")
    gcloud = stub_bin / "gcloud"
    gcloud.write_text(
        """#!/usr/bin/env bash
printf 'gcloud %s\\n' "$*" >>"$STAGED_CALL_LOG"
if [ -n "$STAGED_TRAFFIC_SHIFT_FAILURE_PCT" ] \
    && { [[ " $* " == *" --to-revisions=new-rev=${STAGED_TRAFFIC_SHIFT_FAILURE_PCT},"* ]] \
      || [[ " $* " == *" --to-revisions=new-rev=${STAGED_TRAFFIC_SHIFT_FAILURE_PCT} "* ]]; }; then
  exit 1
fi
if [ "$STAGED_ROLLBACK_FAILS" = "1" ] && [[ " $* " == *" --to-revisions=old-rev=100 "* ]]; then
  exit 1
fi
case " $* " in
  *" --update-tags=staged-drain="*)
    printf '%s\\n' "$STAGED_DRAIN_REVISION" >"$STAGED_DRAIN_STATE" ;;
  *" --remove-tags=staged-drain "*)
    if [ "$STAGED_DRAIN_REMOVE_FAILS" = "1" ]; then exit 1; fi
    : >"$STAGED_DRAIN_STATE" ;;
  *" --update-tags="*) printf '%s\\n' "$STAGED_RESOLVED_TAG_REV" >"$STAGED_TAG_STATE" ;;
  *" --remove-tags="*)
    remaining="$(cat "$STAGED_REMOVE_FAILURES_STATE")"
    if [ "$STAGED_REMOVE_ALWAYS_FAILS" = "1" ] || [ "$remaining" -gt 0 ]; then
      if [ "$remaining" -gt 0 ]; then
        printf '%s\\n' "$((remaining - 1))" >"$STAGED_REMOVE_FAILURES_STATE"
      fi
      exit 1
    fi
    if [ "$STAGED_REMOVE_LEAVES_TAG" != "1" ]; then
      : >"$STAGED_TAG_STATE"
    fi
    ;;
  *"status.traffic[?tag="*)
    printf '%s\\n' 'TEST ERROR: unsupported gcloud resource projection' >&2
    exit 64
    ;;
  *" --format=json"*)
    if [[ " $* " == *" run revisions describe "* ]]; then
      printf '{"metadata":{"annotations":{"autoscaling.knative.dev/minScale":"%s"}},"status":{"conditions":[{"type":"Ready","status":"True"}]}}\\n' "$STAGED_OLD_MIN_INSTANCES"
      exit 0
    fi
    tagged_revision="$(cat "$STAGED_TAG_STATE")"
    drain_revision="$(cat "$STAGED_DRAIN_STATE")"
    drain_entry=""
    if [ -n "$drain_revision" ]; then
      drain_entry=",{\\"percent\\":0,\\"revisionName\\":\\"${drain_revision}\\",\\"tag\\":\\"staged-drain\\"}"
    fi
    if [ -n "$tagged_revision" ]; then
      printf '{"metadata":{"annotations":{"run.googleapis.com/ingress":"%s"}},"status":{"traffic":[{"percent":100,"revisionName":"old-rev"},{"percent":0,"revisionName":"%s","tag":"staged-probe"}%s]}}\\n' "$STAGED_SERVICE_INGRESS" "$tagged_revision" "$drain_entry"
    else
      printf '{"metadata":{"annotations":{"run.googleapis.com/ingress":"%s"}},"status":{"traffic":[{"percent":100,"revisionName":"old-rev"}%s]}}\\n' "$STAGED_SERVICE_INGRESS" "$drain_entry"
    fi
    ;;
  *"status.url"*) printf '%s\\n' 'https://trusted-router-hash-uc.a.run.app' ;;
esac
"""
    )
    curl = stub_bin / "curl"
    curl.write_text(
        """#!/usr/bin/env bash
url="${*: -1}"
printf 'curl %s\\n' "$url" >>"$STAGED_CALL_LOG"
case "$url" in
  */console) code="$STAGED_CONSOLE_CODE" ;;
  */auth/session) code="$STAGED_SESSION_CODE" ;;
  *) exit 9 ;;
esac
if [ "$code" = "EMPTY" ]; then exit 7; fi
printf '%s' "$code"
[ "$code" != "000" ]
"""
    )
    sleep = stub_bin / "sleep"
    sleep.write_text("#!/usr/bin/env bash\nexit 0\n")
    sleep.chmod(0o755)
    python3 = stub_bin / "python3"
    python3.write_text(
        """#!/usr/bin/env bash
if [ "$1" = "-c" ]; then
  exec "$STAGED_REAL_PYTHON" "$@"
fi
printf 'python3 %s\\n' "$*" >>"$STAGED_CALL_LOG"
if [[ "$1" == */cloud_rollout.py ]] && [ "$2" = "assert" ]; then
  # Fence check: optionally lose the lease at the Nth assert (1-based).
  count="$(( $(cat "$STAGED_MUTEX_ASSERT_COUNT") + 1 ))"
  printf '%s\\n' "$count" >"$STAGED_MUTEX_ASSERT_COUNT"
  if [ -n "$STAGED_MUTEX_ASSERT_FAILURE_AT" ] \\
      && [ "$count" -ge "$STAGED_MUTEX_ASSERT_FAILURE_AT" ]; then
    echo "deploy fence lost" >&2
    exit 1
  fi
  exit 0
fi
if [[ " $* " == *" --duration-min 15 "* ]]; then
  if [ "$STAGED_INTERRUPT_DRAIN" = "1" ]; then
    kill -TERM "$PPID"
    exit 143
  fi
  exit "$STAGED_DRAIN_WATCHDOG_EXIT"
fi
previous=""
gate_file=""
for argument in "$@"; do
  if [ "$previous" = "baseline-output" ]; then
    printf '%s\n' '{"us-central1":"up"}' >"$argument"
    previous=""
    continue
  fi
  if [ "$previous" = "start-gate-file" ]; then
    gate_file="$argument"
    previous=""
    continue
  fi
  case "$argument" in
    --baseline-output) previous="baseline-output" ;;
    --start-gate-file) previous="start-gate-file" ;;
    *) previous="" ;;
  esac
done
if [ -n "$gate_file" ]; then
  # Behave like the real watchdog: block until the shell releases the gate
  # AFTER its traffic shift, record the ordering, then return the injected
  # verdict. The harness stubs `sleep` as a no-op, so the bounded wait must
  # use the REAL python interpreter for actual wall-clock waiting.
  if ! "$STAGED_REAL_PYTHON" - "$gate_file" <<'PYWAIT'
import pathlib, sys, time
gate = pathlib.Path(sys.argv[1])
deadline = time.monotonic() + 10
while not gate.exists():
    if time.monotonic() >= deadline:
        raise SystemExit(96)
    time.sleep(0.05)
PYWAIT
  then
    echo "python3 watchdog-stub: gate never released" >>"$STAGED_CALL_LOG"
    exit 96
  fi
  echo "watchdog-stub: gate-released" >>"$STAGED_CALL_LOG"
  exit "${STAGED_STUB_WATCHDOG_EXIT:-0}"
fi
exit 0
"""
    )
    python3.chmod(0o755)
    gcloud.chmod(0o755)
    curl.chmod(0o755)
    script = Path(__file__).resolve().parents[1] / "scripts" / "deploy" / "staged_traffic.sh"
    env = {
        **os.environ,
        "PATH": f"{stub_bin}:/bin:/usr/bin",
        "PROJECT_ID": "test-project",
        "SERVICE": "trusted-router",
        "STAGED_CALL_LOG": str(call_log),
        "STAGED_CONSOLE_CODE": console_code,
        "STAGED_SESSION_CODE": session_code,
        "STAGED_RESOLVED_TAG_REV": resolved_tag_revision,
        "STAGED_TAG_STATE": str(tag_state),
        "STAGED_DRAIN_STATE": str(drain_state),
        "STAGED_DRAIN_REVISION": drain_revision,
        "STAGED_DRAIN_WATCHDOG_EXIT": str(drain_watchdog_exit),
        "STAGED_OLD_MIN_INSTANCES": old_min_instances,
        "TR_REVISION_DRAIN_MINUTES": drain_minutes,
        "STAGED_INTERRUPT_DRAIN": "1" if interrupt_drain else "0",
        "STAGED_DRAIN_REMOVE_FAILS": "1" if drain_remove_fails else "0",
        "STAGED_ROLLBACK_FAILS": "1" if rollback_fails else "0",
        "STAGED_REMOVE_FAILURES_STATE": str(remove_failures_state),
        "STAGED_REMOVE_ALWAYS_FAILS": "1" if remove_always_fails else "0",
        "STAGED_REMOVE_LEAVES_TAG": "1" if remove_leaves_tag else "0",
        "STAGED_TRAFFIC_SHIFT_FAILURE_PCT": (
            "" if traffic_shift_failure_pct is None else str(traffic_shift_failure_pct)
        ),
        "STAGED_REAL_PYTHON": sys.executable,
        "STAGED_STUB_WATCHDOG_EXIT": str(watchdog_exit),
        "STAGED_SERVICE_INGRESS": service_ingress,
        "TR_LEGACY_PROBE_RETRY_SECONDS": "0",
        "TR_PROBE_TAG_REMOVE_RETRY_SECONDS": "0",
        "TR_STAGED_WATCHDOG_BASELINE_FILE": str(tmp_path / "final-baseline.json"),
        # This helper exercises a traffic ramp nested inside the workflow's
        # already-acquired deployment-mutex scope. Dedicated mutex tests cover
        # direct/manual acquisition against a generation-aware storage stub.
        "TR_DEPLOY_MUTEX_OPERATION": "watchdog-test-operation",
        "TR_DEPLOY_MUTEX_GENERATION": "1",
        "STAGED_MUTEX_ASSERT_COUNT": str(mutex_assert_count),
        "STAGED_MUTEX_ASSERT_FAILURE_AT": (
            "" if mutex_assert_failure_at is None else str(mutex_assert_failure_at)
        ),
        **(extra_env or {}),
    }
    run = subprocess.run(  # noqa: S603 - fixed local script and stubbed PATH
        ["/bin/bash", str(script), region, "new-rev", "old-rev"],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    return run, call_log.read_text().splitlines()


def test_secondary_handoff_keeps_the_entire_drain_and_bound_fence(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    run, calls = _run_staged_probe(
        tmp_path, console_code="303", session_code="401", region="europe-west4",
        extra_env={"TR_SECONDARY_READY_FILE": str(ready),
                   "TR_SECONDARY_ABORT_FILE": str(tmp_path / "abort"),
                   "TR_SECONDARY_STARTED_AT": "2026-10-27T00:00:00Z",
                   "TR_BILLING_5XX_GATE_SKIP": "true"},
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert ready.read_text().splitlines() == ["europe-west4", "new-rev", "watchdog-test-operation"]
    drains = [line for line in calls if "--duration-min 15 " in line]
    assert len(drains) == 1
    assert "--rollback-after 1" in drains[0]
    assert "--baseline-input" in drains[0]
    capture, = [i for i, line in enumerate(calls) if "--baseline-grace-start-ns" in line]
    assert max(i for i, line in enumerate(calls) if "watchdog-stub: gate-released" in line) < capture
    assert next(i for i, line in enumerate(calls) if "--update-tags=staged-drain=old-rev" in line) < capture
    assert capture < next(i for i, line in enumerate(calls) if "--to-revisions=new-rev=100" in line)
    assert calls.index(drains[0]) < next(i for i, line in enumerate(calls) if "--remove-tags=staged-drain" in line)


def test_primary_cannot_use_secondary_handoff(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    run, _ = _run_staged_probe(tmp_path, console_code="303", session_code="401",
                               extra_env={"TR_SECONDARY_READY_FILE": str(ready)})
    assert run.returncode != 0
    assert not ready.exists()
    assert (tmp_path / "drain-state").read_text().strip() == "old-rev"


def test_sibling_failure_refuses_another_traffic_shift(tmp_path: Path) -> None:
    abort = tmp_path / "abort"
    abort.touch()
    run, calls = _run_staged_probe(tmp_path, console_code="303", session_code="401",
                                 extra_env={"TR_SECONDARY_ABORT_FILE": str(abort)})
    assert run.returncode != 0
    assert not any("--to-revisions=new-rev=" in line for line in calls)
    assert any("--to-revisions=old-rev=100" in line for line in calls)


_STAGE_SHIFTS = (
    "--to-revisions=new-rev=10,old-rev=90",
    "--to-revisions=new-rev=50,old-rev=50",
    "--to-revisions=new-rev=100 ",
)


@pytest.mark.parametrize("refused_stage", [0, 1, 2], ids=["10pct", "50pct", "100pct"])
def test_lost_deploy_fence_stops_shift_traffic_before_update_traffic(
    tmp_path: Path, refused_stage: int,
) -> None:
    # shift_traffic runs under `if !`, where bash ignores errexit, so the
    # fence check must fail the shift explicitly. Assert 1 is the script-level
    # check; asserts 2, 3 and 4 open the 10%, 50% and 100% shifts.
    run, calls = _run_staged_probe(
        tmp_path, console_code="302", session_code="401",
        mutex_assert_failure_at=refused_stage + 2,
    )
    assert run.returncode != 0
    assert "deploy fence lost" in run.stderr
    traffic = [c for c in calls if c.startswith("gcloud run services update-traffic")]
    for shift in _STAGE_SHIFTS[:refused_stage]:
        assert any(shift in c for c in traffic), (shift, traffic)
    for shift in _STAGE_SHIFTS[refused_stage:]:
        assert not any(shift in c for c in traffic), (shift, traffic)
    # Without the lease this run must not move traffic at all, rollback included.
    assert not any("--to-revisions=old-rev=100" in c for c in traffic)
    if refused_stage == 0:
        assert not any("--to-revisions=" in c for c in traffic)


def test_old_revision_stays_tagged_through_post_cutover_drain(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(tmp_path, console_code="302", session_code="401")
    assert run.returncode == 0, run.stderr
    tagged = next(i for i, c in enumerate(calls) if "--update-tags=staged-drain=old-rev" in c)
    switched = next(i for i, c in enumerate(calls) if "--to-revisions=new-rev=100 " in c)
    watched = next(i for i, c in enumerate(calls) if "--duration-min 15 " in c)
    removed = next(i for i, c in enumerate(calls) if "--remove-tags=staged-drain " in c)
    assert tagged < switched < watched < removed
    assert "--baseline-input " in calls[watched]
    assert any("run revisions describe old-rev" in c for c in calls[:switched])
    assert any("run services describe" in c for c in calls[removed + 1 :])


@pytest.mark.parametrize("old_min_instances", ["0", "", "bad"])
def test_retirement_guard_refuses_an_unprotected_old_revision(
    tmp_path: Path, old_min_instances: str,
) -> None:
    run, calls = _run_staged_probe(
        tmp_path, console_code="302", session_code="401", old_min_instances=old_min_instances,
    )
    assert run.returncode != 0
    assert not any("--to-revisions=new-rev=100 " in c for c in calls)
    assert any("--to-revisions=old-rev=100 " in c for c in calls)


def test_retirement_guard_fails_closed_when_tag_readback_is_wrong(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path, console_code="302", session_code="401", drain_revision="unrelated-rev",
    )
    assert run.returncode != 0
    assert not any("--to-revisions=new-rev=100 " in c for c in calls)
    assert any("--to-revisions=old-rev=100 " in c for c in calls)


def test_drain_health_failure_restores_old_traffic_before_untagging(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path, console_code="302", session_code="401", drain_watchdog_exit=3,
    )
    assert run.returncode != 0
    rollback = next(i for i, c in enumerate(calls) if "--to-revisions=old-rev=100 " in c)
    removed = next(i for i, c in enumerate(calls) if "--remove-tags=staged-drain " in c)
    assert rollback < removed


@pytest.mark.parametrize("drain_minutes", ["0", "14", "21", "bad"])
def test_invalid_drain_window_cannot_silently_disable_protection(
    tmp_path: Path, drain_minutes: str,
) -> None:
    run, calls = _run_staged_probe(
        tmp_path, console_code="302", session_code="401", drain_minutes=drain_minutes,
    )
    assert run.returncode != 0
    assert not any("update-traffic" in c for c in calls)


def test_interrupted_drain_keeps_old_revision_warm_and_reports_it(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path, console_code="302", session_code="401", interrupt_drain=True,
    )
    assert run.returncode != 0
    assert any("--to-revisions=new-rev=100 " in c for c in calls)
    assert not any("--remove-tags=staged-drain " in c for c in calls)
    assert "routing drain interrupted; retaining staged-drain=old-rev" in run.stdout


def test_unrelated_outstanding_drain_is_not_replaced_or_removed(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path, console_code="302", session_code="401", existing_drain_revision="other-rev",
    )
    assert run.returncode != 0
    assert not any("--update-tags=staged-drain=" in c for c in calls)
    assert not any("--remove-tags=staged-drain " in c for c in calls)
    assert not any("--to-revisions=new-rev=100 " in c for c in calls)


def test_failed_drain_cleanup_cannot_report_success(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path, console_code="302", session_code="401", drain_remove_fails=True,
    )
    assert run.returncode != 0
    assert sum("--remove-tags=staged-drain " in c for c in calls) == 6


def test_ambiguous_final_shift_and_failed_rollback_keep_old_revision_warm(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path, console_code="302", session_code="401",
        traffic_shift_failure_pct=100, rollback_fails=True,
    )
    assert run.returncode != 0
    assert any("--to-revisions=old-rev=100 " in c for c in calls)
    assert not any("--remove-tags=staged-drain " in c for c in calls)


def test_private_ingress_skips_runapp_probe_and_keeps_watchdog_gate(
    tmp_path: Path,
) -> None:
    run, calls = _run_staged_probe(
        tmp_path,
        console_code="404",
        session_code="404",
        service_ingress="internal-and-cloud-load-balancing",
    )

    assert run.returncode == 0, run.stderr
    assert not any(call.startswith("curl ") for call in calls)
    assert "load-balancer watchdog owns HTTP validation" in run.stdout
    traffic_calls = [
        call
        for call in calls
        if call.startswith("gcloud run services update-traffic") and "--to-revisions=" in call
    ]
    assert any("--to-revisions=new-rev=10,old-rev=90" in call for call in traffic_calls)
    assert any("--to-revisions=new-rev=50,old-rev=50" in call for call in traffic_calls)
    assert any("--to-revisions=new-rev=100" in call for call in traffic_calls)


def test_probe_tag_resolution_uses_json_and_unset_tag_resolves_to_empty(
    tmp_path: Path,
) -> None:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    call_log = tmp_path / "calls.log"
    service_json = tmp_path / "service.json"
    gcloud = stub_bin / "gcloud"
    gcloud.write_text(
        """#!/usr/bin/env bash
printf 'gcloud %s\\n' "$*" >>"$PROBE_CALL_LOG"
case " $* " in
  # Match real gcloud: this unsupported projection succeeds with empty output.
  # The call-log assertion below proves the implementation never takes it.
  *"status.traffic[?tag="*) exit 0 ;;
  *" --format=json"*) cat "$PROBE_SERVICE_JSON" ;;
  *) exit 9 ;;
esac
"""
    )
    gcloud.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stub_bin}:/bin:/usr/bin",
        "PROBE_CALL_LOG": str(call_log),
        "PROBE_SERVICE_JSON": str(service_json),
    }
    command = (
        f"source {ROOT / 'scripts/deploy/_cloud_run_revision_probe.sh'}; "
        "cloud_run_probe_tag_revision trusted-router us-central1 test-project "
        "staged-probe"
    )

    service_json.write_text(
        json.dumps(
            {
                "status": {
                    "traffic": [
                        {"percent": 100, "revisionName": "old-rev"},
                        {
                            "percent": 0,
                            "revisionName": "new-rev",
                            "tag": "staged-probe",
                        },
                    ]
                }
            }
        )
    )
    resolved = subprocess.run(  # noqa: S603 - fixed shell with stubbed gcloud
        ["/bin/bash", "-c", command],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )

    assert resolved.returncode == 0, resolved.stderr
    assert resolved.stdout == "new-rev\n"
    calls = call_log.read_text().splitlines()
    assert calls == [
        "gcloud run services describe trusted-router --region=us-central1 "
        "--project=test-project --format=json"
    ]

    call_log.write_text("")
    service_json.write_text(
        json.dumps({"status": {"traffic": [{"percent": 100, "revisionName": "old-rev"}]}})
    )
    unresolved = subprocess.run(  # noqa: S603 - fixed shell with stubbed gcloud
        ["/bin/bash", "-c", command],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )

    assert unresolved.returncode == 0, unresolved.stderr
    assert unresolved.stdout == ""
    assert call_log.read_text().splitlines() == calls


def _resolve_probe_tag(service_document: dict[str, object]) -> subprocess.CompletedProcess[str]:
    command = (
        f"source {ROOT / 'scripts/deploy/_cloud_run_revision_probe.sh'}; "
        "gcloud() { printf '%s\\n' \"$PROBE_SERVICE_JSON\"; }; "
        "cloud_run_probe_tag_revision trusted-router us-central1 test-project "
        "staged-probe"
    )
    return subprocess.run(  # noqa: S603 - fixed shell with in-process gcloud stub
        ["/bin/bash", "-c", command],
        capture_output=True,
        text=True,
        env={**os.environ, "PROBE_SERVICE_JSON": json.dumps(service_document)},
        timeout=10,
    )


def test_probe_tag_resolution_rejects_duplicate_tag_entries() -> None:
    resolved = _resolve_probe_tag(
        {
            "status": {
                "traffic": [
                    {"tag": "staged-probe", "revisionName": "first-rev"},
                    {"tag": "staged-probe", "revisionName": "second-rev"},
                ]
            }
        }
    )

    assert resolved.returncode != 0
    assert resolved.stdout == ""
    assert "more than one traffic entry" in resolved.stderr


def test_probe_tag_resolution_rejects_empty_revision_name() -> None:
    resolved = _resolve_probe_tag(
        {"status": {"traffic": [{"tag": "staged-probe", "revisionName": ""}]}}
    )

    assert resolved.returncode != 0
    assert resolved.stdout == ""
    assert "empty revisionName" in resolved.stderr


@pytest.mark.parametrize(
    ("console_code", "session_code", "expected_rc", "rolls_back"),
    (
        ("302", "401", 0, False),
        ("302", "200", 1, True),
        ("200", "401", 1, True),
        ("302", "403", 1, True),
        ("500", "401", 1, True),
        ("EMPTY", "401", 0, False),
        ("000", "401", 0, False),
    ),
)
def test_staged_legacy_probe_uses_regional_origin_and_classifies_results(
    tmp_path: Path,
    console_code: str,
    session_code: str,
    expected_rc: int,
    rolls_back: bool,
) -> None:
    run, calls = _run_staged_probe(
        tmp_path,
        console_code=console_code,
        session_code=session_code,
    )

    assert run.returncode == expected_rc, run.stderr
    curl_calls = [call for call in calls if call.startswith("curl ")]
    assert curl_calls
    assert all(
        call.startswith("curl https://staged-probe---trusted-router-hash-uc.a.run.app/")
        for call in curl_calls
    )
    assert any(
        "--update-tags=staged-probe=new-rev" in call
        for call in calls
        if call.startswith("gcloud run services update-traffic")
    )
    assert any(
        "--format=json" in call for call in calls if call.startswith("gcloud run services describe")
    )
    assert not any("status.traffic[?tag=" in call for call in calls)
    assert not any("status.traffic[?" in call for call in calls)
    assert any("--format=json" in call for call in calls)
    rollback_calls = [
        call
        for call in calls
        if call.startswith("gcloud run services update-traffic")
        and "--to-revisions=old-rev=100" in call
    ]
    assert bool(rollback_calls) is rolls_back
    if console_code in {"EMPTY", "000"}:
        assert "inconclusive after bounded retries; continuing without rollback" in run.stdout


def test_staged_probe_reconciles_and_verifies_a_leftover_tag(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path,
        console_code="302",
        session_code="401",
        resolved_tag_revision="old-rev",
    )

    assert run.returncode == 0, run.stderr
    assert any("--update-tags=staged-probe=new-rev" in call for call in calls)
    assert any("--format=json" in call for call in calls)
    assert not any("status.traffic[?tag=" in call for call in calls)
    assert any("--remove-tags=staged-probe" in call for call in calls)
    assert not any(call.startswith("curl ") for call in calls)
    assert "probe tag does not resolve to new-rev" in run.stdout
    assert "resolves to old-rev, expected new-rev" in run.stderr


def test_staged_probe_tag_cleanup_retries_a_transient_failure(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path,
        console_code="302",
        session_code="401",
        remove_failures=1,
    )

    assert run.returncode == 0, run.stderr
    assert sum("--remove-tags=staged-probe" in call for call in calls) == 2


def test_staged_probe_tag_cleanup_permanent_failure_is_nonzero(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path,
        console_code="302",
        session_code="401",
        remove_always_fails=True,
    )

    assert run.returncode != 0
    assert "probe tag staged-probe may still be addressable" in run.stderr
    assert (
        "gcloud run services update-traffic trusted-router --region=us-central1 "
        "--project=test-project --remove-tags=staged-probe --quiet"
    ) in run.stderr
    assert sum("--remove-tags=staged-probe" in call for call in calls) == 6


def test_staged_probe_tag_cleanup_verifies_a_successful_removal(
    tmp_path: Path,
) -> None:
    run, calls = _run_staged_probe(
        tmp_path,
        console_code="302",
        session_code="401",
        remove_leaves_tag=True,
    )

    assert run.returncode != 0
    assert "still resolves to new-rev after removal attempt" in run.stderr
    assert "probe tag staged-probe may still be addressable" in run.stderr
    assert sum("--remove-tags=staged-probe" in call for call in calls) == 6
    removal_index = next(
        index for index, call in enumerate(calls) if "--remove-tags=staged-probe" in call
    )
    assert any("--format=json" in call for call in calls[removal_index + 1 :])


def test_failed_traffic_shift_restores_the_old_desired_revision(tmp_path: Path) -> None:
    run, calls = _run_staged_probe(
        tmp_path,
        console_code="302",
        session_code="401",
        traffic_shift_failure_pct=10,
    )

    assert run.returncode != 0
    traffic_calls = [
        call
        for call in calls
        if call.startswith("gcloud run services update-traffic") and "--to-revisions=" in call
    ]
    assert any("--to-revisions=new-rev=10,old-rev=90" in call for call in traffic_calls)
    assert any("--to-revisions=old-rev=100" in call for call in traffic_calls)
    assert "ROLLBACK" in run.stdout
    assert "traffic update to 10% failed" in run.stdout


def test_staged_ramp_rolls_back_when_the_watchdog_reports_unhealthy(
    tmp_path: Path,
) -> None:
    """The backgrounded watchdog's verdict must still fail the ramp.

    Review F6: with the watchdog started before the shift (baseline overlap),
    its exit code travels through `wait "$WATCHDOG_PID"` instead of a
    synchronous invocation. If that wait were dropped or its status swallowed,
    every unhealthy deploy would ramp to 100% green. This runs the REAL
    staged_traffic.sh with a watchdog stub that honors the gate and then
    reports unhealthy.
    """
    run, calls = _run_staged_probe(
        tmp_path,
        console_code="302",
        session_code="401",
        watchdog_exit=3,
    )
    assert run.returncode != 0
    rollbacks = [
        call
        for call in calls
        if call.startswith("gcloud run services update-traffic")
        and "--to-revisions=old-rev=100" in call
    ]
    assert rollbacks, "unhealthy watchdog verdict must roll traffic back"


def test_watchdog_gate_releases_only_after_the_traffic_shift(
    tmp_path: Path,
) -> None:
    """Baseline overlap must not let the watch window start pre-shift.

    The stub records `watchdog-stub: gate-released` the moment the gate file
    appears. That marker must come AFTER the step's traffic shift call in the
    recorded call order — releasing the gate before the shift would let the
    watch window overlap the shift and effectively shorten the observed
    post-shift window.
    """
    run, calls = _run_staged_probe(
        tmp_path,
        console_code="302",
        session_code="401",
    )
    assert run.returncode == 0, run.stderr
    first_shift = next(
        index
        for index, call in enumerate(calls)
        if call.startswith("gcloud run services update-traffic")
        and "--to-revisions=new-rev=10" in call
    )
    first_gate = next(index for index, call in enumerate(calls) if "gate-released" in call)
    assert first_gate > first_shift, "the watchdog gate was released before the first traffic shift"


# Staleness, the authorize gate, hosts and the live URL map (review round 2) -----

def _fixture(name: str) -> dict:
    return json.loads((ROOT / "tests" / "fixtures" / "watchdog" / f"{name}.json").read_text())


def _canary(monkeypatch, tmp_path: Path, watchdog: Any, *payloads: dict) -> tuple[int, str]:
    _serve(monkeypatch, watchdog, *payloads)
    monkeypatch.setattr(watchdog.time, "sleep", lambda _s: None)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--regions", "us-central1", "--duration-min", "3",
                                      "--rollback-after", "2", "--slo-class", "router_core", "--baseline-grace-sec", "0"])
    return watchdog.main(), output.read_text()


@pytest.mark.parametrize("after", ["ew4_monitor_dead", "ew4_outage_stale"])
def test_a_europe_monitor_or_authorize_outage_never_rolls_back_us_central1(monkeypatch, tmp_path: Path, after: str) -> None:
    # Review cases (a) and (b): Europe's last settle rows age to effective
    # "down" with a settle target_url. They are stale, and Europe's authorize
    # is not fresh and up, so they are nobody's evidence.
    watchdog = _load_watchdog()
    code, output = _canary(monkeypatch, tmp_path, watchdog, _fixture("status-2026-11-13"), _fixture(after))
    assert code == 0, output
    assert "rollback_regions=\n" in output


def test_a_baseline_during_a_europe_outage_does_not_blind_us_central1(monkeypatch, tmp_path: Path) -> None:
    # Review case (c): the baseline is taken during that outage; us-central1
    # then really breaks and must still be rolled back.
    watchdog = _load_watchdog()
    code, output = _canary(monkeypatch, tmp_path, watchdog,
                           _fixture("ew4_outage_stale"), _fixture("ew4_outage_plus_uc1_broken"))
    assert code == 1
    assert "rollback_regions=us-central1\n" in output


@pytest.mark.parametrize("row", [
    {"status": "up", "effective_status": "down", "age_seconds": 960},     # silent past the limit
    {"status": "down", "effective_status": "down", "age_seconds": 960},   # recorded down, then silent
])
@pytest.mark.parametrize("probe", ["gateway_authorize", "gateway_settle", "provider_fallback"])
def test_a_silent_row_is_evidence_against_its_monitors_own_region_only(probe: str, row: dict) -> None:
    # Each monitor ingests through its own region's control plane: a silent
    # Europe row is Europe's evidence, never the settle region's (us-central1).
    watchdog = _load_watchdog()
    checks = [_cp("up", "us-central1"), _cp("up", "us-central1", "gateway_settle"),
              {**_cp("down", "europe-west4", probe), **row}]
    assert watchdog.control_plane_per_region(checks, ["us-central1", "europe-west4"], _routes(watchdog)) == {
        "us-central1": "up", "europe-west4": "down"}


@pytest.mark.parametrize("probe", ["gateway_authorize", "gateway_settle"])
def test_a_late_row_is_not_evidence_and_does_not_block(probe: str) -> None:
    # Older than the TTL but under the silent limit: degraded, as on main.
    watchdog = _load_watchdog()
    checks = [_cp("up", "us-central1"), {**_cp("down", "us-central1", probe),
                                         "effective_status": "degraded", "age_seconds": 500}]
    if probe == "gateway_settle":
        checks.append(_cp("up", "us-central1", "gateway_settle"))
    assert watchdog.control_plane_per_region(checks, ["us-central1"], _routes(watchdog)) == {"us-central1": "up"}


def test_a_silent_monitor_rolls_back_its_own_region(monkeypatch, tmp_path: Path) -> None:
    # Review round 3: a broken europe-west4 control plane silences its own
    # monitor (ingest goes through it). Main catches this; so must the canary.
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, _fixture("status-2026-11-13"), _fixture("ew4_silent_16min"))
    monkeypatch.setattr(watchdog.time, "sleep", lambda _s: None)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--regions", "europe-west4", "--duration-min", "15",
                                      "--rollback-after", "1", "--slo-class", "router_core", "--baseline-grace-sec", "0"])
    assert watchdog.main() == 1
    assert "rollback_regions=europe-west4\n" in output.read_text()


def test_a_dead_europe_monitor_rolls_back_europe_and_never_us_central1(monkeypatch, tmp_path: Path) -> None:
    watchdog = _load_watchdog()
    _serve(monkeypatch, watchdog, _fixture("status-2026-11-13"), _fixture("ew4_monitor_dead"))
    monkeypatch.setattr(watchdog.time, "sleep", lambda _s: None)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--regions", "us-central1,europe-west4", "--duration-min", "3",
                                      "--rollback-after", "2", "--slo-class", "router_core", "--baseline-grace-sec", "0"])
    assert watchdog.main() == 1
    assert "rollback_regions=europe-west4\n" in output.read_text()


def test_a_fresh_row_within_the_ttl_counts() -> None:
    watchdog = _load_watchdog()
    row = _cp("down", "us-central1", age_seconds=watchdog.CURRENT_SAMPLE_TTL_SECONDS)
    assert watchdog.control_plane_per_region([row], ["us-central1"], _routes(watchdog)) == {"us-central1": "down"}


def test_the_ttl_matches_the_status_page() -> None:
    from trusted_router.synthetic import status

    assert _load_watchdog().CURRENT_SAMPLE_TTL_SECONDS == status.CURRENT_SAMPLE_TTL_SECONDS


@pytest.mark.parametrize("authorize,credited", [
    (_cp("up", "europe-west4"), True),
    (_cp("down", "europe-west4"), False),
    (_cp("up", "europe-west4", effective_status="down", age_seconds=960), False),
    (None, False),
])
def test_settle_counts_only_while_the_same_monitors_authorize_is_fresh_and_up(authorize, credited: bool) -> None:
    watchdog = _load_watchdog()
    checks = [_cp("down", "europe-west4", "gateway_settle"), _cp("up", "us-central1")]
    if authorize:
        checks.append(authorize)
    verdict = watchdog.control_plane_per_region(checks, ["us-central1"], _routes(watchdog))
    assert verdict == {"us-central1": "down" if credited else "up"}


@pytest.mark.parametrize("url", [
    "https://evil.example.com/v1/internal/gateway/settle",
    "https://trusted-router-123.us-central1.run.app/v1/internal/gateway/settle",
    None,
])
@pytest.mark.parametrize("probe", ["gateway_settle", "gateway_authorize"])
def test_only_hosts_the_load_balancer_serves_are_attributed(url, probe: str) -> None:
    watchdog = _load_watchdog()
    check = _cp("down", "europe-west4", probe, target_url=url)
    authorize_up = {"europe-west4"}
    assert watchdog.control_plane_region(check, _routes(watchdog), authorize_up) is None
    assert "trustedrouter.com" in watchdog.terraform_lb_hosts()


URL_MAP = {
    "hostRules": [{"hosts": ["trustedrouter.com", "www.trustedrouter.com"], "pathMatcher": "trusted-router-service-surfaces"},
                  {"hosts": ["exchange.example"], "pathMatcher": "exchange-global"}],
    "pathMatchers": [{"name": "trusted-router-service-surfaces", "pathRules": [
        {"paths": ["/v1/internal/*"], "service": "https://compute/projects/p/global/backendServices/trusted-router-control-backend"},
        {"paths": ["/internal/gateway/settle", "/v1/internal/gateway/settle", "/internal/gateway/heartbeat", "/v1/internal/gateway/heartbeat"],
         "service": "https://compute/projects/p/global/backendServices/trusted-router-control-terminal-c1-backend"},
    ]}],
}


def _gcloud(url_map: dict, backends: dict[str, list[str]], fail: bool = False) -> Any:
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if fail:
            return subprocess.CompletedProcess(args, 1, "", "ERROR: permission denied")
        if args[2] == "url-maps":
            return subprocess.CompletedProcess(args, 0, json.dumps(url_map), "")
        groups = backends[args[4]]
        return subprocess.CompletedProcess(args, 0, json.dumps({"backends": [{"group": g} for g in groups]}), "")

    run.calls = calls
    return run


NEG = "https://compute/projects/p/regions/{}/networkEndpointGroups/trusted-router-control-neg"


def test_live_url_map_gives_the_terminal_region_and_hosts() -> None:
    watchdog = _load_watchdog()
    run = _gcloud(URL_MAP, {"trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")]})
    assert watchdog.live_routes(run) == watchdog.Routes(
        "us-central1", frozenset({"trustedrouter.com", "www.trustedrouter.com"}), "us-central1", "us-central1", "us-central1",
    )
    assert all("--global" in call for call in run.calls)


def test_live_url_map_without_a_terminal_rule_or_with_a_multi_region_backend_means_monitor_region() -> None:
    watchdog = _load_watchdog()
    no_rule = json.loads(json.dumps(URL_MAP))
    no_rule["pathMatchers"][0]["pathRules"].pop()
    assert watchdog.live_routes(_gcloud(no_rule, {})).terminal is None
    multi = _gcloud(URL_MAP, {"trusted-router-control-terminal-c1-backend": [NEG.format("us-central1"), NEG.format("europe-west4")]})
    assert watchdog.live_routes(multi).terminal is None


def test_live_and_terraform_agreeing_uses_live(monkeypatch, capsys) -> None:
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    routes = watchdog.load_routes(_gcloud(URL_MAP, {"trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")]}))
    assert routes.terminal == "us-central1"
    assert "::warning::" not in capsys.readouterr().out


def test_live_and_terraform_disagreeing_makes_settle_inconclusive(monkeypatch, capsys) -> None:
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    routes = watchdog.load_routes(_gcloud(URL_MAP, {"trusted-router-control-terminal-c1-backend": [NEG.format("europe-west4")]}))
    assert routes.terminal == watchdog.UNREADABLE
    assert "settle evidence is inconclusive until they agree" in capsys.readouterr().out
    settle = _cp("down", "europe-west4", "gateway_settle")
    assert watchdog.control_plane_region(settle, routes, {"europe-west4"}) is None


def test_unreadable_live_url_map_falls_back_to_terraform_with_a_warning(monkeypatch, capsys) -> None:
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    routes = watchdog.load_routes(_gcloud(URL_MAP, {}, fail=True))
    assert routes == watchdog.Routes(
        watchdog.terminal_route_region(),
        watchdog.terraform_lb_hosts(),
        watchdog.unversioned_settle_route_region(),
        watchdog.unversioned_heartbeat_route_region(),
        watchdog.versioned_heartbeat_route_region(),
    )
    assert "live URL map unreadable" in capsys.readouterr().out


ZONE_IG = "https://compute/projects/p/zones/{}/instanceGroups/tr-fastpath-17-edge"


def _split_url_map(c1_weight: int, edge_weight: int) -> dict:
    return {
        "hostRules": [
            {"hosts": ["trustedrouter.com", "www.trustedrouter.com"], "pathMatcher": "trusted-router-service-surfaces"},
            {"hosts": ["exchange.example"], "pathMatcher": "exchange-global"},
        ],
        "pathMatchers": [{"name": "trusted-router-service-surfaces", "pathRules": [
            {"paths": ["/v1/internal/*"], "service": "https://compute/projects/p/global/backendServices/trusted-router-control-backend"},
            {"paths": ["/v1/internal/gateway/settle", "/internal/gateway/heartbeat", "/v1/internal/gateway/heartbeat", "/internal/gateway/refund"],
             "service": "https://compute/projects/p/global/backendServices/trusted-router-control-terminal-c1-backend"},
            {"paths": ["/internal/gateway/settle"], "routeAction": {
                "timeout": {"seconds": 24},
                "weightedBackendServices": [
                    {"backendService": "https://compute/projects/p/global/backendServices/trusted-router-control-terminal-c1-backend", "weight": c1_weight},
                    {"backendService": "https://compute/projects/p/global/backendServices/tr-fastpath-edge-backend", "weight": edge_weight},
                ],
            }},
        ]}],
    }


@pytest.mark.parametrize(("c1_weight", "edge_weight"), [(100, 0), (95, 5), (50, 50), (0, 100)])
def test_live_split_settle_route_stays_conclusive_at_any_weight(
    monkeypatch, capsys, c1_weight: int, edge_weight: int,
) -> None:
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    backends = {
        "trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")],
        "tr-fastpath-edge-backend": [ZONE_IG.format("us-central1-a"), ZONE_IG.format("us-central1-b")],
    }
    run = _gcloud(_split_url_map(c1_weight, edge_weight), backends)
    routes = watchdog.load_routes(run)
    assert routes == watchdog.Routes(
        "us-central1", frozenset({"trustedrouter.com", "www.trustedrouter.com"}), "us-central1", "us-central1", "us-central1",
    )
    described = {call[4] for call in run.calls if call[2] == "backend-services"}
    expected_described = (
        {"trusted-router-control-terminal-c1-backend"}
        if edge_weight == 0
        else {"trusted-router-control-terminal-c1-backend", "tr-fastpath-edge-backend"}
    )
    assert described == expected_described
    assert "::warning::" not in capsys.readouterr().out
    # Both /v1 and unversioned settle samples remain attributable to us-central1.
    for path in ("/v1/internal/gateway/settle", "/internal/gateway/settle"):
        check = _cp("down", "europe-west4", "gateway_settle", target_url=f"https://trustedrouter.com{path}")
        assert watchdog.control_plane_region(check, routes, {"europe-west4"}) == "us-central1"


def _replace_changed(text: str, old: str, new: str) -> str:
    assert old in text, old
    updated = text.replace(old, new)
    assert updated != text
    return updated


def _replace_settle_weight(source: str, target: int) -> str:
    uncommented = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    weights = re.findall(r"^\s*fastpath_edge_settle_weight\s*=\s*(-?\d+)\s*$", uncommented, re.MULTILINE)
    assert len(weights) == 1, weights
    configured = int(weights[0], 10)
    updated, count = re.subn(
        rf"^(\s*fastpath_edge_settle_weight\s*=\s*){configured}(\s*)$",
        rf"\g<1>{target}\g<2>",
        source,
        flags=re.MULTILINE,
    )
    assert count == 1
    if target != configured:
        assert updated != source
    return updated


def test_zero_weight_empty_edge_backend_still_catches_failed_versioned_settle(monkeypatch, capsys) -> None:
    """At weight 0 with an empty edge backend group list, a fresh good authorize
    and a failed versioned settle must produce a down verdict for us-central1,
    never up."""
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    backends = {
        "trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")],
        "tr-fastpath-edge-backend": [],
    }
    routes = watchdog.load_routes(_gcloud(_split_url_map(100, 0), backends))
    assert routes.terminal == "us-central1"
    assert routes.unversioned_settle == "us-central1"
    assert "::warning::" not in capsys.readouterr().out
    checks = [
        _cp("up", "us-central1", "gateway_authorize"),
        _cp("down", "us-central1", "gateway_settle"),
    ]
    assert watchdog.control_plane_per_region(checks, ["us-central1"], routes) == {"us-central1": "down"}


@pytest.mark.parametrize("bad_case", [
    "edge-in-other-region",
    "edge-multi-region",
    "edge-empty-backends",
    "edge-unparseable-group",
    "edge-describe-error",
    "edge-describe-timeout",
    "zero-total-weight",
    "negative-weight",
    "missing-weighted-services",
    "only-v1-rule",
])
def test_unreadable_live_edge_split_keeps_versioned_settle_usable(monkeypatch, capsys, bad_case: str) -> None:
    """Whatever is known of the edge backend or the unversioned split rule, the
    versioned /v1/internal/gateway/settle probe goes straight to the Python
    backend and must stay attributable to us-central1, while unversioned settle
    becomes inconclusive."""
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    url_map = _split_url_map(50, 50)
    backends = {
        "trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")],
        "tr-fastpath-edge-backend": [ZONE_IG.format("us-central1-a"), ZONE_IG.format("us-central1-b")],
    }
    if bad_case == "edge-in-other-region":
        backends["tr-fastpath-edge-backend"] = [ZONE_IG.format("europe-west4-a")]
    elif bad_case == "edge-multi-region":
        backends["tr-fastpath-edge-backend"] = [ZONE_IG.format("us-central1-a"), ZONE_IG.format("europe-west4-a")]
    elif bad_case == "edge-empty-backends":
        backends["tr-fastpath-edge-backend"] = []
    elif bad_case == "edge-unparseable-group":
        backends["tr-fastpath-edge-backend"] = ["https://compute/projects/p/global/networkEndpointGroups/unknown"]
    elif bad_case == "zero-total-weight":
        url_map = _split_url_map(0, 0)
    elif bad_case == "negative-weight":
        url_map = _split_url_map(101, -1)
    elif bad_case == "missing-weighted-services":
        url_map["pathMatchers"][0]["pathRules"][-1]["routeAction"] = {"timeout": {"seconds": 24}}
    elif bad_case == "only-v1-rule":
        url_map["pathMatchers"][0]["pathRules"].pop()

    base_run = _gcloud(url_map, backends)
    if bad_case == "edge-describe-error":
        def run(args, **kwargs):
            if args[2] == "backend-services" and args[4] == "tr-fastpath-edge-backend":
                return subprocess.CompletedProcess(args, 1, "", "ERROR: edge backend unavailable")
            return base_run(args, **kwargs)
    elif bad_case == "edge-describe-timeout":
        def run(args, **kwargs):
            if args[2] == "backend-services" and args[4] == "tr-fastpath-edge-backend":
                raise subprocess.TimeoutExpired(args, kwargs.get("timeout", 60))
            return base_run(args, **kwargs)
    else:
        run = base_run

    routes = watchdog.load_routes(run)
    assert routes.terminal == "us-central1"
    assert routes.unversioned_settle == watchdog.UNREADABLE
    assert "unversioned settle" in capsys.readouterr().out
    # Versioned settle probe (the synthetic monitor's probe) stays usable and
    # still produces a down verdict alongside a fresh good authorize.
    versioned_settle = _cp("down", "europe-west4", "gateway_settle")
    assert watchdog.control_plane_region(versioned_settle, routes, {"europe-west4"}) == "us-central1"
    checks = [
        _cp("up", "us-central1", "gateway_authorize"),
        _cp("down", "us-central1", "gateway_settle"),
    ]
    assert watchdog.control_plane_per_region(checks, ["us-central1"], routes) == {"us-central1": "down"}
    # Unversioned settle on the broken split rule stays inconclusive.
    unversioned_settle = _cp(
        "down", "europe-west4", "gateway_settle",
        target_url="https://trustedrouter.com/internal/gateway/settle",
    )
    assert watchdog.control_plane_region(unversioned_settle, routes, {"europe-west4"}) is None


def test_missing_live_v1_settle_rule_still_makes_versioned_settle_inconclusive(monkeypatch, capsys) -> None:
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    url_map = _split_url_map(50, 50)
    url_map["pathMatchers"][0]["pathRules"].pop(1)
    backends = {
        "trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")],
        "tr-fastpath-edge-backend": [ZONE_IG.format("us-central1-a"), ZONE_IG.format("us-central1-b")],
    }
    routes = watchdog.load_routes(_gcloud(url_map, backends))
    assert routes.terminal == watchdog.UNREADABLE
    assert routes.unversioned_settle == "us-central1"
    assert "settle evidence is inconclusive" in capsys.readouterr().out
    settle = _cp("down", "europe-west4", "gateway_settle")
    assert watchdog.control_plane_region(settle, routes, {"europe-west4"}) is None


@pytest.mark.parametrize("weight", [0, 1, 5, 50, 100])
def test_terraform_split_settle_route_is_conclusive_at_any_weight(tmp_path: Path, weight: int) -> None:
    watchdog = _load_watchdog()
    edge_tf = tmp_path / "fastpath_edge_backend.tf"
    source = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    edge_tf.write_text(_replace_settle_weight(source, weight), encoding="utf-8")
    assert watchdog.terminal_route_region(edge_backend_path=edge_tf) == "us-central1"
    assert watchdog.unversioned_settle_route_region(edge_backend_path=edge_tf) == "us-central1"


@pytest.mark.parametrize("bad_case", [
    "weight-over-100",
    "weight-negative",
    "node-in-other-region",
    "multi-region-control-in-split",
    "missing-settle-rule",
    "missing-fastpath-file",
])
def test_terraform_unreadable_split_keeps_versioned_usable_and_marks_unversioned_unreadable(
    tmp_path: Path, bad_case: str,
) -> None:
    watchdog = _load_watchdog()
    url_map = tmp_path / "control_lb_url_map.tf"
    edge_tf = tmp_path / "fastpath_edge_backend.tf"
    fastpath_tf = tmp_path / "fastpath.tf"
    url_map.write_text((ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8"), encoding="utf-8")
    edge_tf.write_text((ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8"), encoding="utf-8")
    fastpath_tf.write_text((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"), encoding="utf-8")
    if bad_case == "weight-over-100":
        edge_tf.write_text(_replace_settle_weight(edge_tf.read_text(encoding="utf-8"), 101), encoding="utf-8")
    elif bad_case == "weight-negative":
        edge_tf.write_text(_replace_settle_weight(edge_tf.read_text(encoding="utf-8"), -1), encoding="utf-8")
    elif bad_case == "node-in-other-region":
        fastpath_tf.write_text(
            _replace_changed(fastpath_tf.read_text(encoding="utf-8"), 'zone = "us-central1-b"', 'zone = "europe-west4-a"'),
            encoding="utf-8",
        )
    elif bad_case == "multi-region-control-in-split":
        url_map.write_text(
            _replace_changed(
                url_map.read_text(encoding="utf-8"),
                "backend_service = google_compute_backend_service.control_terminal_c1.id",
                'backend_service = "projects/${local.gcp_project_id}/global/backendServices/trusted-router-control-backend"',
            ),
            encoding="utf-8",
        )
    elif bad_case == "missing-settle-rule":
        url_map.write_text(
            _replace_changed(url_map.read_text(encoding="utf-8"), 'paths = ["/internal/gateway/settle"]', 'paths = ["/other"]'),
            encoding="utf-8",
        )
    elif bad_case == "missing-fastpath-file":
        fastpath_tf = tmp_path / "missing.tf"
    assert watchdog.terminal_route_region(
        url_map_path=url_map, edge_backend_path=edge_tf, fastpath_path=fastpath_tf,
    ) == "us-central1"
    assert watchdog.unversioned_settle_route_region(
        url_map_path=url_map, edge_backend_path=edge_tf, fastpath_path=fastpath_tf,
    ) == watchdog.UNREADABLE


def test_edge_describe_timeout_preserves_live_v1_disagreement(monkeypatch, capsys) -> None:
    """Finding 7 / W1: a live versioned backend reporting Europe followed by an
    edge describe timeout must keep the disagreement rather than falling back to
    Terraform's us-central1 for both routes."""
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    url_map = _split_url_map(50, 50)
    base_run = _gcloud(url_map, {"trusted-router-control-terminal-c1-backend": [NEG.format("europe-west4")]})

    def run(args, **kwargs):
        if args[2] == "backend-services" and args[4] == "tr-fastpath-edge-backend":
            raise subprocess.TimeoutExpired(args, kwargs.get("timeout", 60))
        return base_run(args, **kwargs)

    routes = watchdog.load_routes(run)
    assert routes.terminal == watchdog.UNREADABLE
    assert routes.unversioned_settle == watchdog.UNREADABLE
    out = capsys.readouterr().out
    assert "settle evidence is inconclusive until they agree" in out
    assert "using the routes in infra/" not in out
    # A failed European settle probe must NOT blame a healthy us-central1 candidate.
    checks = [
        _cp("up", "us-central1", "gateway_authorize"),
        _cp("up", "europe-west4", "gateway_authorize"),
        _cp("down", "europe-west4", "gateway_settle"),
    ]
    assert watchdog.control_plane_per_region(checks, ["us-central1", "europe-west4"], routes) == {
        "us-central1": "up",
        "europe-west4": "up",
    }


def test_weight_replacement_works_from_any_configured_step() -> None:
    """Raising fastpath_edge_settle_weight in infra/ must not break the fixture
    replacements for either valid steps or invalid weights."""
    source = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    at_fifty = _replace_settle_weight(source, 50)
    assert _replace_settle_weight(at_fifty, 0) != at_fifty
    assert _replace_settle_weight(at_fifty, 101) != at_fifty
    assert _replace_settle_weight(at_fifty, -1) != at_fifty


HEARTBEAT_FIXTURE_DIR = ROOT / "tests" / "fixtures" / "heartbeat_route"


def _split_settle_and_heartbeat_url_map(
    settle_c1: int, settle_edge: int, hb_c1: int, hb_edge: int,
) -> dict:
    return {
        "hostRules": [
            {"hosts": ["trustedrouter.com", "www.trustedrouter.com"], "pathMatcher": "trusted-router-service-surfaces"},
            {"hosts": ["exchange.example"], "pathMatcher": "exchange-global"},
        ],
        "pathMatchers": [{"name": "trusted-router-service-surfaces", "pathRules": [
            {"paths": ["/v1/internal/*"], "service": "https://compute/projects/p/global/backendServices/trusted-router-control-backend"},
            {"paths": ["/internal/gateway/refund", "/v1/internal/gateway/settle", "/v1/internal/gateway/heartbeat", "/v1/internal/gateway/refund"],
             "service": "https://compute/projects/p/global/backendServices/trusted-router-control-terminal-c1-backend"},
            {"paths": ["/internal/gateway/settle"], "routeAction": {
                "timeout": {"seconds": 24},
                "weightedBackendServices": [
                    {"backendService": "https://compute/projects/p/global/backendServices/trusted-router-control-terminal-c1-backend", "weight": settle_c1},
                    {"backendService": "https://compute/projects/p/global/backendServices/tr-fastpath-edge-backend", "weight": settle_edge},
                ],
            }},
            {"paths": ["/internal/gateway/heartbeat"], "routeAction": {
                "timeout": {"seconds": 24},
                "weightedBackendServices": [
                    {"backendService": "https://compute/projects/p/global/backendServices/trusted-router-control-terminal-c1-backend", "weight": hb_c1},
                    {"backendService": "https://compute/projects/p/global/backendServices/tr-fastpath-edge-backend", "weight": hb_edge},
                ],
            }},
        ]}],
    }


def _replace_heartbeat_weight(source: str, target: int) -> str:
    uncommented = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    weights = re.findall(r"^\s*fastpath_edge_heartbeat_weight\s*=\s*(-?\d+)\s*$", uncommented, re.MULTILINE)
    assert len(weights) == 1, weights
    configured = int(weights[0], 10)
    updated, count = re.subn(
        rf"^(\s*fastpath_edge_heartbeat_weight\s*=\s*){configured}(\s*)$",
        rf"\g<1>{target}\g<2>",
        source,
        flags=re.MULTILINE,
    )
    assert count == 1
    if target != configured:
        assert updated != source
    return updated


@pytest.mark.parametrize(("c1_weight", "edge_weight"), [(100, 0), (95, 5), (50, 50), (0, 100)])
def test_live_split_heartbeat_route_stays_conclusive_at_any_weight(
    monkeypatch, capsys, c1_weight: int, edge_weight: int,
) -> None:
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    backends = {
        "trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")],
        "tr-fastpath-edge-backend": [ZONE_IG.format("us-central1-a"), ZONE_IG.format("us-central1-b")],
    }
    run = _gcloud(_split_settle_and_heartbeat_url_map(100, 0, c1_weight, edge_weight), backends)
    routes = watchdog.load_routes(run)
    assert routes == watchdog.Routes(
        "us-central1", frozenset({"trustedrouter.com", "www.trustedrouter.com"}), "us-central1", "us-central1", "us-central1",
    )
    described = {call[4] for call in run.calls if call[2] == "backend-services"}
    expected_described = (
        {"trusted-router-control-terminal-c1-backend"}
        if edge_weight == 0
        else {"trusted-router-control-terminal-c1-backend", "tr-fastpath-edge-backend"}
    )
    assert described == expected_described
    assert "::warning::" not in capsys.readouterr().out
    for path in ("/v1/internal/gateway/heartbeat", "/internal/gateway/heartbeat"):
        check = _cp("down", "europe-west4", "gateway_settle", target_url=f"https://trustedrouter.com{path}")
        assert watchdog.control_plane_region(check, routes, {"europe-west4"}) == "us-central1"


@pytest.mark.parametrize("bad_case", [
    "edge-in-other-region",
    "edge-multi-region",
    "edge-empty-backends",
    "edge-describe-error",
    "edge-describe-timeout",
    "zero-total-weight",
    "negative-weight",
    "missing-weighted-services",
    "missing-heartbeat-rule",
])
def test_unreadable_live_heartbeat_split_keeps_versioned_and_settle_usable(
    monkeypatch, capsys, bad_case: str,
) -> None:
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    url_map = _split_settle_and_heartbeat_url_map(100, 0, 50, 50)
    backends = {
        "trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")],
        "tr-fastpath-edge-backend": [ZONE_IG.format("us-central1-a"), ZONE_IG.format("us-central1-b")],
    }
    if bad_case == "edge-in-other-region":
        backends["tr-fastpath-edge-backend"] = [ZONE_IG.format("europe-west4-a")]
    elif bad_case == "edge-multi-region":
        backends["tr-fastpath-edge-backend"] = [ZONE_IG.format("us-central1-a"), ZONE_IG.format("europe-west4-a")]
    elif bad_case == "edge-empty-backends":
        backends["tr-fastpath-edge-backend"] = []
    elif bad_case == "zero-total-weight":
        url_map = _split_settle_and_heartbeat_url_map(100, 0, 0, 0)
    elif bad_case == "negative-weight":
        url_map = _split_settle_and_heartbeat_url_map(100, 0, 101, -1)
    elif bad_case == "missing-weighted-services":
        url_map["pathMatchers"][0]["pathRules"][-1]["routeAction"] = {"timeout": {"seconds": 24}}
    elif bad_case == "missing-heartbeat-rule":
        url_map["pathMatchers"][0]["pathRules"].pop()

    base_run = _gcloud(url_map, backends)
    if bad_case == "edge-describe-error":
        def run(args, **kwargs):
            if args[2] == "backend-services" and args[4] == "tr-fastpath-edge-backend":
                return subprocess.CompletedProcess(args, 1, "", "ERROR: edge backend unavailable")
            return base_run(args, **kwargs)
    elif bad_case == "edge-describe-timeout":
        def run(args, **kwargs):
            if args[2] == "backend-services" and args[4] == "tr-fastpath-edge-backend":
                raise subprocess.TimeoutExpired(args, kwargs.get("timeout", 60))
            return base_run(args, **kwargs)
    else:
        run = base_run

    routes = watchdog.load_routes(run)
    assert routes.terminal == "us-central1"
    assert routes.unversioned_settle == "us-central1"
    assert routes.unversioned_heartbeat == watchdog.UNREADABLE
    assert "unversioned heartbeat" in capsys.readouterr().out
    versioned_hb = _cp(
        "down", "europe-west4", "gateway_settle",
        target_url="https://trustedrouter.com/v1/internal/gateway/heartbeat",
    )
    assert watchdog.control_plane_region(versioned_hb, routes, {"europe-west4"}) == "us-central1"
    unversioned_hb = _cp(
        "down", "europe-west4", "gateway_settle",
        target_url="https://trustedrouter.com/internal/gateway/heartbeat",
    )
    assert watchdog.control_plane_region(unversioned_hb, routes, {"europe-west4"}) is None
    checks = [
        _cp("up", "us-central1", "gateway_authorize"),
        _cp("down", "us-central1", "gateway_settle", target_url="https://trustedrouter.com/internal/gateway/heartbeat"),
    ]
    assert watchdog.control_plane_per_region(checks, ["us-central1"], routes) == {"us-central1": "up"}
    assert "unversioned heartbeat evidence is inconclusive" in capsys.readouterr().out


@pytest.mark.parametrize("weight", [0, 1, 5, 50, 100])
def test_terraform_fixture_split_heartbeat_route_is_conclusive_at_any_weight(
    tmp_path: Path, weight: int,
) -> None:
    watchdog = _load_watchdog()
    edge_tf = tmp_path / "fastpath_edge_backend.tf"
    source = (HEARTBEAT_FIXTURE_DIR / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    edge_tf.write_text(_replace_heartbeat_weight(source, weight), encoding="utf-8")
    url_map = HEARTBEAT_FIXTURE_DIR / "control_lb_url_map.tf"
    assert watchdog.terminal_route_region(url_map_path=url_map, edge_backend_path=edge_tf) == "us-central1"
    assert watchdog.unversioned_settle_route_region(url_map_path=url_map, edge_backend_path=edge_tf) == "us-central1"
    assert watchdog.unversioned_heartbeat_route_region(url_map_path=url_map, edge_backend_path=edge_tf) == "us-central1"


def test_terraform_disabled_switch_turns_heartbeat_route_off(tmp_path: Path) -> None:
    watchdog = _load_watchdog()
    tf = tmp_path / "control_terminal_backend.tf"
    source = (ROOT / "infra" / "control_terminal_backend.tf").read_text(encoding="utf-8")
    tf.write_text(source.replace("terminal_c1_route_enabled = true", "terminal_c1_route_enabled = false"), encoding="utf-8")
    assert watchdog.unversioned_heartbeat_route_region(
        path=tf,
        url_map_path=HEARTBEAT_FIXTURE_DIR / "control_lb_url_map.tf",
        edge_backend_path=HEARTBEAT_FIXTURE_DIR / "fastpath_edge_backend.tf",
    ) is None


@pytest.mark.parametrize("bad_case", [
    "weight-over-100",
    "weight-negative",
    "node-in-other-region",
    "multi-region-control-in-split",
    "missing-heartbeat-rule",
    "missing-fastpath-file",
])
def test_terraform_unreadable_heartbeat_split_keeps_versioned_usable(
    tmp_path: Path, bad_case: str,
) -> None:
    watchdog = _load_watchdog()
    url_map = tmp_path / "control_lb_url_map.tf"
    edge_tf = tmp_path / "fastpath_edge_backend.tf"
    fastpath_tf = tmp_path / "fastpath.tf"
    url_map.write_text((HEARTBEAT_FIXTURE_DIR / "control_lb_url_map.tf").read_text(encoding="utf-8"), encoding="utf-8")
    edge_tf.write_text((HEARTBEAT_FIXTURE_DIR / "fastpath_edge_backend.tf").read_text(encoding="utf-8"), encoding="utf-8")
    fastpath_tf.write_text((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"), encoding="utf-8")
    if bad_case == "weight-over-100":
        edge_tf.write_text(_replace_heartbeat_weight(edge_tf.read_text(encoding="utf-8"), 101), encoding="utf-8")
    elif bad_case == "weight-negative":
        edge_tf.write_text(_replace_heartbeat_weight(edge_tf.read_text(encoding="utf-8"), -1), encoding="utf-8")
    elif bad_case == "node-in-other-region":
        fastpath_tf.write_text(
            _replace_changed(fastpath_tf.read_text(encoding="utf-8"), 'zone = "us-central1-b"', 'zone = "europe-west4-a"'),
            encoding="utf-8",
        )
    elif bad_case == "multi-region-control-in-split":
        raw = url_map.read_text(encoding="utf-8")
        hb_idx = raw.index('paths = ["/internal/gateway/heartbeat"]')
        updated = raw[:hb_idx] + _replace_changed(
            raw[hb_idx:],
            "backend_service = google_compute_backend_service.control_terminal_c1.id",
            'backend_service = "projects/${local.gcp_project_id}/global/backendServices/trusted-router-control-backend"',
        )
        url_map.write_text(updated, encoding="utf-8")
    elif bad_case == "missing-heartbeat-rule":
        url_map.write_text(
            _replace_changed(url_map.read_text(encoding="utf-8"), 'paths = ["/internal/gateway/heartbeat"]', 'paths = ["/other"]'),
            encoding="utf-8",
        )
    elif bad_case == "missing-fastpath-file":
        fastpath_tf = tmp_path / "missing.tf"
    assert watchdog.terminal_route_region(
        url_map_path=url_map, edge_backend_path=edge_tf, fastpath_path=fastpath_tf,
    ) == "us-central1"
    if bad_case in {"weight-over-100", "weight-negative", "multi-region-control-in-split", "missing-heartbeat-rule"}:
        assert watchdog.unversioned_settle_route_region(
            url_map_path=url_map, edge_backend_path=edge_tf, fastpath_path=fastpath_tf,
        ) == "us-central1"
    assert watchdog.unversioned_heartbeat_route_region(
        url_map_path=url_map, edge_backend_path=edge_tf, fastpath_path=fastpath_tf,
    ) == watchdog.UNREADABLE


def test_versioned_heartbeat_probe_uses_heartbeat_paths_own_rule(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    """Removing /v1/internal/gateway/heartbeat from the plain terminal rule
    while retaining /v1/internal/gateway/settle must not attribute a European
    versioned heartbeat probe to us-central1."""
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    backends = {
        "trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")],
        "trusted-router-control-terminal-eu-backend": [NEG.format("europe-west4")],
        "tr-fastpath-edge-backend": [ZONE_IG.format("us-central1-a"), ZONE_IG.format("us-central1-b")],
    }

    # Live URL map drops /v1/internal/gateway/heartbeat from the plain rule
    # while retaining /v1/internal/gateway/settle: heartbeats fall through to
    # the regional /v1/internal/* backend (monitor's own region).
    no_v1_hb = _split_settle_and_heartbeat_url_map(100, 0, 100, 0)
    plain_paths = no_v1_hb["pathMatchers"][0]["pathRules"][1]["paths"]
    plain_paths.remove("/v1/internal/gateway/heartbeat")
    live = watchdog.live_routes(_gcloud(no_v1_hb, backends))
    assert live.terminal == "us-central1"
    assert live.versioned_heartbeat is None

    eu_v1_hb = _cp(
        "down", "europe-west4", "gateway_settle",
        target_url="https://trustedrouter.com/v1/internal/gateway/heartbeat",
    )
    eu_v1_settle = _cp(
        "down", "europe-west4", "gateway_settle",
        target_url="https://trustedrouter.com/v1/internal/gateway/settle",
    )
    assert watchdog.control_plane_region(eu_v1_hb, live, {"europe-west4"}) == "europe-west4"
    assert watchdog.control_plane_region(eu_v1_settle, live, {"europe-west4"}) == "us-central1"
    checks = [
        _cp("up", "us-central1", "gateway_authorize"),
        _cp("up", "europe-west4", "gateway_authorize"),
        eu_v1_hb,
    ]
    assert watchdog.control_plane_per_region(checks, ["us-central1", "europe-west4"], live) == {
        "us-central1": "up",
        "europe-west4": "down",
    }

    # Cross-checked against infra/ (which still routes /v1 heartbeat to c1),
    # load_routes marks versioned heartbeat inconclusive rather than blaming
    # us-central1, while versioned settle remains conclusive.
    loaded = watchdog.load_routes(_gcloud(no_v1_hb, backends))
    assert loaded.terminal == "us-central1"
    assert loaded.versioned_heartbeat == watchdog.UNREADABLE
    assert "versioned heartbeat evidence is inconclusive until they agree" in capsys.readouterr().out
    assert watchdog.control_plane_region(eu_v1_hb, loaded, {"europe-west4"}) is None
    assert watchdog.control_plane_region(eu_v1_settle, loaded, {"europe-west4"}) == "us-central1"
    assert watchdog.control_plane_per_region(checks, ["us-central1", "europe-west4"], loaded) == {
        "us-central1": "up",
        "europe-west4": "up",
    }

    # A separate rule for /v1/internal/gateway/heartbeat in europe-west4 is
    # read independently from /v1/internal/gateway/settle in us-central1.
    separate_v1_hb = json.loads(json.dumps(no_v1_hb))
    separate_v1_hb["pathMatchers"][0]["pathRules"].append({
        "paths": ["/v1/internal/gateway/heartbeat"],
        "service": "https://compute/projects/p/global/backendServices/trusted-router-control-terminal-eu-backend",
    })
    separate_live = watchdog.live_routes(_gcloud(separate_v1_hb, backends))
    assert separate_live.terminal == "us-central1"
    assert separate_live.versioned_heartbeat == "europe-west4"
    us_v1_hb = _cp(
        "down", "us-central1", "gateway_settle",
        target_url="https://trustedrouter.com/v1/internal/gateway/heartbeat",
    )
    assert watchdog.control_plane_region(us_v1_hb, separate_live, {"us-central1"}) == "europe-west4"

    # Terraform also reads /v1/internal/gateway/heartbeat from its own rule.
    tf_map = tmp_path / "control_lb_url_map.tf"
    tf_map.write_text(
        _replace_changed(
            (HEARTBEAT_FIXTURE_DIR / "control_lb_url_map.tf").read_text(encoding="utf-8"),
            '"/v1/internal/gateway/heartbeat", ',
            "",
        ),
        encoding="utf-8",
    )
    assert watchdog.terminal_route_region(
        url_map_path=tf_map,
        edge_backend_path=HEARTBEAT_FIXTURE_DIR / "fastpath_edge_backend.tf",
    ) == "us-central1"
    assert watchdog.versioned_heartbeat_route_region(
        url_map_path=tf_map,
        edge_backend_path=HEARTBEAT_FIXTURE_DIR / "fastpath_edge_backend.tf",
    ) is None


@pytest.mark.parametrize("failure_kind", ["timeout", "spawn", "error", "null", "list", "not_json"])
def test_versioned_settle_backend_failure_keeps_live_url_map_and_heartbeat_evidence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, failure_kind: str,
) -> None:
    """A failed, timed-out, or non-object backend description for versioned
    settle keeps what the live URL map already gave (including independent
    heartbeat evidence), and Terraform fallback places a European versioned
    heartbeat probe where the rule does."""
    monkeypatch.delenv("TR_WATCHDOG_LIVE_ROUTES")
    watchdog = _load_watchdog()
    backends = {
        "trusted-router-control-terminal-c1-backend": [NEG.format("us-central1")],
        "trusted-router-control-terminal-eu-backend": [NEG.format("europe-west4")],
        "tr-fastpath-edge-backend": [ZONE_IG.format("us-central1-a"), ZONE_IG.format("us-central1-b")],
    }
    no_v1_hb = _split_settle_and_heartbeat_url_map(100, 0, 100, 0)
    no_v1_hb["pathMatchers"][0]["pathRules"][1]["paths"].remove("/v1/internal/gateway/heartbeat")
    base_run = _gcloud(no_v1_hb, backends)
    c1_calls = 0

    def c1_failure(args: list[str], timeout: Any) -> subprocess.CompletedProcess[str]:
        if failure_kind == "timeout":
            raise subprocess.TimeoutExpired(args, timeout)
        if failure_kind == "spawn":
            raise OSError("cannot start gcloud")
        if failure_kind == "null":
            return subprocess.CompletedProcess(args, 0, "null\n", "")
        if failure_kind == "list":
            return subprocess.CompletedProcess(args, 0, "[]\n", "")
        if failure_kind == "not_json":
            return subprocess.CompletedProcess(args, 0, "not json\n", "")
        return subprocess.CompletedProcess(args, 1, "", "ERROR: backend describe failed")

    def failing_c1(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal c1_calls
        if args[2] == "backend-services" and args[4] == "trusted-router-control-terminal-c1-backend":
            c1_calls += 1
            return c1_failure(args, kwargs.get("timeout", 60))
        return base_run(args, **kwargs)

    # live_routes keeps the read URL map: versioned settle is unreadable, while
    # versioned heartbeat keeps its regional fallback (None) and C1 is only
    # described once.
    live = watchdog.live_routes(failing_c1)
    assert c1_calls == 1
    assert live.terminal == watchdog.UNREADABLE
    assert live.unversioned_settle == watchdog.UNREADABLE
    assert live.unversioned_heartbeat == watchdog.UNREADABLE
    assert live.versioned_heartbeat is None
    assert live.hosts == frozenset({"trustedrouter.com", "www.trustedrouter.com"})

    eu_v1_hb = _cp(
        "down", "europe-west4", "gateway_settle",
        target_url="https://trustedrouter.com/v1/internal/gateway/heartbeat",
    )
    eu_v1_settle = _cp(
        "down", "europe-west4", "gateway_settle",
        target_url="https://trustedrouter.com/v1/internal/gateway/settle",
    )
    checks = [
        _cp("up", "us-central1", "gateway_authorize"),
        _cp("up", "europe-west4", "gateway_authorize"),
        eu_v1_hb,
    ]
    assert watchdog.control_plane_region(eu_v1_hb, live, {"europe-west4"}) == "europe-west4"
    assert watchdog.control_plane_region(eu_v1_settle, live, {"europe-west4"}) is None

    # Against current infra/ (which still lists /v1 heartbeat on C1),
    # load_routes must not discard the live URL map and blame us-central1.
    loaded_disagree = watchdog.load_routes(failing_c1)
    warn_disagree = capsys.readouterr().out
    assert "live URL map unreadable" not in warn_disagree
    assert loaded_disagree.terminal == watchdog.UNREADABLE
    assert loaded_disagree.versioned_heartbeat == watchdog.UNREADABLE
    assert watchdog.control_plane_region(eu_v1_hb, loaded_disagree, {"europe-west4"}) is None
    assert watchdog.control_plane_per_region(checks, ["us-central1", "europe-west4"], loaded_disagree) == {
        "us-central1": "up",
        "europe-west4": "up",
    }

    # With a separate live rule for /v1/internal/gateway/heartbeat on an EU
    # backend, C1 backend failure still preserves that EU route in live_routes.
    separate_v1_hb = json.loads(json.dumps(no_v1_hb))
    separate_v1_hb["pathMatchers"][0]["pathRules"].append({
        "paths": ["/v1/internal/gateway/heartbeat"],
        "service": "https://compute/projects/p/global/backendServices/trusted-router-control-terminal-eu-backend",
    })
    sep_base = _gcloud(separate_v1_hb, backends)

    def failing_c1_sep(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[2] == "backend-services" and args[4] == "trusted-router-control-terminal-c1-backend":
            return c1_failure(args, kwargs.get("timeout", 60))
        return sep_base(args, **kwargs)

    sep_live = watchdog.live_routes(failing_c1_sep)
    assert sep_live.terminal == watchdog.UNREADABLE
    assert sep_live.versioned_heartbeat == "europe-west4"

    # When infra/ matches the live removal of /v1/internal/gateway/heartbeat
    # from the plain rule, both C1 backend failure (live kept) and a real URL
    # map failure (Terraform fallback) place the European versioned heartbeat
    # probe in europe-west4, not us-central1.
    tf_map = tmp_path / "control_lb_url_map.tf"
    tf_map.write_text(
        _replace_changed(
            (ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8"),
            '"/v1/internal/gateway/heartbeat", ',
            "",
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(watchdog, "CONTROL_LB_URL_MAP_TF", tf_map)
    watchdog._routes_cache.clear()
    loaded_agree = watchdog.load_routes(failing_c1)
    assert "live URL map unreadable" not in capsys.readouterr().out
    assert loaded_agree.terminal == watchdog.UNREADABLE
    assert loaded_agree.versioned_heartbeat is None
    assert watchdog.control_plane_region(eu_v1_hb, loaded_agree, {"europe-west4"}) == "europe-west4"
    assert watchdog.control_plane_per_region(checks, ["us-central1", "europe-west4"], loaded_agree) == {
        "us-central1": "up",
        "europe-west4": "down",
    }

    watchdog._routes_cache.clear()
    tf_fallback = watchdog.load_routes(_gcloud(no_v1_hb, {}, fail=True))
    assert "live URL map unreadable" in capsys.readouterr().out
    assert tf_fallback.terminal == "us-central1"
    assert tf_fallback.versioned_heartbeat is None
    assert watchdog.control_plane_region(eu_v1_hb, tf_fallback, {"europe-west4"}) == "europe-west4"
    assert watchdog.control_plane_region(eu_v1_settle, tf_fallback, {"europe-west4"}) == "us-central1"
    assert watchdog.control_plane_per_region(checks, ["us-central1", "europe-west4"], tf_fallback) == {
        "us-central1": "up",
        "europe-west4": "down",
    }
