"""Import every module of a package with the dev-only packages hidden.

Run as a program, in a process of its own, by test_production_imports.py:
`python import_as_in_production.py PACKAGE [DIRECTORY]`. It prints a JSON
object: how many modules it imported, and the error of each that failed.
"""

from __future__ import annotations

import importlib
import json
import pkgutil
import sys
from collections.abc import Sequence
from importlib import metadata
from importlib.machinery import ModuleSpec, PathFinder
from types import ModuleType

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def production_distributions() -> set[str]:
    """trusted-router's own dependencies and everything they pull in.

    That is what `uv sync --no-dev` installs in the image (Dockerfile).
    """
    seen: set[tuple[str, frozenset[str]]] = set()
    todo = [("trusted-router", frozenset[str]())]
    while todo:
        name, extras = todo.pop()
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        try:
            requirements = metadata.requires(name) or []
        except metadata.PackageNotFoundError:
            continue  # wanted on another platform only
        for requirement in map(Requirement, requirements):
            marker = requirement.marker
            if marker is None or any(marker.evaluate({"extra": extra}) for extra in {"", *extras}):
                todo.append((str(canonicalize_name(requirement.name)), frozenset(requirement.extras)))
    return {name for name, _ in seen}


PRODUCTION = production_distributions()
HIDDEN = {
    str(distribution.locate_file(file))
    for distribution in metadata.distributions()
    if str(canonicalize_name(distribution.metadata["Name"])) not in PRODUCTION
    for file in distribution.files or []
    if file.suffix in {".py", ".so"}
}


class ProductionFinder(PathFinder):
    """The ordinary finder, except that a dev-only package is not there."""

    @classmethod
    def find_spec(
        cls, fullname: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        spec = super().find_spec(fullname, path, target)
        return None if spec is not None and spec.origin in HIDDEN else spec


def main(package: str, directory: str | None = None) -> None:
    if directory is not None:
        sys.path.insert(0, directory)
    for name, module in list(sys.modules.items()):
        if getattr(module, "__file__", None) in HIDDEN:
            del sys.modules[name]
    sys.meta_path[sys.meta_path.index(PathFinder)] = ProductionFinder
    imported, failed = 0, {}
    walk = pkgutil.walk_packages(importlib.import_module(package).__path__, f"{package}.", onerror=lambda _: None)
    for module_info in walk:
        if module_info.name.endswith(".__main__"):
            continue
        try:
            importlib.import_module(module_info.name)
            imported += 1
        except Exception as error:
            failed[module_info.name] = f"{type(error).__name__}: {error}"
    print(json.dumps({"imported": imported, "failed": failed}))


if __name__ == "__main__":
    main(*sys.argv[1:])
