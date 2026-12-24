"""The Terraform URL map and the deploy-time renderer must route the same action paths.

The Terraform file is what `terraform apply` of infra/ writes to the live load balancer; the
Python module is what the edge scripts render. When they disagree, whichever runs last wins and
the other's paths silently fall through to the public default service (a 404 for POST-only
action routes). /token-exchange/events was missing from Terraform from 2026-10-14 to 2026-10-27.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from copy import deepcopy
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _module() -> ModuleType:
    path = ROOT / "scripts/deploy/service_surface_url_map.py"
    spec = importlib.util.spec_from_file_location("service_surface_url_map", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _terraform_rule_paths(service_suffix: str) -> list[set[str]]:
    source = (ROOT / "infra/control_lb_url_map.tf").read_text()
    matcher = source.split('name            = "trusted-router-service-surfaces"', 1)[1]
    rules = re.findall(r"path_rule \{\n(.*?)\n    \}", matcher, re.DOTALL)
    found = []
    for rule in rules:
        if f"backendServices/{service_suffix}" not in rule:
            continue
        paths_block = re.search(r"paths\s*=\s*\[(.*?)\]", rule, re.DOTALL)
        assert paths_block is not None, rule
        found.append(set(re.findall(r'"([^"]+)"', paths_block.group(1))))
    return found


def test_terraform_routes_every_action_path_the_renderer_routes() -> None:
    module = _module()
    expected = set(module.ACTIONS_PATH_PATTERNS)
    control_rules = _terraform_rule_paths("trusted-router-control-backend")
    assert control_rules, "no control-backend path rules found in infra/control_lb_url_map.tf"
    terraform_actions = [rule for rule in control_rules if "/token-exchange/brief" in rule]
    assert len(terraform_actions) == 1, control_rules
    assert terraform_actions[0] == expected, (
        f"Terraform actions rule {sorted(terraform_actions[0])} != renderer {sorted(expected)}"
    )


def test_terraform_routes_every_public_path_the_renderer_routes() -> None:
    module = _module()
    expected = set(module.PUBLIC_PATH_PATTERNS)
    public_rules = _terraform_rule_paths("trusted-router-public-backend")
    assert any(rule == expected for rule in public_rules), (
        f"no Terraform public rule equals the renderer list {sorted(expected)}; found {public_rules}"
    )


BASE_COMMIT = "5f6d67c3b0f42aa5081237669c08cc0af11f341e"


def test_terraform_font_paths_survive_a_service_deploy() -> None:
    module = _module()
    paths = [f"/static/fonts/pelikan-v1/{f}" for f in json.loads((ROOT / "infra/pelikan-v1.json").read_text())]
    assert len(paths) == 8 and all(p.endswith(".woff2") for p in paths)
    rule = {"paths": paths, "service": BASE_LINK.replace("backendServices", "backendBuckets") + "licensed-webfonts"}
    live = _render(module)
    assert rule not in live["pathMatchers"][0]["pathRules"]
    live["pathMatchers"][0]["pathRules"].append(rule)
    assert rule in _render(module, live)["pathMatchers"][0]["pathRules"]
    rule["paths"] = paths + ["/static/fonts/pelikan-v1/*"]
    with pytest.raises(ValueError, match="unexpected licensed font route"):
        _render(module, live)


# Exact bytes from BASE_COMMIT; .txt keeps frozen code out of lint/collection.
BASE_FIXTURES = {
    "scripts/deploy/service_surface_url_map.py": (
        "base_service_surface_url_map.py.txt",
        "9ecf8df52b2b967c5f9d5bd962934dd481d5154b9740b9a497cf792642d150ed",
    ),
}
TERMINAL_PATHS = {
    "/internal/gateway/settle", "/internal/gateway/heartbeat", "/internal/gateway/refund",
    "/v1/internal/gateway/settle", "/v1/internal/gateway/heartbeat", "/v1/internal/gateway/refund",
}
BASE_LINK = "projects/quill-cloud-proxy/global/backendServices/"
CONTROL = BASE_LINK + "trusted-router-control-backend"


def _base_source(path: str) -> str:
    filename, checksum = BASE_FIXTURES[path]
    data = (ROOT / "tests/fixtures/terminal-route" / filename).read_bytes()
    assert hashlib.sha256(data).hexdigest() == checksum, f"base fixture checksum mismatch: {BASE_COMMIT}:{path}"
    return data.decode("utf-8")


@pytest.mark.parametrize("path", BASE_FIXTURES)
def test_frozen_base_fixture_checksum(path: str) -> None:
    _base_source(path)


def _switch(module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    config = tmp_path / "terminal.tf"
    config.write_text("locals {\n  terminal_c1_route_enabled = " + str(enabled).lower() + "\n}\n")
    monkeypatch.setattr(module, "TERMINAL_CONFIG", config)


def _render(module: ModuleType, existing=None, internal=CONTROL, gateway=None):
    return module.rewrite_url_map(
        existing or {"defaultService": CONTROL}, BASE_LINK + "trusted-router-public-backend",
        CONTROL, CONTROL, internal, ["trustedrouter.com"], gateway_backend=gateway,
    )


def test_terminal_route_switch_is_on() -> None:
    # Independent raw-source pin: do not trust the renderer to verify itself.
    # Switched on 2026-11-03 (Joseph approved routing terminals to us-central1).
    source = (ROOT / "infra/control_terminal_backend.tf").read_text()
    assert re.findall(r"\blocals\s*\{[^{}]*\}", source) == [
        "locals {\n  terminal_c1_route_enabled = true\n}",
    ]
    assert _module().terminal_route_enabled() is True


@pytest.mark.parametrize("assignment", ["", "1", '"false"', "False", "true + false",
    "false\nterminal_c1_route_enabled = true", "false\nterminal_c1_route_enabled = 1"])
def test_terminal_switch_rejects_malformed_or_duplicate_assignments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, assignment: str,
) -> None:
    module = _module()
    config = tmp_path / "bad.tf"
    config.write_text("locals {\n  terminal_c1_route_enabled = " + assignment + "\n}\n")
    monkeypatch.setattr(module, "TERMINAL_CONFIG", config)
    with pytest.raises(ValueError, match="exactly one"):
        _render(module)


@pytest.mark.parametrize(("source", "expected"), [
    pytest.param("/*\nterminal_c1_route_enabled = false\n*/\n"
                 "locals { terminal_c1_route_enabled = true }", True, id="block-comment"),
    pytest.param("locals { terminal_c1_route_enabled = true }", True, id="inline-true"),
    pytest.param("# terminal_c1_route_enabled = true\n"
                 "locals { terminal_c1_route_enabled = false // active\n}", False, id="line-comments"),
    pytest.param("locals { /* disabled example */ terminal_c1_route_enabled = true # active\n}",
                 True, id="inline-comments"),
    pytest.param("locals { terminal_c1_route_enabled = false }\n"
                 'resource "example" "example" { url = "https://example.com/#/*escaped\\\"*/" }',
                 False, id="comment-markers-in-string"),
])
def test_terminal_switch_reads_active_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, expected: bool,
) -> None:
    module = _module()
    config = tmp_path / "active.tf"
    config.write_text(source)
    monkeypatch.setattr(module, "TERMINAL_CONFIG", config)
    assert module.terminal_route_enabled() is expected


@pytest.mark.parametrize("source", [
    pytest.param("/* terminal_c1_route_enabled = false */", id="only-block-comment"),
    pytest.param("# terminal_c1_route_enabled = false\n// terminal_c1_route_enabled = true", id="only-line-comments"),
    pytest.param("terminal_c1_route_enabled = false", id="outside-locals"),
    pytest.param("locals { terminal_c1_route_enabled = false }\nlocals { other = true }", id="two-locals"),
    pytest.param("locals { terminal_c1_route_enabled = false other = true }", id="other-local"),
    pytest.param('resource "example" "example" { locals { terminal_c1_route_enabled = true } }', id="nested-locals"),
    pytest.param('locals { terminal_c1_route_enabled = false }\nvalue = "terminal_c1_route_enabled"', id="string-name"),
    pytest.param('locals { terminal_c1_route_enabled = false }\nvalue = "// terminal_c1_route_enabled"', id="string-line-comment"),
    pytest.param('locals { terminal_c1_route_enabled = false }\nvalue = "/* terminal_c1_route_enabled */"', id="string-block-comment"),
    pytest.param('locals { terminal_c1_route_enabled = false }\nvalue = local.terminal_c1_route_enabled', id="extra-reference"),
    pytest.param('locals { terminal_c1_route_enabled = false }\n/* unfinished', id="unclosed-comment"),
    pytest.param('locals { terminal_c1_route_enabled = false }\nvalue = "unfinished', id="unclosed-string"),
    pytest.param('locals { terminal_c1_route_enabled = false }\nvalue = <<EOF\ntext\nEOF', id="heredoc"),
])
def test_terminal_switch_refuses_unsupported_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    module = _module()
    config = tmp_path / "unsupported.tf"
    config.write_text(source)
    monkeypatch.setattr(module, "TERMINAL_CONFIG", config)
    with pytest.raises(ValueError, match="exactly one"):
        module.terminal_route_enabled()


def _terminal_dynamics(source: str) -> list[re.Match[str]]:
    matcher = source.split('name            = "trusted-router-service-surfaces"', 1)[1]
    matcher = matcher.split('\n  }\n', 1)[0]
    matches = list(re.finditer(r'^    dynamic "path_rule" \{\n(.*?)^    \}', matcher, re.MULTILINE | re.DOTALL))
    assert len(matches) == 2
    for match in matches:
        assert 'for_each = local.terminal_c1_route_enabled ? [1] : []' in match[1]
    return matches


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("surface", ["production", "internal", "gateway"])
def test_terminal_rule_parity_paths_backends_and_plain_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool, surface: str,
) -> None:
    module = _module()
    _switch(module, tmp_path, monkeypatch, enabled)
    source = (ROOT / "infra/control_lb_url_map.tf").read_text()
    uncommented = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    plain_dynamic, settle_dynamic = _terminal_dynamics(uncommented)
    # Evaluate the plain terminal block's only two content attributes;
    # additional route actions or policy attributes fail the complete match.
    content = re.fullmatch(
        r'\s*for_each = local\.terminal_c1_route_enabled \? \[1\] : \[\]\s*content \{\s*'
        r'paths\s*=\s*\[(.*?)\]\s*service\s*=\s*google_compute_backend_service\.control_terminal_c1\.id\s*\}\s*',
        plain_dynamic[1], re.DOTALL,
    )
    assert content is not None, "Plain terminal rule must have only paths and service"
    plain_paths = set(re.findall(r'"([^"]+)"', content[1]))
    assert plain_paths == set(module.PLAIN_TERMINAL_PATH_PATTERNS)
    # Evaluate the weighted settle block's exact shape: unversioned settle only,
    # explicit 24 s timeout, weighted between control_terminal_c1 and fastpath_edge.
    settle_match = re.fullmatch(
        r'\s*for_each = local\.terminal_c1_route_enabled \? \[1\] : \[\]\s*content \{\s*'
        r'paths\s*=\s*\["/internal/gateway/settle"\]\s*'
        r'route_action \{\s*'
        r'timeout \{\s*seconds\s*=\s*24\s*\}\s*'
        r'weighted_backend_services \{\s*'
        r'backend_service\s*=\s*google_compute_backend_service\.control_terminal_c1\.id\s*'
        r'weight\s*=\s*100 - local\.fastpath_edge_settle_weight\s*\}\s*'
        r'weighted_backend_services \{\s*'
        r'backend_service\s*=\s*google_compute_backend_service\.fastpath_edge\.id\s*'
        r'weight\s*=\s*local\.fastpath_edge_settle_weight\s*\}\s*'
        r'\}\s*\}\s*',
        settle_dynamic[1], re.DOTALL,
    )
    assert settle_match is not None, settle_dynamic[1]
    assert plain_paths | {module.SETTLE_PATH} == set(module.TERMINAL_PATH_PATTERNS) == TERMINAL_PATHS
    resource = (ROOT / "infra/control_terminal_backend.tf").read_text()
    name = re.search(r'^  name\s*=\s*"([^"]+)"', resource, re.MULTILINE)
    assert name is not None
    assert name[1] == module.TERMINAL_BACKEND_NAME
    expected_link = BASE_LINK + name[1]
    assert module.terminal_backend_link(CONTROL) == expected_link
    edge_resource = (ROOT / "infra/fastpath_edge_backend.tf").read_text()
    edge_block = edge_resource[edge_resource.index('resource "google_compute_backend_service" "fastpath_edge"'):]
    edge_name = re.search(r'^  name\s*=\s*"([^"]+)"', edge_block, re.MULTILINE)
    assert edge_name is not None
    assert edge_name[1] == module.EDGE_BACKEND_NAME
    assert module.edge_backend_link(CONTROL) == BASE_LINK + edge_name[1]
    internal = "internal-backend" if surface == "internal" else CONTROL
    gateway = "gateway-backend" if surface == "gateway" else None
    emitted = _render(module, internal=internal, gateway=gateway)
    rules = emitted["pathMatchers"][0]["pathRules"]
    terminals = [r for r in rules if set(r["paths"]) & TERMINAL_PATHS]
    assert terminals == ([{"paths": list(module.TERMINAL_PATH_PATTERNS), "service": expected_link}] if enabled else [])
    from tests.test_internal_surface_edge import _resolve_backend
    for path in TERMINAL_PATHS:
        assert _resolve_backend(emitted, "trustedrouter.com", path) == (
            expected_link if enabled else gateway or internal
        )


@pytest.mark.parametrize("shape", ["production", "internal", "gateway", "authorize"])
def test_disabled_renderer_differential_against_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str,
) -> None:
    path = tmp_path / "base_renderer.py"
    path.write_text(_base_source("scripts/deploy/service_surface_url_map.py"))
    spec = importlib.util.spec_from_file_location("base_renderer", path)
    assert spec is not None and spec.loader is not None
    base = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(base)
    module = _module()
    _switch(module, tmp_path, monkeypatch, False)
    internal = "internal-backend" if shape == "internal" else CONTROL
    gateway = "gateway-backend" if shape == "gateway" else None
    live = _render(base, internal=internal, gateway=gateway)
    authorize = {"paths": ["/internal/gateway/authorize"], "routeAction": {
        "timeout": {"seconds": 24}, "weightedBackendServices": [
            {"backendService": CONTROL, "weight": 0},
            {"backendService": BASE_LINK + "tr-fastpath-edge-backend", "weight": 100},
        ],
    }}
    if shape == "authorize":
        live["pathMatchers"][0]["pathRules"].append(authorize)
    expected = _render(base, deepcopy(live), internal, gateway)
    actual = _render(module, deepcopy(live), internal, gateway)
    expected_control = next(r for r in expected["pathMatchers"][0]["pathRules"] if "/v1" in r["paths"])
    assert "/trust/control-plane.json" not in expected_control["paths"]
    expected_control["paths"].insert(0, "/trust/control-plane.json")
    assert any("/trust/control-plane.json" in rule
               for rule in _terraform_rule_paths("trusted-router-control-backend"))
    assert "/earnings" not in expected_control["paths"]
    index = expected_control["paths"].index("/user-models/*") + 1
    expected_control["paths"][index:index] = ["/earnings", "/earnings/*"]
    assert "/pool/orders" not in expected_control["paths"]
    index = expected_control["paths"].index("/payouts/*") + 1
    expected_control["paths"][index:index] = ["/pool/orders"]
    assert not {"/requests", "/requests/*"} & set(expected_control["paths"])
    index = expected_control["paths"].index("/activity") + 1
    expected_control["paths"][index:index] = ["/requests", "/requests/*"]
    expected_public = next(r for r in expected["pathMatchers"][0]["pathRules"] if "/v1/embeddings/models" in r["paths"])
    assert "/v1/rerank/models" not in expected_public["paths"]
    index = expected_public["paths"].index("/v1/embeddings/models") + 1
    expected_public["paths"][index:index] = ["/v1/rerank/models"]
    if shape == "authorize":
        # Base 5f6d67c3b drops authorize. Raw equality here conflicts with the
        # explicit ruling to retain the PR's authorize preservation. Expose and
        # constrain this exception, rather than disguising a patched base.
        assert authorize not in expected["pathMatchers"][0]["pathRules"]
        assert actual != expected
        expected["pathMatchers"][0]["pathRules"].append(authorize)
    assert actual == expected


def test_earnings_aliases_route_to_control_in_both_renderers() -> None:
    from tests.test_internal_surface_edge import _resolve_backend

    rendered = _render(_module())
    for path in ("/earnings", "/earnings/transfer"):
        assert _resolve_backend(rendered, "trustedrouter.com", path) == CONTROL
    assert any({"/earnings", "/earnings/*"} <= rule
               for rule in _terraform_rule_paths("trusted-router-control-backend"))


@pytest.mark.parametrize("enabled", [False, True])
def test_request_billing_aliases_route_to_control_in_both_renderers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    from tests.test_internal_surface_edge import _resolve_backend

    module = _module()
    _switch(module, tmp_path, monkeypatch, enabled)
    rendered = _render(module, internal="internal-backend", gateway="gateway-backend")
    for prefix in ("", "/v1"):
        path = prefix + "/requests/rlog_00112233445566778899aabbccddeeff/billing"
        assert _resolve_backend(rendered, "trustedrouter.com", path) == CONTROL
    assert any({"/requests", "/requests/*", "/v1", "/v1/*"} <= rule
               for rule in _terraform_rule_paths("trusted-router-control-backend"))


@pytest.mark.parametrize("enabled", [False, True])
def test_renderer_preserves_live_authorize_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    module = _module()
    _switch(module, tmp_path, monkeypatch, enabled)
    authorize = {
        "paths": ["/internal/gateway/authorize"],
        "routeAction": {
            "timeout": {"seconds": 24},
            "weightedBackendServices": [
                {"backendService": "control", "weight": 0},
                {"backendService": "edge", "weight": 100},
            ],
        },
    }
    live = {
        "defaultService": "control",
        "pathMatchers": [{"name": module._MATCHER_NAME, "pathRules": [authorize]}],
    }
    rendered = module.rewrite_url_map(live, "public", "control", "control", "internal", ["trustedrouter.com"])
    assert authorize in rendered["pathMatchers"][0]["pathRules"]
    assert module.existing_gateway_backend(rendered) is None


@pytest.mark.parametrize("enabled", [False, True])
def test_terminal_override_with_extra_key_is_never_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    module = _module()
    # Test the unknown rule itself, not an accidental duplicate of a rule
    # emitted while constructing the live fixture with the committed switch.
    _switch(module, tmp_path, monkeypatch, False)
    live = _render(module)
    _switch(module, tmp_path, monkeypatch, enabled)
    live["pathMatchers"][0]["pathRules"].append({
        "paths": list(module.TERMINAL_PATH_PATTERNS),
        "service": module.terminal_backend_link(CONTROL),
        "description": "operator-owned",
    })
    with pytest.raises(ValueError, match="ambiguous billing override"):
        _render(module, live)


def test_rerank_catalog_routes_to_public_and_post_stays_control() -> None:
    from tests.test_internal_surface_edge import _resolve_backend

    rendered = _render(_module())
    for path in ("/rerank/models", "/v1/rerank/models"):
        assert _resolve_backend(rendered, "trustedrouter.com", path) == BASE_LINK + "trusted-router-public-backend"
    for path in ("/rerank", "/v1/rerank"):
        assert _resolve_backend(rendered, "trustedrouter.com", path) == CONTROL
    assert any("/v1/rerank/models" in rule
               for rule in _terraform_rule_paths("trusted-router-public-backend"))


@pytest.mark.parametrize("enabled", [False, True])
def test_pool_orders_aliases_route_to_control_in_both_renderers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    from tests.test_internal_surface_edge import _resolve_backend

    module = _module()
    _switch(module, tmp_path, monkeypatch, enabled)
    rendered = _render(module, internal="internal-backend", gateway="gateway-backend")
    for prefix in ("", "/v1"):
        path = prefix + "/pool/orders"
        assert _resolve_backend(rendered, "trustedrouter.com", path) == CONTROL
    # Only the orders list goes to the control service. "/pool" itself and
    # anything else under it stay where an unlisted path goes.
    unlisted = _resolve_backend(rendered, "trustedrouter.com", "/no-such-page")
    assert unlisted != CONTROL
    for path in ("/pool", "/pool/", "/pool/other", "/pool/orders/x"):
        assert _resolve_backend(rendered, "trustedrouter.com", path) == unlisted
    assert any({"/pool/orders", "/v1", "/v1/*"} <= rule
               for rule in _terraform_rule_paths("trusted-router-control-backend"))


def _split_terminal_rule(
    path: str,
    terminal_weight: int = 100,
    edge_weight: int = 0,
    *,
    timeout: dict[str, object] | None = None,
    reverse: bool = False,
    zero_left_out: bool = True,
) -> dict[str, object]:
    entries: list[dict[str, object]] = [
        {"backendService": BASE_LINK + "trusted-router-control-terminal-c1-backend", "weight": terminal_weight},
        {"backendService": BASE_LINK + "tr-fastpath-edge-backend", "weight": edge_weight},
    ]
    if zero_left_out:  # as the live map is read
        entries = [{key: value for key, value in entry.items() if value != 0} for entry in entries]
    if reverse:
        entries.reverse()
    return {
        "paths": [path],
        "routeAction": {
            "timeout": {"seconds": 24} if timeout is None else timeout,
            "weightedBackendServices": entries,
        },
    }


def _split_settle_rule(
    terminal_weight: int = 100,
    edge_weight: int = 0,
    *,
    timeout: dict[str, object] | None = None,
    reverse: bool = False,
    zero_left_out: bool = True,
) -> dict[str, object]:
    return _split_terminal_rule(
        "/internal/gateway/settle",
        terminal_weight,
        edge_weight,
        timeout=timeout,
        reverse=reverse,
        zero_left_out=zero_left_out,
    )


def _webfonts_rule() -> dict[str, object]:
    paths = [
        f"/static/fonts/pelikan-v1/{name}"
        for name in json.loads((ROOT / "infra/pelikan-v1.json").read_text(encoding="utf-8"))
    ]
    return {
        "paths": paths,
        "service": BASE_LINK.replace("backendServices", "backendBuckets") + "licensed-webfonts",
    }


def _live_map_with_tests(
    module: ModuleType, *, split: bool, settle_rule: dict[str, object] | None = None,
) -> dict[str, object]:
    terminal_link = BASE_LINK + module.TERMINAL_BACKEND_NAME
    authorize = {
        "paths": ["/internal/gateway/authorize"],
        "routeAction": {
            "timeout": {"seconds": 24},
            "weightedBackendServices": [
                {"backendService": CONTROL, "weight": 0},
                {"backendService": BASE_LINK + module.EDGE_BACKEND_NAME, "weight": 100},
            ],
        },
    }
    webfonts = _webfonts_rule()
    live = {
        "defaultService": BASE_LINK + "trusted-router-public-backend",
        "pathMatchers": [{
            "name": module._MATCHER_NAME,
            "defaultService": BASE_LINK + "trusted-router-public-backend",
            "pathRules": [
                {"paths": list(module.PUBLIC_PATH_PATTERNS), "service": BASE_LINK + "trusted-router-public-backend"},
                {"paths": list(module.ACTIONS_PATH_PATTERNS), "service": CONTROL},
                {"paths": list(module.CONTROL_PATH_PATTERNS), "service": CONTROL},
                {"paths": list(module.INTERNAL_PATH_PATTERNS), "service": CONTROL},
            ],
        }],
        "tests": [
            {"host": "trustedrouter.com", "path": "/internal/gateway/authorize", "service": BASE_LINK + module.EDGE_BACKEND_NAME},
            {"host": "trustedrouter.com", "path": "/internal/gateway/settle", "service": terminal_link},
            {"host": "trustedrouter.com", "path": "/v1/internal/gateway/settle", "service": CONTROL},
            {"host": "trustedrouter.com", "path": "/internal/gateway/heartbeat", "service": CONTROL},
            {"host": "trustedrouter.com", "path": "/v1/internal/gateway/refund", "service": CONTROL},
        ],
    }
    rules = live["pathMatchers"][0]["pathRules"]
    if split:
        rules.append({"paths": list(module.PLAIN_TERMINAL_PATH_PATTERNS), "service": terminal_link})
        rules.append(authorize)
        rules.append(webfonts)
        rules.append(_split_settle_rule() if settle_rule is None else settle_rule)
    else:
        rules.append({"paths": list(module.TERMINAL_PATH_PATTERNS), "service": terminal_link})
        rules.append(authorize)
        rules.append(webfonts)
    return live


def test_rollout_between_merge_and_apply_keeps_six_path_plain_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before Terraform applies the split, the live map holds one plain rule
    with all six paths. A rollout must keep every rule in Terraform order,
    create no split of its own, and keep every terminal map test pointing at c1."""
    module = _module()
    _switch(module, tmp_path, monkeypatch, True)
    live = _live_map_with_tests(module, split=False)
    rendered = _render(module, deepcopy(live))
    rules = rendered["pathMatchers"][0]["pathRules"]
    terminal_link = BASE_LINK + module.TERMINAL_BACKEND_NAME
    assert rules == live["pathMatchers"][0]["pathRules"]
    tests_by_path = {entry["path"]: entry["service"] for entry in rendered["tests"]}
    assert tests_by_path["/internal/gateway/settle"] == terminal_link
    assert tests_by_path["/v1/internal/gateway/settle"] == terminal_link
    assert tests_by_path["/internal/gateway/heartbeat"] == terminal_link
    assert tests_by_path["/v1/internal/gateway/refund"] == terminal_link
    assert tests_by_path["/internal/gateway/authorize"] == BASE_LINK + module.EDGE_BACKEND_NAME


