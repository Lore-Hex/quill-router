"""The refresh-input list that decides whether a snapshot may be carried onto a newer main."""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from functools import cache
from pathlib import Path

import pytest
import yaml

from scripts.pricing import quarantine
from scripts.pricing import refresh_inputs as module
from trusted_router import refreshed_data

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/refresh-prices.yml"


def covered(path: str, specs: list[str]) -> bool:
    return any(path == spec or (spec.endswith("/") and path.startswith(spec)) for spec in specs)


def test_every_python_command_before_publication_is_an_entry_point() -> None:
    text = WORKFLOW.read_text()
    before = text[: text.index(module.PUBLICATION_STEP)]
    commands = re.findall(r"uv run python\b[^\n|>]*", before)
    entries = {path.as_posix() for path in module.entry_points(text)}
    assert len(commands) >= 10
    for command in commands:
        target = command.split()[3:]
        name = target[1] if target[0] == "-m" else target[0]
        path = module.resolve_module(name).as_posix() if target[0] == "-m" else name
        assert path in entries, command


def test_closure_follows_imports_and_subprocess_scripts() -> None:
    specs = module.refresh_inputs()
    for path in (
        "scripts/pricing/refresh.py",
        "scripts/check_price_spike.py",
        "scripts/update_model_changes.py",
        # Run by update_model_changes.py in a subprocess, named by a literal.
        "scripts/model_change_snapshot.py",
        "src/trusted_router/__init__.py",
        "src/trusted_router/catalog.py",
        "src/trusted_router/provider_lifecycle.py",
        "src/trusted_router/provider_contracts.py",
    ):
        assert covered(path, specs), path
    # Code the refresh never loads is not an input, so its changes can be carried.
    for path in ("src/trusted_router/routes/internal/gateway.py", "fastpath/cmd", "docs/README.md"):
        assert not covered(path, specs), path


def test_every_published_path_is_a_refresh_input() -> None:
    # The carry's three-way merge cannot conflict only because main changed
    # none of the paths the refresh writes.
    workflow = yaml.safe_load(WORKFLOW.read_text())
    publication = next(step for step in workflow["jobs"]["refresh"]["steps"]
                       if step.get("id") == "publication")
    staged = re.search(r"git add \\\n(.*?)\n\n", publication["run"], re.S)
    assert staged
    paths = [line.strip().rstrip("\\").strip() for line in staged.group(1).splitlines()]
    assert len(paths) == 12
    assert "src/trusted_router/data/featherless_directory.json" in paths
    assert "src/trusted_router/data/model_routing_evidence.json" in paths
    specs = module.refresh_inputs()
    for path in paths:
        assert covered(path.rstrip("/") + ("/x" if path.endswith("/") else ""), specs), path


def test_static_inputs_cover_dynamic_and_data_reads() -> None:
    specs = module.refresh_inputs()
    for path in (
        "scripts/pricing/providers/together.py",  # importlib.import_module by slug
        "scripts/pricing/parsers/fixture.py",  # self-healed parsers
        "scripts/pricing/refresh_inputs.py",  # this rule itself
        "src/trusted_router/data/provider_models/together.json",
        "src/trusted_router/static/provider-logos/together.png",
        "src/trusted_router/static/fonts/archivo-latin.woff2",
        "uv.lock",
        ".github/workflows/refresh-prices.yml",
        "tests/test_live_catalog.py",  # what every snapshot must pass
        "tests/test_provider_wave3_catalogs.py",
    ):
        assert covered(path, specs), path
    assert not covered("tests/test_billing.py", specs)


def test_static_pages_are_not_refresh_inputs() -> None:
    # Only the provider social cards and the logos and fonts they are drawn
    # from feed a refresh. Site pages, styles, scripts and the public OpenAPI
    # document merge most busy days; counting them forced a recomputation of
    # every snapshot they overlapped (runs 44782888255, 44800370604).
    specs = module.refresh_inputs()
    assert covered("src/trusted_router/static/og/providers/manifest.json", specs)
    for path in (
        "src/trusted_router/static/choose-app.html",
        "src/trusted_router/static/console.css",
        "src/trusted_router/static/social-rewards.js",
        "src/trusted_router/static/openapi-public.json",
        "src/trusted_router/static/og.png",
    ):
        assert not covered(path, specs), path


