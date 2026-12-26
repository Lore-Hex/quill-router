"""Every module that takes the clock by name takes the real one.

tests/conftest.py loads them all before a test can stop the clock. Until it did, a
wallet's sign-in test failed in any process where a settle test, with its clock
stopped, had been the first to load the Spanner store: each new challenge there was
made already expired.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.patience import HANG

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
CLOCKS = {"utcnow", "iso_now"}


def _module(path: Path) -> str:
    return ".".join(path.relative_to(SRC).with_suffix("").parts).removesuffix(".__init__")


def _modules_with_a_clock() -> tuple[set[str], set[str]]:
    """The modules that define a clock of ours, and those that take one by name:
    from its own module, or from one that has taken it (`storage` hands it on)."""
    bodies = {_module(path): ast.parse(path.read_text()).body for path in (SRC / "trusted_router").rglob("*.py")}
    defines = {
        module for module, body in bodies.items()
        if any(isinstance(node, ast.FunctionDef) and node.name in CLOCKS for node in body)
    }
    takes: set[str] = set()
    while True:
        more = {
            module for module, body in bodies.items()
            if any(
                isinstance(node, ast.ImportFrom)
                and node.module in defines | takes
                and any(alias.name in CLOCKS for alias in node.names)
                for node in body
            )
        }
        if more == takes:
            return defines, takes
        takes = more


def test_every_module_that_takes_the_clock_by_name_is_loaded_before_a_test_runs() -> None:
    defines, takes = _modules_with_a_clock()
    assert defines == {"trusted_router.spend_windows", "trusted_router.storage_models"}
    # One takes it from its own module, one from a module that hands it on, one the other clock.
    assert takes >= {
        "trusted_router.storage_gcp_wallet_challenges",
        "trusted_router.storage_gcp",
        "trusted_router.storage_gcp_strict_budget",
    }
    # A process of its own: in this one another test may have loaded them.
    loaded = subprocess.run(  # noqa: S603 - this interpreter, fixed text
        [sys.executable, "-W", "ignore", "-c", "import json, sys, tests.conftest; print(json.dumps(sorted(sys.modules)))"],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": f"{SRC}:{ROOT}"}, capture_output=True, text=True, check=True, timeout=HANG,
    )
    assert takes - set(json.loads(loaded.stdout.splitlines()[-1])) == set()