@pytest.mark.parametrize("zero_left_out", [True, False], ids=["zero-left-out", "zero-written"])
@pytest.mark.parametrize(
    ("terminal_weight", "edge_weight", "timeout", "reverse"),
    [
        (100, 0, {"seconds": 24}, False),
        (95, 5, {"seconds": "24"}, False),
        (50, 50, {"seconds": 24, "nanos": 0}, True),
        (0, 100, {"seconds": "24", "nanos": 0}, False),
    ],
)
def test_rollout_after_apply_preserves_split_settle_weights_and_tests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_weight: int,
    edge_weight: int,
    timeout: dict[str, object],
    reverse: bool,
    zero_left_out: bool,
) -> None:
    """After Terraform applies the split, a rollout keeps every rule in exact
    Terraform order (plain terminals at 4, authorize at 5, webfonts at 6,
    weighted settle at 7), leaves the settle map test untouched, and points the
    other five tests at c1."""
    module = _module()
    _switch(module, tmp_path, monkeypatch, True)
    settle_rule = _split_settle_rule(
        terminal_weight, edge_weight, timeout=timeout, reverse=reverse, zero_left_out=zero_left_out,
    )
    live = _live_map_with_tests(module, split=True, settle_rule=settle_rule)
    settle_test_service = BASE_LINK + (module.EDGE_BACKEND_NAME if edge_weight == 100 else module.TERMINAL_BACKEND_NAME)
    live["tests"][1]["service"] = settle_test_service
    rendered = _render(module, deepcopy(live))
    rules = rendered["pathMatchers"][0]["pathRules"]
    terminal_link = BASE_LINK + module.TERMINAL_BACKEND_NAME
    assert rules == live["pathMatchers"][0]["pathRules"]
    tests_by_path = {entry["path"]: entry["service"] for entry in rendered["tests"]}
    assert tests_by_path["/internal/gateway/settle"] == settle_test_service
    assert tests_by_path["/v1/internal/gateway/settle"] == terminal_link
    assert tests_by_path["/internal/gateway/heartbeat"] == terminal_link
    assert tests_by_path["/v1/internal/gateway/refund"] == terminal_link
    assert tests_by_path["/internal/gateway/authorize"] == BASE_LINK + module.EDGE_BACKEND_NAME