def static_references(path: Path) -> list[str]:
    """String constants in a module that name the static directory."""
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and (node.value == "static" or "trusted_router/static" in node.value)
    ]


def test_only_the_social_card_renderer_reads_static_files() -> None:
    # The narrowed static inputs are complete only while no other refresh
    # module names static/. A new reader must add its paths to STATIC_INPUTS.
    entries = module.entry_points(WORKFLOW.read_text())
    readers = {path.as_posix() for path in module.closure(entries) if static_references(path)}
    readers.discard("scripts/pricing/refresh_inputs.py")  # the rule names the inputs it lists
    assert readers == {"scripts/generate_provider_og.py"}
    renderer = (ROOT / "scripts/generate_provider_og.py").read_text(encoding="utf-8")
    # STATIC_DIR is used only for the three directories listed as inputs.
    uses = re.findall(r"STATIC_DIR / ([^\n]+)", renderer)
    assert sorted(uses) == ['"fonts" / "archivo-latin.woff2"', '"og" / "providers"', '"provider-logos"']
    specs = module.refresh_inputs()
    for path in ("og/providers/x.png", "provider-logos/x.png", "fonts/archivo-latin.woff2"):
        assert covered(f"src/trusted_router/static/{path}", specs), path
    # The site's own font styles are not drawn from (run 47465888037).
    assert not covered("src/trusted_router/static/fonts/pelikan.css", specs)


def test_cli_prints_one_pathspec_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert module.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == module.refresh_inputs()
    assert lines[: len(module.STATIC_INPUTS)] == list(module.STATIC_INPUTS)
    assert len(lines) == len(set(lines))


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(module, "ROOT", tmp_path)
    files = {
        "scripts/__init__.py": "",
        "scripts/entry.py": "from scripts import helper\n",
        "scripts/helper.py": (
            "def run():\n"
            "    from trusted_router.pkg import lazy  # a function-level import\n"
            "    return 'scripts/child.py'\n"
        ),
        "scripts/child.py": "import trusted_router.leaf\n",
        "src/trusted_router/__init__.py": "",
        "src/trusted_router/pkg/__init__.py": "",
        "src/trusted_router/pkg/lazy.py": "from . import sibling\nfrom ..leaf import VALUE\n",
        "src/trusted_router/pkg/sibling.py": "import json\n",
        "src/trusted_router/leaf.py": "VALUE = 1\n",
        "src/trusted_router/unused.py": "",
    }
    for name, body in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body)
    return tmp_path


def test_closure_resolves_relative_lazy_and_package_imports(tree: Path) -> None:
    found = {path.as_posix() for path in module.closure([Path("scripts/entry.py")])}
    assert found == {
        "scripts/entry.py", "scripts/__init__.py", "scripts/helper.py", "scripts/child.py",
        "src/trusted_router/__init__.py", "src/trusted_router/pkg/__init__.py",
        "src/trusted_router/pkg/lazy.py", "src/trusted_router/pkg/sibling.py",
        "src/trusted_router/leaf.py",
    }


def test_entry_points_require_a_publication_step_and_existing_targets(tree: Path) -> None:
    step = module.PUBLICATION_STEP
    with pytest.raises(ValueError, match="no publication step"):
        module.entry_points("run: uv run python scripts/entry.py\n")
    with pytest.raises(ValueError, match="runs no Python entry point"):
        module.entry_points(f"run: echo\n{step}\n")
    with pytest.raises(ValueError, match="entry module not found: scripts.missing"):
        module.entry_points(f"run: uv run python -m scripts.missing\n{step}\n")
    with pytest.raises(ValueError, match="entry script not found: scripts/missing.py"):
        module.entry_points(f"run: uv run python scripts/missing.py\n{step}\n")
    # Commands after the publication step are not refresh inputs.
    text = f"run: uv run python scripts/entry.py\n{step}\nrun: uv run python scripts/child.py\n"
    assert module.entry_points(text) == [Path("scripts/entry.py")]


