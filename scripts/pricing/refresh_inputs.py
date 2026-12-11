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
recomputes exactly that. A merge that changes only checked inputs lets the
snapshot be carried after that check passes on the carried commit, with the
new main's code; a failed check recomputes.
tests/test_refresh_inputs.py runs every other refresh entry point that loads
the catalog with the checked modules unimportable.

A quarantined provider breaks both lists. The refresh re-runs the tests that
quarantined it (scripts/pricing/quarantine.py recheck) to decide whether its
fresh data goes in, and those tests may load any module, tests included. So a
run that began with a quarantine in force (TR_PRICE_QUARANTINE, judged at
TR_PRICE_QUARANTINE_AT; one that cannot be read counts) lists QUARANTINE_INPUTS
as its inputs and checks nothing.

Stdlib (and scripts.pricing.quarantine, itself stdlib) only. Usage: python -m scripts.pricing.refresh_inputs [--checked] [--workflow PATH]
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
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
#   * fastpath/testdata/model_alias_vectors_v1.json: a refresh output.
#   * pyproject.toml, uv.lock: the interpreter environment the scripts ran in.
#   * The workflow: the steps, their order and arguments.
STATIC_INPUTS: tuple[str, ...] = (
    "scripts/pricing/",
    "src/trusted_router/data/",
    "src/trusted_router/static/og/providers/",
    "src/trusted_router/static/provider-logos/",
    "src/trusted_router/static/fonts/archivo-latin.woff2",
    "fastpath/testdata/model_alias_vectors_v1.json",
    "pyproject.toml",
    "uv.lock",
    ".github/workflows/refresh-prices.yml",
)

# A run with a quarantine in force: every path its rechecked tests can load.
QUARANTINE_INPUTS: tuple[str, ...] = (
    *STATIC_INPUTS, "src/", "scripts/", "tests/", "conftest.py", "pytest.ini", "setup.cfg",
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


def quarantine_in_force() -> bool:
    """Whether this run began with a provider quarantined, so its refresh
    re-ran that provider's recorded tests. Outside a refresh run (no
    TR_PRICE_QUARANTINE) no. A state or time that cannot be read counts as yes.
    """
    path = os.environ.get("TR_PRICE_QUARANTINE", "")
    if not path:
        return False
    from datetime import datetime

    from scripts.pricing.quarantine import active, load_state

    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        at = datetime.fromisoformat(os.environ["TR_PRICE_QUARANTINE_AT"])
    except (OSError, ValueError, KeyError):
        return True
    if not isinstance(raw, dict) or not isinstance(raw.get("quarantined"), list) or at.tzinfo is None:
        return True
    entries = load_state(Path(path))
    # An entry load_state could not read is counted, not skipped.
    return len(entries) != len(raw["quarantined"]) or bool(active(entries, at))


def refresh_inputs(workflow: Path = WORKFLOW) -> list[str]:
    """Sorted pathspecs: the static inputs, then closure files they do not cover."""
    if quarantine_in_force():
        return list(QUARANTINE_INPUTS)
    text = (ROOT / workflow).read_text(encoding="utf-8")
    modules = sorted(path.as_posix() for path in closure(entry_points(text), checked=False))
    extra = [path for path in modules if not covered(path, STATIC_INPUTS)]
    return [*STATIC_INPUTS, *extra]


def checked_inputs(workflow: Path = WORKFLOW) -> list[str]:
    """Sorted modules a refresh loads only over CHECKED_EDGES (none while a
    quarantine is in force)."""
    if quarantine_in_force():
        return []
    text = (ROOT / workflow).read_text(encoding="utf-8")
    inputs = refresh_inputs(workflow)
    return sorted(path for path in (found.as_posix() for found in closure(entry_points(text)))
                  if not covered(path, inputs))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--workflow", type=Path, default=WORKFLOW)
    parser.add_argument("--checked", action="store_true",
                        help="the inputs update_model_changes.py --check vouches for, instead")
    args = parser.parse_args(argv)
    listing = checked_inputs if args.checked else refresh_inputs
    sys.stdout.write("".join(f"{path}\n" for path in listing(args.workflow)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