def test_rollout_with_terminal_switch_off_discards_split_pair_and_restores_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    _switch(module, tmp_path, monkeypatch, False)
    live = _live_map_with_tests(module, split=True, settle_rule=_split_settle_rule(50, 50))
    rendered = _render(module, deepcopy(live), internal="internal-backend")
    rules = rendered["pathMatchers"][0]["pathRules"]
    authorize = live["pathMatchers"][0]["pathRules"][5]
    assert rules == [
        {"paths": list(module.PUBLIC_PATH_PATTERNS), "service": BASE_LINK + "trusted-router-public-backend"},
        {"paths": list(module.ACTIONS_PATH_PATTERNS), "service": CONTROL},
        {"paths": list(module.CONTROL_PATH_PATTERNS), "service": CONTROL},
        {"paths": list(module.INTERNAL_PATH_PATTERNS), "service": "internal-backend"},
        authorize,
        _webfonts_rule(),
    ]
    tests_by_path = {entry["path"]: entry["service"] for entry in rendered["tests"]}
    for path in ("/internal/gateway/settle", "/v1/internal/gateway/settle", "/internal/gateway/heartbeat", "/v1/internal/gateway/refund"):
        assert tests_by_path[path] == "internal-backend"
    assert tests_by_path["/internal/gateway/authorize"] == BASE_LINK + module.EDGE_BACKEND_NAME


