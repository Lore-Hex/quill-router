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
CLOCKS = {"utcnow", "iso_now"}


def _takes_the_clock_by_name(path: Path) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "trusted_router.storage_models"
        and any(alias.name in CLOCKS for alias in node.names)
        for node in ast.parse(path.read_text()).body
    )


def test_every_module_that_takes_the_clock_by_name_is_loaded_before_a_test_runs() -> None:
    src = ROOT / "src"
    takes = {
        ".".join(path.relative_to(src).with_suffix("").parts).removesuffix(".__init__")
        for path in (src / "trusted_router").rglob("*.py")
        if _takes_the_clock_by_name(path)
    }
    assert "trusted_router.storage_gcp_wallet_challenges" in takes
    # A process of its own: in this one another test may have loaded them.
    loaded = subprocess.run(  # noqa: S603 - this interpreter, fixed text
        [sys.executable, "-W", "ignore", "-c", "import json, sys, tests.conftest; print(json.dumps(sorted(sys.modules)))"],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": f"{src}:{ROOT}"}, capture_output=True, text=True, check=True, timeout=HANG,
    )
    assert takes - set(json.loads(loaded.stdout.splitlines()[-1])) == set()
