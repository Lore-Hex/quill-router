"""Import every module under a directory with the dev-only packages hidden.

Run as a program, in a process of its own, by test_production_imports.py:
`python import_as_in_production.py DIRECTORY`. It prints a JSON object: how
many modules it imported, and the error of each that failed.
"""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Iterable, Sequence
from importlib import metadata
from importlib.machinery import ModuleSpec, PathFinder
from pathlib import Path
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

    @staticmethod
    def find_distributions(
        context: metadata.DistributionFinder.Context = metadata.DistributionFinder.Context(),  # noqa: B008
    ) -> Iterable[metadata.Distribution]:
        for distribution in PathFinder.find_distributions(context):
            if str(canonicalize_name(distribution.metadata["Name"])) in PRODUCTION:
                yield distribution


def main(directory: str) -> None:
    for name, module in list(sys.modules.items()):
        if getattr(module, "__file__", None) in HIDDEN:
            del sys.modules[name]
    sys.meta_path[sys.meta_path.index(PathFinder)] = ProductionFinder
    sys.path.insert(0, directory)
    imported, failed = 0, {}
    # By file, not by package: `python -m` also runs a module whose directory
    # has no __init__.py.
    for file in sorted(Path(directory).rglob("*.py")):
        parts = file.relative_to(directory).with_suffix("").parts
        name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        try:
            importlib.import_module(name)
            imported += 1
        except Exception as error:
            failed[name] = f"{type(error).__name__}: {error}"
    print(json.dumps({"imported": imported, "failed": failed}))


if __name__ == "__main__":
    main(sys.argv[1])