@pytest.mark.parametrize(
    "bad_case",
    [
        "plain-five-without-settle",
        "settle-without-plain-five",
        "plain-six-with-settle",
        "multi-region-control-backend",
        "short-backend-name",
        "duplicate-backend",
        "a-backend-again",
        "zero-weight-of-another-project",
        "zero-weight-of-another-project-beside-the-edge",
        "weights-under-100",
        "weights-over-100",
        "negative-weight",
        "bool-weight",
        "float-weight",
        "false-weight",
        "float-zero-weight",
        "no-weights",
        "null-weight",
        "weight-without-backend",
        "wrong-timeout",
        "nonzero-nanos",
        "missing-timeout",
        "extra-rule-key",
        "extra-action-key",
        "extra-weight-key",
        "extra-key-without-weight",
        "service-and-action",
        "v1-settle-split",
        "plain-settle-beside-plain-five",
        "duplicate-settle-split",
        "edge-on-other-path",
    ],
)
def test_renderer_refuses_unknown_or_malformed_settle_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_case: str,
) -> None:
    module = _module()
    _switch(module, tmp_path, monkeypatch, True)
    live = _live_map_with_tests(module, split=True)
    rules = live["pathMatchers"][0]["pathRules"]
    settle_rule = rules[-1]
    plain_five = next(r for r in rules if r.get("service") == BASE_LINK + module.TERMINAL_BACKEND_NAME)
    if bad_case == "plain-five-without-settle":
        rules.pop()
    elif bad_case == "settle-without-plain-five":
        rules.remove(plain_five)
    elif bad_case == "plain-six-with-settle":
        plain_five["paths"] = list(module.TERMINAL_PATH_PATTERNS)
    elif bad_case == "multi-region-control-backend":
        settle_rule["routeAction"]["weightedBackendServices"][0]["backendService"] = CONTROL
    elif bad_case == "short-backend-name":
        settle_rule["routeAction"]["weightedBackendServices"][1]["backendService"] = module.EDGE_BACKEND_NAME
    elif bad_case == "duplicate-backend":
        settle_rule["routeAction"]["weightedBackendServices"][1]["backendService"] = (
            BASE_LINK + module.TERMINAL_BACKEND_NAME
        )
    elif bad_case == "a-backend-again":
        weighted = settle_rule["routeAction"]["weightedBackendServices"]
        weighted.append({"backendService": weighted[1]["backendService"]})
    elif bad_case == "zero-weight-of-another-project":
        entry = settle_rule["routeAction"]["weightedBackendServices"][1]
        entry.pop("weight", None)
        entry["backendService"] = entry["backendService"].replace("/quill-cloud-proxy/", "/another/")
        assert "/another/" in entry["backendService"]
    elif bad_case == "zero-weight-of-another-project-beside-the-edge":
        terminal, edge = settle_rule["routeAction"]["weightedBackendServices"]
        del terminal["weight"]
        terminal["backendService"] = terminal["backendService"].replace("/quill-cloud-proxy/", "/another/")
        assert "/another/" in terminal["backendService"]
        edge["weight"] = 100
    elif bad_case == "weights-under-100":
        settle_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 99
    elif bad_case == "weights-over-100":
        settle_rule["routeAction"]["weightedBackendServices"][1]["weight"] = 1
    elif bad_case == "negative-weight":
        settle_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 101
        settle_rule["routeAction"]["weightedBackendServices"][1]["weight"] = -1
    elif bad_case == "bool-weight":
        settle_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 99
        settle_rule["routeAction"]["weightedBackendServices"][1]["weight"] = True
    elif bad_case == "float-weight":
        settle_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 50.0
        settle_rule["routeAction"]["weightedBackendServices"][1]["weight"] = 50
    elif bad_case in ("false-weight", "float-zero-weight"):
        settle_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 100
        settle_rule["routeAction"]["weightedBackendServices"][1]["weight"] = False if bad_case == "false-weight" else 0.0
    elif bad_case == "no-weights":
        del settle_rule["routeAction"]["weightedBackendServices"][0]["weight"]
    elif bad_case == "null-weight":
        settle_rule["routeAction"]["weightedBackendServices"][1]["weight"] = None
    elif bad_case == "weight-without-backend":
        settle_rule["routeAction"]["weightedBackendServices"][1] = {"weight": 0}
    elif bad_case == "wrong-timeout":
        settle_rule["routeAction"]["timeout"]["seconds"] = 8
    elif bad_case == "nonzero-nanos":
        settle_rule["routeAction"]["timeout"]["nanos"] = 1
    elif bad_case == "missing-timeout":
        del settle_rule["routeAction"]["timeout"]
    elif bad_case == "extra-rule-key":
        settle_rule["description"] = "operator-owned"
    elif bad_case == "extra-action-key":
        settle_rule["routeAction"]["retryPolicy"] = {"numRetries": 1}
    elif bad_case == "extra-weight-key":
        settle_rule["routeAction"]["weightedBackendServices"][0]["headerAction"] = {}
    elif bad_case == "extra-key-without-weight":
        entry = settle_rule["routeAction"]["weightedBackendServices"][1]
        entry.pop("weight", None)
        entry["headerAction"] = {}
    elif bad_case == "service-and-action":
        settle_rule["service"] = BASE_LINK + module.TERMINAL_BACKEND_NAME
    elif bad_case == "v1-settle-split":
        settle_rule["paths"] = ["/v1/internal/gateway/settle"]
    elif bad_case == "plain-settle-beside-plain-five":
        rules[-1] = {"paths": ["/internal/gateway/settle"], "service": BASE_LINK + module.TERMINAL_BACKEND_NAME}
    elif bad_case == "duplicate-settle-split":
        rules.append(deepcopy(settle_rule))
    elif bad_case == "edge-on-other-path":
        rules.append({"paths": ["/other"], "service": BASE_LINK + module.EDGE_BACKEND_NAME})
    with pytest.raises(ValueError, match="ambiguous billing override"):
        _render(module, live)


