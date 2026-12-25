"""List the repository paths that determine the hourly price refresh's output.

The refresh workflow (.github/workflows/refresh-prices.yml) computes a
catalog snapshot from a base commit of main, then waits for the exact-SHA
ci.yml run of that snapshot. When main advances meanwhile, the snapshot may
be carried onto the new main without recomputing it only if no commit main
gained touched anything that could change what the refresh would have
written. This module prints that set, one git pathspec per line, for the
publication step to compare with `git diff --quiet BASE NEW -- <pathspecs>`.

The set is the static import closure of every refresh entry point the
workflow runs before publication (found by reading the workflow's `run`
scripts, so a new refresh step is covered without editing this file), plus
the inputs that are not Python imports: every file the refresh reads or
writes as data, the self-healed parsers and dynamically imported provider
adapters, the dependency lock and the workflow itself.

The closure is computed on the base tree. A commit on main can bring a new
module into the closure only by adding an import to a module already in it,
which is itself a listed path, so the comparison cannot miss a new edge.

Every import statement anywhere in a module counts, including imports inside
functions and `if TYPE_CHECKING:` blocks: over-inclusion only costs a
recomputation, never a stale publication. The exceptions are CHECKED_EDGES.

Checked inputs (--checked). Over-inclusion was not cheap: most of the 219 paths
came in through the route probes (stores, schemas, request handling), and 22
more through the two CHECKED_EDGES, so an ordinary control-plane merge
discarded a snapshot it could not have changed (run 48206165910, 2026-12-09).
The probes' edge is cut (trusted_router.probed_routes). The modules behind the
CHECKED_EDGES do run in a refresh, but in one place only: the model-change
record's catalog reader (scripts/model_change_snapshot.py) asks routing what
each routing pool supports. So their whole effect on a snapshot is in
model_changes.jsonl and model_changes_state.json, and
`scripts/update_model_changes.py --check`, the check CI's lint job makes,
recomputes exactly that, except the four grade routing pools' current state
(trusted_router.model_changes.GRADE_POOL_IDS): the daily index refresh changes
those, and the next hourly refresh to publish records them. A merge
that changes only checked inputs lets the snapshot be carried after that check
passes on the carried commit, with the new main's code; a failed check
recomputes.
tests/test_refresh_inputs.py runs every other refresh entry point that loads
the catalog with the checked modules unimportable.

A quarantine recheck can load any module, tests included. Keep the broad
QUARANTINE_INPUTS unless *every* active entry was lifted. In that case the
only outcome to reproduce is that all the tests pass together on the final
snapshot. Record them with the input lists and require a fresh replay in
each carried checkout. Never infer that a provider still held on the original
tree would also have been held on a new one.

Stdlib (and scripts.pricing.quarantine, itself stdlib) only. Usage: python -m scripts.pricing.refresh_inputs [--checked] [--workflow PATH]
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = Path(".github/workflows/refresh-prices.yml")
PUBLICATION_STEP = "- name: Commit, verify, and push if changed"

# Python import roots, relative to the repository root: `scripts.*` imports
# from the root, `trusted_router.*` from src/ (pyproject's wheel package).
IMPORT_ROOTS: tuple[str, ...] = ("", "src")

# Inputs that are not static imports. Directory entries end in "/".
#   * scripts/pricing/: provider adapters are imported by name at runtime
#     (refresh.py's importlib.import_module), parsers are rewritten and
#     reloaded by self-heal, and this file and its rules live here.
#   * src/trusted_router/data/: every catalog file the refresh reads,
#     carries forward or rewrites (snapshot, manifests, model changes,
#     routing evidence, lifecycle data).
#   * src/trusted_router/static/{og/providers,provider-logos}/ and
#     fonts/archivo-latin.woff2: the social cards and the logos and font
#     scripts/generate_provider_og.py renders them from, the only static files any refresh step reads or
#     writes. The rest of static/ (pages, CSS, JS, the public OpenAPI
#     document) changes on most busy days and never reaches a snapshot;
#     listing the whole directory made every such merge force a
#     recomputation (runs 44782888255 and 44800370604, 2026-11-20).
#     tests/test_refresh_inputs.py fails if a closure module starts reading
#     another static path.
#   * pyproject.toml, uv.lock: the interpreter environment the scripts ran in.
#   * The workflow: the steps, their order and arguments.
STATIC_INPUTS: tuple[str, ...] = (
    "scripts/pricing/",
    "src/trusted_router/data/",
    "src/trusted_router/static/og/providers/",
    "src/trusted_router/static/provider-logos/",
    "src/trusted_router/static/fonts/archivo-latin.woff2",
    "pyproject.toml",
    "uv.lock",
    ".github/workflows/refresh-prices.yml",
)

TEST_CONFIG = ("conftest.py", "tests/conftest.py", "pytest.ini", "setup.cfg")

# A run with a quarantine in force: every path its rechecked tests can load.
QUARANTINE_INPUTS: tuple[str, ...] = (
    *STATIC_INPUTS, "src/", "scripts/", "tests/", *TEST_CONFIG,
)

# Imports whose target modules are checked inputs, not inputs (see above), by
# the module that makes them. Each must stay inside a function or an
# `if TYPE_CHECKING:` block: closure() follows one made at import time.
CHECKED_EDGES: dict[str, str] = {
    # _routing_pool_discovery and published_context_length, for the public
    # rows of routing pools (model_to_openrouter_shape).
    "trusted_router.catalog": "trusted_router.routing",
    # A type annotation.
    "trusted_router.regions": "trusted_router.config",
}

# A repository script named by a string literal in a closure module, such as
# scripts/update_model_changes.py running scripts/model_change_snapshot.py in
# a subprocess, is an entry point too.
SCRIPT_LITERAL = re.compile(r"^(?:scripts|src)/(?:[\w.-]+/)*[\w.-]+\.py$")
MODULE_ENTRY = re.compile(r"\bpython3?\s+-m\s+([A-Za-z_][\w.]*)")
SCRIPT_ENTRY = re.compile(r"\bpython3?\s+((?:[\w.-]+/)*[\w.-]+\.py)\b")


def entry_points(workflow_text: str) -> list[Path]:
    """Files the workflow executes before its publication step."""
    if PUBLICATION_STEP not in workflow_text:
        raise ValueError("refresh workflow has no publication step")
    before = workflow_text[: workflow_text.index(PUBLICATION_STEP)]
    found: list[Path] = []
    for module in MODULE_ENTRY.findall(before):
        path = resolve_module(module)
        if path is None:
            raise ValueError(f"refresh entry module not found: {module}")
        found.append(path)
    for script in SCRIPT_ENTRY.findall(before):
        path = Path(script)
        if not (ROOT / path).is_file():
            raise ValueError(f"refresh entry script not found: {script}")
        found.append(path)
    if not found:
        raise ValueError("refresh workflow runs no Python entry point")
    return sorted(set(found))


def resolve_module(name: str) -> Path | None:
    """Repository-relative file for a dotted module, or None for a non-repo module."""
    parts = name.split(".")
    for root in IMPORT_ROOTS:
        base = ROOT / root if root else ROOT
        candidate = base.joinpath(*parts)
        if (candidate / "__init__.py").is_file():
            return (candidate / "__init__.py").relative_to(ROOT)
        module = candidate.with_suffix(".py")
        if module.is_file():
            return module.relative_to(ROOT)
    return None


def module_name(path: Path) -> str:
    """Dotted module name of a repository-relative Python file."""
    parts = list(path.with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def package_inits(name: str) -> Iterable[Path]:
    """Every package __init__ that importing `name` executes."""
    parts = name.split(".")
    for end in range(1, len(parts) + 1):
        path = resolve_module(".".join(parts[:end]))
        if path is not None and path.name == "__init__.py":
            yield path


def script_literals(path: Path) -> set[Path]:
    """Existing repository scripts a module names in a string literal."""
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=str(path))
    return {
        Path(node.value) for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and SCRIPT_LITERAL.match(node.value) and (ROOT / node.value).is_file()
    }


def runs_at_import(tree: ast.Module) -> Iterable[ast.AST]:
    """Every node of a module outside function bodies and `if TYPE_CHECKING:` blocks."""
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            pending.extend(node.orelse)
            continue
        pending.extend(ast.iter_child_nodes(node))


def imported_modules(path: Path, *, at_import: bool = False) -> set[str]:
    """Dotted names every import statement in the file may load (at_import:
    only those that run when the module is imported)."""
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=str(path))
    is_package = path.name == "__init__.py"
    package = module_name(path) if is_package else module_name(path).rpartition(".")[0]
    names: set[str] = set()
    for node in runs_at_import(tree) if at_import else ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                anchor = package.split(".") if package else []
                if node.level > 1:
                    anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join([*anchor, node.module] if node.module else anchor)
            else:
                base = node.module or ""
            if not base:
                continue
            names.add(base)
            # `from pkg import name` may import the submodule pkg.name.
            names.update(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return names


def unchecked_modules(path: Path) -> set[str]:
    """imported_modules, less a checked edge that is not taken at import time."""
    names = imported_modules(path)
    target = CHECKED_EDGES.get(module_name(path))
    if target is None:
        return names
    edge = {name for name in names if name == target or name.startswith(f"{target}.")}
    return names if edge & imported_modules(path, at_import=True) else names - edge


def closure(entries: Iterable[Path], *, checked: bool = True) -> set[Path]:
    """Every module the entries may load; without `checked`, leaving out those
    reached only over CHECKED_EDGES."""
    seen: set[Path] = set()
    pending = list(entries)
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        for name in imported_modules(path) if checked else unchecked_modules(path):
            resolved = resolve_module(name)
            if resolved is None:
                continue
            pending.extend(dep for dep in (*package_inits(name), resolved) if dep not in seen)
        pending.extend(script for script in script_literals(path) if script not in seen)
    return seen


def covered(path: str, prefixes: Iterable[str]) -> bool:
    return any(path == prefix or (prefix.endswith("/") and path.startswith(prefix))
               for prefix in prefixes)


def lift_tests() -> list[str] | None:
    """No quarantine: []. Fully lifted: the complete test list. Otherwise: no carry over code."""
    path = os.environ.get("TR_PRICE_QUARANTINE", "")
    if not path:
        return []
    from datetime import datetime

    from scripts.pricing.quarantine import MAX_RECHECKS, active, lift_record, load_state

    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        at = datetime.fromisoformat(os.environ["TR_PRICE_QUARANTINE_AT"])
    except (OSError, ValueError, KeyError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("quarantined"), list) or at.tzinfo is None:
        return None
    entries = load_state(Path(path))
    if len(entries) != len(raw["quarantined"]):
        return None
    current = active(entries, at)
    if not current:
        return []
    record = lift_record()
    if record is None or len(current) > MAX_RECHECKS or not all(entry.tests for entry in current):
        return None
    try:
        lifts = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(lifts, dict) or not isinstance(lifts.get("quarantined"), list):
        return None
    approved = load_state(record)
    if len(approved) != len(lifts["quarantined"]) or sorted(approved, key=lambda e: e.slug) != current:
        return None
    return sorted({test for entry in current for test in entry.tests})


def live_tests() -> list[str]:
    """The tests every snapshot must pass (ci.yml's live-catalog job), with
    tests/conftest.py and the helpers in tests/ that they import. When main
    changes one, the snapshot has not passed the new one yet. The workflow
    looks for tests that main has marked since. A change further away does not
    stop a carry: the carried commit's own CI run, which every deploy waits
    for, tests it."""
    tests = [path.relative_to(ROOT) for path in (ROOT / "tests").rglob("test_*.py")
             if "mark.live_catalog" in path.read_text(encoding="utf-8")]
    tests.append(Path("tests/conftest.py"))
    helpers = {found for path in tests for name in imported_modules(path)
               if name.startswith("tests.") and (found := resolve_module(name)) is not None
               and not found.name.startswith("test_")}
    return sorted(path.as_posix() for path in {*tests, *helpers})


def input_lists(workflow: Path, replay: list[str] | None) -> tuple[list[str], list[str]]:
    if replay is None:
        return list(QUARANTINE_INPUTS), []
    text = (ROOT / workflow).read_text(encoding="utf-8")
    entries = entry_points(text)
    modules = sorted(path.as_posix() for path in closure(entries, checked=False))
    extra = [path for path in modules if not covered(path, STATIC_INPUTS)]
    inputs = [*STATIC_INPUTS, *extra, *live_tests()]
    if replay:
        # The tests can read any file. Check every nonempty diff, not just
        # changes under src/. Never let a replacement test vouch for a lift.
        inputs.extend(TEST_CONFIG)
        inputs.extend(sorted({test.split("::", 1)[0] for test in replay}))
        return inputs, ["."]
    checked = sorted(path for path in (found.as_posix() for found in closure(entries))
                     if not covered(path, inputs))
    return inputs, checked


def refresh_inputs(workflow: Path = WORKFLOW) -> list[str]:
    """Sorted pathspecs: the static inputs, then closure files they do not cover."""
    return input_lists(workflow, lift_tests())[0]


def checked_inputs(workflow: Path = WORKFLOW) -> list[str]:
    """Changes that must pass the carried checkout's checks before publication."""
    return input_lists(workflow, lift_tests())[1]


def record_inputs(directory: Path, workflow: Path) -> None:
    """Write one consistent plan. The workflow promotes the checked list last."""
    replay = lift_tests()
    inputs, checked = input_lists(workflow, replay)
    (directory / "refresh-inputs.txt").write_text("".join(f"{p}\n" for p in inputs))
    (directory / "refresh-lifts.json").write_text(json.dumps(replay))
    (directory / "refresh-checked-inputs.partial").write_text("".join(f"{p}\n" for p in checked))


def verify_carry(plan: Path) -> bool:
    """Run inside the disposable carried checkout under the existing time limit."""
    from scripts.pricing.quarantine import tests_pass

    tests = lift_tests()
    if tests is None or tests != json.loads(plan.read_text(encoding="utf-8")):
        return False
    result = subprocess.run(  # noqa: S603 - the same local check as CI
        [sys.executable, str(ROOT / "scripts/update_model_changes.py"), "--check"], cwd=ROOT,
    )
    if result.returncode:
        return False
    if not tests:
        return True
    print(f"Replaying {len(tests)} quarantine tests on the carried snapshot", flush=True)
    return tests_pass(tests)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--workflow", type=Path, default=WORKFLOW)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--checked", action="store_true", help="paths requiring checks on carry")
    group.add_argument("--record", type=Path, help="record input lists and lift tests in this directory")
    group.add_argument("--verify-carry", type=Path, help="verify a carried checkout against this lift plan")
    args = parser.parse_args(argv)
    if args.record:
        record_inputs(args.record, args.workflow)
        return 0
    if args.verify_carry:
        return 0 if verify_carry(args.verify_carry) else 1
    listing = checked_inputs if args.checked else refresh_inputs
    sys.stdout.write("".join(f"{path}\n" for path in listing(args.workflow)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