# Merges that discarded a snapshot, the paths that did it, and what each is
# now: "input" (recompute), "checked" (carry after the model-change check) or
# None (carry).
DISCARDS = {
    "48195436480": {  # 3318: a genuine overlap
        "scripts/pricing/providers/alibaba.py": "input",
        "src/trusted_router/catalog_deployment.py": "input",
        "src/trusted_router/data/provider_models/alibaba.json": "input",
        "src/trusted_router/provider_contracts.py": "input",
    },
    "48206165910": {  # 3317: no overlap
        "src/trusted_router/storage.py": None,
        "src/trusted_router/storage_gcp.py": None,
        "src/trusted_router/storage_models.py": "checked",
        "src/trusted_router/storage_postgres.py": None,
        "src/trusted_router/store_protocol.py": None,
    },
    "48211284465": {  # 3320: a genuine overlap
        "scripts/pricing/manifest.py": "input",
        "src/trusted_router/data/model_changes_state.json": "input",
        "src/trusted_router/data/provider_models/grok.json": "input",
        "src/trusted_router/image_generation.py": "input",
    },
    "47931661728": {  # 3272: a genuine overlap
        "scripts/pricing/parsers/cohere.py": "input",
        "src/trusted_router/catalog_data.py": "input",
        "src/trusted_router/data/provider_models/byteplus.json": "input",
        "src/trusted_router/managed_retention.py": "input",
    },
    "48153234305": {
        "src/trusted_router/config.py": "checked",
        "src/trusted_router/token_auction/__init__.py": "checked",
    },
    "47572265646": {"src/trusted_router/synthetic/probes.py": None},
}


@cache
def listed() -> tuple[list[str], list[str]]:
    return module.refresh_inputs(), module.checked_inputs()


@pytest.mark.parametrize("path, kind", [
    pytest.param(path, kind, id=f"{run}-{path}") for run, paths in DISCARDS.items() for path, kind in paths.items()
])
def test_what_discarded_snapshots(path: str, kind: str | None) -> None:
    assert (ROOT / path).is_file()
    inputs, checked = listed()
    assert covered(path, inputs) is (kind == "input")
    assert covered(path, checked) is (kind == "checked")


def test_the_checked_list_is_disjoint_and_complete(capsys: pytest.CaptureFixture[str]) -> None:
    inputs, checked = module.refresh_inputs(), module.checked_inputs()
    assert "src/trusted_router/routing.py" in checked
    assert not [path for path in checked if covered(path, inputs)]
    everything = module.closure(module.entry_points(WORKFLOW.read_text()))
    assert all(covered(path.as_posix(), [*inputs, *checked]) for path in everything)
    assert module.main(["--checked"]) == 0
    assert capsys.readouterr().out.splitlines() == checked
    # Provider adapters are loaded by name: theirs count too.
    adapters = [path.relative_to(ROOT) for path in (ROOT / "scripts/pricing").rglob("*.py")]
    assert all(covered(path.as_posix(), inputs) for path in module.closure(adapters, checked=False))


# Run with the checked modules unimportable (their names are the arguments).
BLOCK = """
import importlib.abc, sys

class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name in sys.argv[1:]:
            raise AssertionError(f"loads the checked input {name}")

sys.meta_path.insert(0, Blocker())
"""
# What each entry point that loads the catalog computes from it.
CATALOG_STEPS = """
from datetime import UTC, datetime

import scripts.check_price_coverage as coverage
import scripts.generate_provider_og as cards
from scripts.pricing import origin_review, unserved_route_holds

coverage._run_audit(30, datetime.now(UTC), check_model_discovery=False)
assert cards.all_provider_og_facts()
assert unserved_route_holds.served_routes()
assert origin_review.catalog_ids()
"""
# The model-change record's reader does load them (the control).
MODEL_ROWS = """
from trusted_router import catalog

for model in catalog.MODELS.values():
    catalog.model_to_openrouter_shape(model)
"""