def test_heartbeat_route_fixture_matches_expected_terraform_shape() -> None:
    module = _module()
    source = (ROOT / "tests/fixtures/heartbeat_route/control_lb_url_map.tf").read_text(encoding="utf-8")
    uncommented = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    matcher = uncommented.split('name            = "trusted-router-service-surfaces"', 1)[1].split("\n  }\n", 1)[0]
    dynamics = list(re.finditer(r'^    dynamic "path_rule" \{\n(.*?)^    \}', matcher, re.MULTILINE | re.DOTALL))
    assert len(dynamics) == 3
    plain_dynamic, settle_dynamic, heartbeat_dynamic = dynamics
    content = re.fullmatch(
        r'\s*for_each = local\.terminal_c1_route_enabled \? \[1\] : \[\]\s*content \{\s*'
        r'paths\s*=\s*\[(.*?)\]\s*service\s*=\s*google_compute_backend_service\.control_terminal_c1\.id\s*\}\s*',
        plain_dynamic[1], re.DOTALL,
    )
    assert content is not None, "Plain terminal rule must have only paths and service"
    plain_paths = set(re.findall(r'"([^"]+)"', content[1]))
    assert plain_paths == {
        "/internal/gateway/refund",
        "/v1/internal/gateway/settle",
        "/v1/internal/gateway/heartbeat",
        "/v1/internal/gateway/refund",
    }
    for block, path, weight_local in (
        (settle_dynamic[1], module.SETTLE_PATH, "fastpath_edge_settle_weight"),
        (heartbeat_dynamic[1], module.HEARTBEAT_PATH, "fastpath_edge_heartbeat_weight"),
    ):
        matched = re.fullmatch(
            r'\s*for_each = local\.terminal_c1_route_enabled \? \[1\] : \[\]\s*content \{\s*'
            rf'paths\s*=\s*\["{re.escape(path)}"\]\s*'
            r'route_action \{\s*'
            r'timeout \{\s*seconds\s*=\s*24\s*\}\s*'
            r'weighted_backend_services \{\s*'
            r'backend_service\s*=\s*google_compute_backend_service\.control_terminal_c1\.id\s*'
            rf'weight\s*=\s*100 - local\.{weight_local}\s*\}}\s*'
            r'weighted_backend_services \{\s*'
            r'backend_service\s*=\s*google_compute_backend_service\.fastpath_edge\.id\s*'
            rf'weight\s*=\s*local\.{weight_local}\s*\}}\s*'
            r'\}\s*\}\s*',
            block, re.DOTALL,
        )
        assert matched is not None, (path, block)
    assert plain_paths | {module.SETTLE_PATH, module.HEARTBEAT_PATH} == set(module.TERMINAL_PATH_PATTERNS) == TERMINAL_PATHS


