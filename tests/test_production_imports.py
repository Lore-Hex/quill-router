"""Production code may import only what the production image installs.

The image is built with `uv sync --no-dev` (Dockerfile), and the tests run with
the dev group. An import of a dev-only package passes every other test and
stops the process that needs it in production.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = Path(__file__).with_name("import_as_in_production.py")


def import_as_in_production(tmp_path: Path, directory: Path) -> dict[str, Any]:
    """In a process of its own, with no settings and nothing of the checkout beside it."""
    done = subprocess.run(  # noqa: S603 -- this interpreter on a file beside this one
        [sys.executable, str(PROGRAM), str(directory)],
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    result: dict[str, Any] = json.loads(done.stdout.splitlines()[-1])
    return result


def test_every_production_module_imports_without_the_dev_packages(tmp_path: Path) -> None:
    result = import_as_in_production(tmp_path, ROOT / "src")
    assert result["failed"] == {}, "add the package to [project] dependencies, or do without it"
    assert result["imported"] > 400


def committed(name: str) -> dict[str, Any]:
    show = subprocess.run(  # noqa: S603 -- fixed arguments
        ["git", "show", f"HEAD:{name}"],  # noqa: S607
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    return tomllib.loads(show.stdout)


def test_the_lock_carries_the_production_dependencies() -> None:
    """The image installs uv.lock as it is (`--frozen`), whatever pyproject.toml says.

    Both are read as committed: `uv run` brings a stale uv.lock up to date.
    """
    project = committed("pyproject.toml")["project"]
    wanted = {
        (canonicalize_name(item.name), frozenset(item.extras), item.specifier)
        for item in map(Requirement, project["dependencies"])
    }
    lock = committed("uv.lock")
    [own] = [package for package in lock["package"] if package["name"] == "trusted-router"]
    locked = {
        (canonicalize_name(item["name"]), frozenset(item.get("extras", [])), SpecifierSet(item.get("specifier", "")))
        for item in own["metadata"]["requires-dist"]
    }
    assert locked == wanted, "run `uv lock` and commit uv.lock"


def test_a_dev_only_import_is_found_wherever_it_stands(tmp_path: Path) -> None:
    package = tmp_path / "code" / "sample"
    (package / "bare").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    modules = {
        "plain": "from PIL import Image\n",
        "branch": "from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    import PIL\n",
        "handler": "try:\n    import no_such_module\nexcept ImportError:\n    import PIL\n",
        "matched": "match 1:\n    case 1:\n        import PIL\n",
        "optional": "from bs4.builder import LXMLTreeBuilder\n",
        "bare/inside": "import PIL\n",
        "version": "from importlib.metadata import version\nversion('pillow')\n",
        "fine": "import bs4\nimport httpx\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import PIL\n",
        "later": "def draw():\n    import PIL\n",
    }
    for name, source in modules.items():
        (package / f"{name}.py").write_text(source)
    result = import_as_in_production(tmp_path, tmp_path / "code")
    assert set(result["failed"]) == {f"sample.{name.replace('/', '.')}" for name in modules} - {"sample.fine", "sample.later"}
    assert result["imported"] == 3