def run_blocked(code: str) -> subprocess.CompletedProcess[str]:
    blocked = [module.module_name(Path(path)) for path in module.checked_inputs()]
    return subprocess.run(  # noqa: S603 - this repository's own code, offline
        [sys.executable, "-c", BLOCK + code, *blocked], cwd=ROOT, capture_output=True, text=True, timeout=300,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": f"{ROOT}:{ROOT / 'src'}", "PYTHONDONTWRITEBYTECODE": "1"},
        check=False)


def entries_reaching(target: str) -> set[str]:
    return {entry.as_posix() for entry in module.entry_points(WORKFLOW.read_text())
            if Path(target) in module.closure([entry], checked=False)}


def test_only_the_model_change_record_loads_the_checked_inputs() -> None:
    # A checked module runs only if catalog.py's two lazy imports do. Every
    # entry point that loads the catalog, except the one --check repeats:
    assert entries_reaching("src/trusted_router/catalog.py") == {
        "scripts/check_price_coverage.py",
        "scripts/generate_provider_og.py", "scripts/pricing/unserved_route_holds.py",
        "scripts/pricing/origin_review.py",
        "scripts/update_model_changes.py", "scripts/pricing/refresh_inputs.py",
    }
    # The carry verifier runs the same model-change check as CI.
    assert Path("scripts/update_model_changes.py") in module.script_literals(Path("scripts/pricing/refresh_inputs.py"))
    steps = run_blocked(CATALOG_STEPS)
    assert steps.returncode == 0, steps.stderr
    control = run_blocked(MODEL_ROWS)
    assert control.returncode != 0 and "loads the checked input trusted_router.routing" in control.stderr


def test_a_checked_edge_taken_at_import_time_is_followed(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    edge = tree / "src/trusted_router/edge.py"
    monkeypatch.setattr(module, "CHECKED_EDGES", {"trusted_router.edge": "trusted_router.leaf"})
    for source, followed in {
        "def f():\n    from trusted_router.leaf import VALUE\n": False,
        "class A:\n    def f(self):\n        import trusted_router.leaf\n": False,
        "if TYPE_CHECKING:\n    from trusted_router.leaf import VALUE\n": False,
        "from trusted_router.leaf import VALUE\n": True,
        "class A:\n    from trusted_router.leaf import VALUE\n": True,
        "try:\n    from trusted_router import leaf\nexcept ImportError:\n    pass\n": True,
        "if TYPE_CHECKING:\n    pass\nelse:\n    import trusted_router.leaf\n": True,
        "from trusted_router.leaf import VALUE\ndef f():\n    from trusted_router.leaf import VALUE\n": True,
    }.items():
        edge.write_text(source)
        found = module.closure([Path("src/trusted_router/edge.py")], checked=False)
        assert (Path("src/trusted_router/leaf.py") in found) is followed, source
        assert Path("src/trusted_router/leaf.py") in module.closure([Path("src/trusted_router/edge.py")])
    # Another module's import of the same target is followed all the same.
    edge.write_text("def f():\n    import trusted_router.leaf\n")
    (tree / "src/trusted_router/direct.py").write_text("import trusted_router.edge\ndef f():\n    import trusted_router.leaf\n")
    assert Path("src/trusted_router/leaf.py") in module.closure([Path("src/trusted_router/direct.py")], checked=False)


@pytest.mark.parametrize("state, at, strict", [
    ({"quarantined": []}, "2026-12-09T00:00:00+00:00", False),
    ({"quarantined": [{"slug": "p", "reason": "r", "until": "2026-12-09T06:00:00+00:00", "tests": ["t"]}]},
     "2026-12-09T00:00:00+00:00", True),
    # Expired by the run's start: nothing was rechecked.
    ({"quarantined": [{"slug": "p", "reason": "r", "until": "2026-12-08T23:00:00+00:00"}]},
     "2026-12-09T00:00:00+00:00", False),
    ({"quarantined": [{"slug": "p"}]}, "2026-12-09T00:00:00+00:00", True),  # unreadable entry
    ("not json", "2026-12-09T00:00:00+00:00", True),
    ({"quarantined": []}, "not a time", True),
    (None, "2026-12-09T00:00:00+00:00", True),  # missing state
])
def test_a_quarantine_in_force_makes_every_testable_path_an_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: object, at: str, strict: bool,
) -> None:
    # Its recorded tests decided which fresh data went in, and they can load anything.
    path = tmp_path / "price-quarantine.json"
    if state is not None:
        path.write_text(state if isinstance(state, str) else json.dumps(state))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(path))
    monkeypatch.setenv("TR_PRICE_QUARANTINE_AT", at)
    inputs, checked = module.refresh_inputs(), module.checked_inputs()
    if strict:
        assert inputs == list(module.QUARANTINE_INPUTS) and checked == []
        for changed in ("src/trusted_router/routing.py", "src/trusted_router/storage.py",
                        "tests/test_maple_pricing.py", "tests/conftest.py"):
            assert covered(changed, inputs), changed
    else:
        assert (inputs, checked) == listed()