@pytest.mark.parametrize("with_settle_split", [True, False], ids=["settle-and-heartbeat", "heartbeat-only"])
@pytest.mark.parametrize("zero_left_out", [True, False], ids=["zero-left-out", "zero-written"])
@pytest.mark.parametrize(
    ("terminal_weight", "edge_weight", "timeout", "reverse"),
    [
        (100, 0, {"seconds": 24}, False),
        (95, 5, {"seconds": "24"}, False),
        (50, 50, {"seconds": 24, "nanos": 0}, True),
        (0, 100, {"seconds": "24", "nanos": 0}, False),
    ],
)
def test_rollout_after_apply_preserves_split_heartbeat_weights_and_tests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_settle_split: bool,
    terminal_weight: int,
    edge_weight: int,
    timeout: dict[str, object],
    reverse: bool,
    zero_left_out: bool,
) -> None:
    """After Terraform applies the heartbeat split, a rollout keeps the
    remaining plain rule and the weighted heartbeat (and settle) rules verbatim,
    leaves weighted path map tests untouched, and points the remaining tests at c1."""
    module = _module()
    _switch(module, tmp_path, monkeypatch, True)
    terminal_link = BASE_LINK + module.TERMINAL_BACKEND_NAME
    hb_rule = _split_terminal_rule(
        module.HEARTBEAT_PATH, terminal_weight, edge_weight, timeout=timeout, reverse=reverse,
        zero_left_out=zero_left_out,
    )
    settle_rule = _split_settle_rule(99, 1)
    live = _live_map_with_tests(module, split=with_settle_split, settle_rule=settle_rule)
    rules = live["pathMatchers"][0]["pathRules"]
    plain_idx = next(i for i, r in enumerate(rules) if r.get("service") == terminal_link)
    rules[plain_idx]["paths"] = [p for p in rules[plain_idx]["paths"] if p != module.HEARTBEAT_PATH]
    rules.append(hb_rule)
    hb_test_service = BASE_LINK + (module.EDGE_BACKEND_NAME if edge_weight == 100 else module.TERMINAL_BACKEND_NAME)
    live["tests"][3]["service"] = hb_test_service
    rendered = _render(module, deepcopy(live))
    rendered_rules = rendered["pathMatchers"][0]["pathRules"]
    authorize = live["pathMatchers"][0]["pathRules"][5]
    expected_plain = [
        p for p in module.TERMINAL_PATH_PATTERNS
        if p != module.HEARTBEAT_PATH and (not with_settle_split or p != module.SETTLE_PATH)
    ]
    expected_rules = [
        {"paths": list(module.PUBLIC_PATH_PATTERNS), "service": BASE_LINK + "trusted-router-public-backend"},
        {"paths": list(module.ACTIONS_PATH_PATTERNS), "service": CONTROL},
        {"paths": list(module.CONTROL_PATH_PATTERNS), "service": CONTROL},
        {"paths": list(module.INTERNAL_PATH_PATTERNS), "service": CONTROL},
        {"paths": expected_plain, "service": terminal_link},
        authorize,
        _webfonts_rule(),
    ]
    if with_settle_split:
        expected_rules.append(settle_rule)
    expected_rules.append(hb_rule)
    assert rendered_rules == expected_rules
    tests_by_path = {entry["path"]: entry["service"] for entry in rendered["tests"]}
    assert tests_by_path[module.HEARTBEAT_PATH] == hb_test_service
    assert tests_by_path["/v1/internal/gateway/settle"] == terminal_link
    assert tests_by_path["/v1/internal/gateway/refund"] == terminal_link
    assert tests_by_path["/internal/gateway/authorize"] == BASE_LINK + module.EDGE_BACKEND_NAME


