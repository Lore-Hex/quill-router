"""Production code may import only what the production image installs.

The image is built with `uv sync --no-dev` (Dockerfile). Tests run with the dev
group, so a module-level import of a dev-only package passes here and crashes
the process that imports it in production.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterator
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

SOURCE = Path(__file__).parents[1] / "src" / "trusted_router"


def production_distributions() -> set[str]:
    """trusted-router's own dependencies and everything they pull in."""
    seen: set[tuple[str, frozenset[str]]] = set()
    todo = [(str(canonicalize_name("trusted-router")), frozenset[str]())]
    while todo:
        name, extras = todo.pop()
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        try:
            requirements = metadata.requires(name) or []
        except metadata.PackageNotFoundError:
            continue  # behind a marker for another platform
        for requirement in map(Requirement, requirements):
            marker = requirement.marker
            if marker is None or any(marker.evaluate({"extra": extra}) for extra in {"", *extras}):
                todo.append((str(canonicalize_name(requirement.name)), frozenset(requirement.extras)))
    return {name for name, _ in seen}


def import_time_modules(body: list[ast.stmt]) -> Iterator[str]:
    """Modules imported when the file is imported, without the TYPE_CHECKING ones."""
    for node in body:
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            yield node.module
        elif isinstance(node, ast.If):
            if "TYPE_CHECKING" not in ast.unparse(node.test):
                yield from import_time_modules(node.body)
            yield from import_time_modules(node.orelse)
        elif isinstance(node, ast.Try):
            yield from import_time_modules([*node.body, *node.orelse, *node.finalbody])
        elif isinstance(node, ast.With | ast.ClassDef):
            yield from import_time_modules(node.body)


def missing_in_production(source: str, installed: set[str]) -> list[str]:
    distributions = metadata.packages_distributions()
    missing = []
    for module in import_time_modules(ast.parse(source).body):
        root = module.split(".")[0]
        if root == "trusted_router" or root in sys.stdlib_module_names:
            continue
        if not {str(canonicalize_name(name)) for name in distributions.get(root, [])} & installed:
            missing.append(module)
    return missing


def test_production_code_imports_only_what_the_image_installs() -> None:
    installed = production_distributions()
    offenders = {
        str(path.relative_to(SOURCE)): missing
        for path in sorted(SOURCE.rglob("*.py"))
        if (missing := missing_in_production(path.read_text(encoding="utf-8"), installed))
    }
    assert offenders == {}, "add these to [project] dependencies, or do without them"


def test_a_dev_only_import_is_reported() -> None:
    installed = production_distributions()
    assert {"httpx", "fastapi", "trustedrouter"} <= installed
    source = (
        "from typing import TYPE_CHECKING\n"
        "import httpx\n"
        "from PIL import Image\n"
        "if TYPE_CHECKING:\n    import docling\n"
        "def later():\n    import docling\n"
        "try:\n    import pytest\nexcept RuntimeError:\n    pass\n"
    )
    assert missing_in_production(source, installed) == ["PIL", "pytest"]