@pytest.fixture
def lifted_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state, record = tmp_path / "state.json", tmp_path / "lifted.json"
    entries = [
        {"slug": slug, "reason": "snapshot CI", "until": "2026-12-12T20:57:00+00:00",
         "tests": [f"tests/test_{slug}.py::test_price", "tests/test_shared.py::test_full"]}
        for slug in ("deepinfra", "featherless")
    ]
    state.write_text(json.dumps({"quarantined": entries}))
    record.write_text(json.dumps({"quarantined": entries[::-1]}))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    monkeypatch.setenv("TR_PRICE_QUARANTINE_LIFTED", str(record))
    monkeypatch.setenv("TR_PRICE_QUARANTINE_AT", "2026-12-12T18:34:01+00:00")
    return record


def test_record_every_lift_for_a_carried_snapshot(lifted_state: Path) -> None:
    directory = lifted_state.parent
    assert module.main(["--record", str(directory)]) == 0
    hard = (directory / "refresh-inputs.txt").read_text().splitlines()
    # Run 49010531734: a website merge during CI is not a price change.
    for path in ("src/trusted_router/middleware.py", "tests/test_token_exchange_not_found.py"):
        assert not covered(path, hard)
    assert (directory / "refresh-checked-inputs.partial").read_text() == ".\n"
    for path in ("scripts/pricing/refresh.py", "src/trusted_router/data/provider_models/featherless.json",
                 "src/trusted_router/catalog.py", "tests/test_featherless.py", "tests/test_shared.py",
                 "tests/conftest.py", "pytest.ini", "setup.cfg", "conftest.py"):
        assert covered(path, hard)
    assert json.loads((directory / "refresh-lifts.json").read_text()) == [
        "tests/test_deepinfra.py::test_price", "tests/test_featherless.py::test_price",
        "tests/test_shared.py::test_full",
    ]


@pytest.mark.parametrize("fault", ["partial", "wrong", "invalid", "missing", "no_tests"])
def test_unproven_lifts_still_force_recomputation(lifted_state: Path, fault: str) -> None:
    entries = json.loads(lifted_state.read_text())["quarantined"]
    if fault == "partial":
        entries.pop()
    elif fault == "wrong":
        entries[0]["until"] = "2026-12-12T20:57:01+00:00"
    elif fault == "invalid":
        entries.append({})
    elif fault == "no_tests":
        entries[0]["tests"] = []
        (lifted_state.parent / "state.json").write_text(json.dumps({"quarantined": entries}))
    lifted_state.write_text(json.dumps({"quarantined": entries}))
    if fault == "missing":
        lifted_state.unlink()
    assert module.refresh_inputs() == list(module.QUARANTINE_INPUTS)
    assert module.checked_inputs() == []