def test_renderer_rule_order_matches_terraform_and_heartbeat_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The renderer writes every rule in the exact index order of
    infra/control_lb_url_map.tf (indices 0..7) and the heartbeat route fixture
    (indices 0..8), even when the live input has webfonts or split rules out of
    order."""
    module = _module()
    _switch(module, tmp_path, monkeypatch, True)
    terminal_link = BASE_LINK + module.TERMINAL_BACKEND_NAME

    def tf_rule_kinds(tf_path: Path) -> list[str]:
        uncommented = re.sub(r"^\s*#.*$", "", tf_path.read_text(encoding="utf-8"), flags=re.MULTILINE)
        matcher = uncommented.split('name            = "trusted-router-service-surfaces"', 1)[1].split("\n  }\n", 1)[0]
        blocks = re.findall(r'^    (?:dynamic "path_rule"|path_rule) \{\n(.*?)^    \}', matcher, re.MULTILINE | re.DOTALL)
        kinds = []
        for block in blocks:
            if '"/analytics/events"' in block:
                kinds.append("public")
            elif '"/support/inquiry"' in block:
                kinds.append("actions")
            elif '"/v1/*"' in block:
                kinds.append("control")
            elif '"/internal/*"' in block:
                kinds.append("internal")
            elif '"/v1/internal/gateway/settle"' in block:
                kinds.append("plain_terminals")
            elif 'paths = ["/internal/gateway/authorize"]' in block:
                kinds.append("authorize")
            elif "local.webfont_paths" in block:
                kinds.append("webfonts")
            elif 'paths = ["/internal/gateway/settle"]' in block:
                kinds.append("settle_split")
            elif 'paths = ["/internal/gateway/heartbeat"]' in block:
                kinds.append("heartbeat_split")
            else:
                raise AssertionError(f"unexpected Terraform path_rule: {block}")
        return kinds

    def rendered_rule_kinds(rules: list[dict[str, object]]) -> list[str]:
        kinds = []
        for rule in rules:
            paths = rule["paths"]
            if paths == list(module.PUBLIC_PATH_PATTERNS):
                kinds.append("public")
            elif paths == list(module.ACTIONS_PATH_PATTERNS):
                kinds.append("actions")
            elif paths == list(module.CONTROL_PATH_PATTERNS):
                kinds.append("control")
            elif paths == list(module.INTERNAL_PATH_PATTERNS):
                kinds.append("internal")
            elif rule.get("service") == terminal_link:
                kinds.append("plain_terminals")
            elif paths == ["/internal/gateway/authorize"]:
                kinds.append("authorize")
            elif rule == _webfonts_rule():
                kinds.append("webfonts")
            elif paths == [module.SETTLE_PATH] and "routeAction" in rule:
                kinds.append("settle_split")
            elif paths == [module.HEARTBEAT_PATH] and "routeAction" in rule:
                kinds.append("heartbeat_split")
            else:
                raise AssertionError(f"unexpected rendered path_rule: {rule}")
        return kinds

    # Current Terraform (indices 0..7): webfonts before terminals in input still
    # renders in Terraform order (plain terminals 4, authorize 5, webfonts 6, settle 7).
    live_tf = _live_map_with_tests(module, split=True)
    tf_rules = live_tf["pathMatchers"][0]["pathRules"]
    wf = tf_rules.pop(6)
    tf_rules.insert(4, wf)
    rendered_tf = _render(module, live_tf)["pathMatchers"][0]["pathRules"]
    assert rendered_rule_kinds(rendered_tf) == tf_rule_kinds(ROOT / "infra/control_lb_url_map.tf") == [
        "public", "actions", "control", "internal", "plain_terminals", "authorize", "webfonts", "settle_split",
    ]

    # Heartbeat route fixture (indices 0..8): scrambled webfonts and reversed split
    # rules in input still render in exact fixture order.
    live_hb = _live_map_with_tests(module, split=True)
    hb_rules = live_hb["pathMatchers"][0]["pathRules"]
    plain_rule = next(r for r in hb_rules if r.get("service") == terminal_link)
    plain_rule["paths"] = [p for p in plain_rule["paths"] if p != module.HEARTBEAT_PATH]
    hb_split = _split_terminal_rule(module.HEARTBEAT_PATH, 95, 5)
    settle_split = hb_rules.pop()
    wf_hb = hb_rules.pop(6)
    hb_rules.insert(4, wf_hb)
    hb_rules.extend([hb_split, settle_split])
    rendered_hb = _render(module, live_hb)["pathMatchers"][0]["pathRules"]
    assert rendered_rule_kinds(rendered_hb) == tf_rule_kinds(ROOT / "tests/fixtures/heartbeat_route/control_lb_url_map.tf") == [
        "public", "actions", "control", "internal", "plain_terminals", "authorize", "webfonts", "settle_split", "heartbeat_split",
    ]


def test_rollout_with_terminal_switch_off_discards_split_settle_and_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    _switch(module, tmp_path, monkeypatch, False)
    terminal_link = BASE_LINK + module.TERMINAL_BACKEND_NAME
    live = _live_map_with_tests(module, split=True, settle_rule=_split_settle_rule(50, 50))
    rules = live["pathMatchers"][0]["pathRules"]
    plain_idx = next(i for i, r in enumerate(rules) if r.get("service") == terminal_link)
    rules[plain_idx]["paths"] = [p for p in rules[plain_idx]["paths"] if p != module.HEARTBEAT_PATH]
    rules.append(_split_terminal_rule(module.HEARTBEAT_PATH, 50, 50))
    authorize = rules[5]
    rendered = _render(module, deepcopy(live), internal="internal-backend")
    assert rendered["pathMatchers"][0]["pathRules"] == [
        {"paths": list(module.PUBLIC_PATH_PATTERNS), "service": BASE_LINK + "trusted-router-public-backend"},
        {"paths": list(module.ACTIONS_PATH_PATTERNS), "service": CONTROL},
        {"paths": list(module.CONTROL_PATH_PATTERNS), "service": CONTROL},
        {"paths": list(module.INTERNAL_PATH_PATTERNS), "service": "internal-backend"},
        authorize,
        _webfonts_rule(),
    ]
    tests_by_path = {entry["path"]: entry["service"] for entry in rendered["tests"]}
    for path in ("/internal/gateway/settle", "/v1/internal/gateway/settle", "/internal/gateway/heartbeat", "/v1/internal/gateway/refund"):
        assert tests_by_path[path] == "internal-backend"


@pytest.mark.parametrize(
    "bad_case",
    [
        "plain-four-without-heartbeat",
        "heartbeat-without-plain",
        "plain-five-with-heartbeat-and-split",
        "multi-region-control-backend",
        "short-backend-name",
        "duplicate-backend",
        "weights-under-100",
        "weights-over-100",
        "negative-weight",
        "bool-weight",
        "float-weight",
        "false-weight",
        "float-zero-weight",
        "no-weights",
        "null-weight",
        "weight-without-backend",
        "wrong-timeout",
        "nonzero-nanos",
        "missing-timeout",
        "extra-rule-key",
        "extra-action-key",
        "extra-weight-key",
        "service-and-action",
        "v1-heartbeat-split",
        "plain-heartbeat-beside-plain-four",
        "duplicate-heartbeat-split",
    ],
)
def test_renderer_refuses_unknown_or_malformed_heartbeat_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_case: str,
) -> None:
    module = _module()
    _switch(module, tmp_path, monkeypatch, True)
    terminal_link = BASE_LINK + module.TERMINAL_BACKEND_NAME
    live = _live_map_with_tests(module, split=True)
    rules = live["pathMatchers"][0]["pathRules"]
    plain_rule = next(r for r in rules if r.get("service") == terminal_link)
    plain_rule["paths"] = [p for p in plain_rule["paths"] if p != module.HEARTBEAT_PATH]
    hb_rule = _split_terminal_rule(module.HEARTBEAT_PATH)
    rules.append(hb_rule)
    if bad_case == "plain-four-without-heartbeat":
        rules.pop()
    elif bad_case == "heartbeat-without-plain":
        rules.remove(plain_rule)
    elif bad_case == "plain-five-with-heartbeat-and-split":
        plain_rule["paths"].append(module.HEARTBEAT_PATH)
    elif bad_case == "multi-region-control-backend":
        hb_rule["routeAction"]["weightedBackendServices"][0]["backendService"] = CONTROL
    elif bad_case == "short-backend-name":
        hb_rule["routeAction"]["weightedBackendServices"][1]["backendService"] = module.EDGE_BACKEND_NAME
    elif bad_case == "duplicate-backend":
        hb_rule["routeAction"]["weightedBackendServices"][1]["backendService"] = terminal_link
    elif bad_case == "weights-under-100":
        hb_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 99
    elif bad_case == "weights-over-100":
        hb_rule["routeAction"]["weightedBackendServices"][1]["weight"] = 1
    elif bad_case == "negative-weight":
        hb_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 101
        hb_rule["routeAction"]["weightedBackendServices"][1]["weight"] = -1
    elif bad_case == "bool-weight":
        hb_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 99
        hb_rule["routeAction"]["weightedBackendServices"][1]["weight"] = True
    elif bad_case == "float-weight":
        hb_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 50.0
        hb_rule["routeAction"]["weightedBackendServices"][1]["weight"] = 50
    elif bad_case in ("false-weight", "float-zero-weight"):
        hb_rule["routeAction"]["weightedBackendServices"][0]["weight"] = 100
        hb_rule["routeAction"]["weightedBackendServices"][1]["weight"] = False if bad_case == "false-weight" else 0.0
    elif bad_case == "no-weights":
        del hb_rule["routeAction"]["weightedBackendServices"][0]["weight"]
    elif bad_case == "null-weight":
        hb_rule["routeAction"]["weightedBackendServices"][1]["weight"] = None
    elif bad_case == "weight-without-backend":
        hb_rule["routeAction"]["weightedBackendServices"][1] = {"weight": 0}
    elif bad_case == "wrong-timeout":
        hb_rule["routeAction"]["timeout"]["seconds"] = 8
    elif bad_case == "nonzero-nanos":
        hb_rule["routeAction"]["timeout"]["nanos"] = 1
    elif bad_case == "missing-timeout":
        del hb_rule["routeAction"]["timeout"]
    elif bad_case == "extra-rule-key":
        hb_rule["description"] = "operator-owned"
    elif bad_case == "extra-action-key":
        hb_rule["routeAction"]["retryPolicy"] = {"numRetries": 1}
    elif bad_case == "extra-weight-key":
        hb_rule["routeAction"]["weightedBackendServices"][0]["headerAction"] = {}
    elif bad_case == "service-and-action":
        hb_rule["service"] = terminal_link
    elif bad_case == "v1-heartbeat-split":
        hb_rule["paths"] = ["/v1/internal/gateway/heartbeat"]
    elif bad_case == "plain-heartbeat-beside-plain-four":
        rules[-1] = {"paths": [module.HEARTBEAT_PATH], "service": terminal_link}
    elif bad_case == "duplicate-heartbeat-split":
        rules.append(deepcopy(hb_rule))
    with pytest.raises(ValueError, match="ambiguous billing override"):
        _render(module, live)