@pytest.mark.parametrize("result", ["pass", "failed", "stale", "model_change"])
def test_carry_replays_the_full_plan_after_model_changes(
    lifted_state: Path, monkeypatch: pytest.MonkeyPatch, result: str,
) -> None:
    plan = lifted_state.parent / "plan.json"
    tests = module.lift_tests()
    assert tests
    plan.write_text(json.dumps(tests))
    if result == "stale":
        lifted_state.unlink()
    checks = []

    def run(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        assert cmd == [sys.executable, str(ROOT / "scripts/update_model_changes.py"), "--check"]
        assert cwd == ROOT
        checks.append("model")
        return subprocess.CompletedProcess(cmd, int(result == "model_change"))

    def replay(ids: list[str]) -> bool:
        assert ids == tests
        checks.append("lift")
        return result == "pass"

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(quarantine, "tests_pass", replay)
    assert module.main(["--verify-carry", str(plan)]) == (0 if result == "pass" else 1)
    assert checks == ([] if result == "stale" else ["model"] if result == "model_change" else ["model", "lift"])


def test_a_live_test_brings_the_test_modules_it_imports() -> None:
    listed = module.live_tests()
    assert {"tests/conftest.py", "tests/test_live_catalog.py", "tests/test_models_list_projection.py"} <= set(listed)
    # Not what those import in turn: the carried commit's own CI run tests it.
    assert "tests/test_authorize_hold_time.py" not in listed


def test_the_scripts_that_write_the_catalog_refuse_another_ones_files(monkeypatch: pytest.MonkeyPatch) -> None:
    script = str(ROOT / "scripts/pricing/refresh.py")
    monkeypatch.setattr(refreshed_data, "DIRECTORY", refreshed_data.directory("live"))
    refreshed_data.require_checkout_of(script)
    with pytest.raises(SystemExit, match="refusing to run"):
        refreshed_data.require_checkout_of("/elsewhere/scripts/pricing/refresh.py")
    for elsewhere in (refreshed_data.directory("frozen"), Path("/elsewhere/site-packages/trusted_router/data")):
        monkeypatch.setattr(refreshed_data, "DIRECTORY", elsewhere)
        with pytest.raises(SystemExit, match="refusing to run"):
            refreshed_data.require_checkout_of(script)
    # Every script that takes a path of the catalog from trusted_router, or from
    # another script that does.
    scripts = {path: path.read_text(encoding="utf-8") for path in (ROOT / "scripts").rglob("*.py")}

    def has_the_catalog(module: str) -> bool:
        return module.startswith("trusted_router") or "refreshed_data" in scripts.get(
            ROOT / (module.replace(".", "/") + ".py"), "")

    def takes_a_path(node: ast.AST) -> bool:
        if not isinstance(node, ast.ImportFrom) or not node.module:
            return False
        names = {name.name for name in node.names}
        return (
            has_the_catalog(node.module)
            and any(name == "refreshed_data" or name.endswith(("_PATH", "_DIR")) for name in names)
            or node.module == "scripts.pricing" and "refresh" in names
        )

    writers = {path: text for path, text in scripts.items() if '__name__ == "__main__"' in text
               and any(takes_a_path(node) for node in ast.walk(ast.parse(text)))}
    assert {path.stem for path in writers} >= {
        "refresh", "speech", "transcription", "openrouter_reasoning", "quarantine", "sync_azure_foundry",
        "update_model_changes", "update_model_routing_evidence", "backfill_model_changes"}
    for path, text in writers.items():
        assert "    refreshed_data.require_checkout_of(__file__)\n" in text.split('__name__ == "__main__"')[1], path
