"""No module may first load, and copy the store's clock, while a test fakes it."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.clock_readers import LOADED_BEFORE_ANY_TEST

SRC = Path(__file__).resolve().parents[1] / "src"
CLOCKS = {"utcnow", "iso_now"}


def modules_that_copy_the_clock() -> set[str]:
    found = set()
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "storage_models" not in text or not any(clock in text for clock in CLOCKS):
            continue
        for node in ast.parse(text).body:
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "trusted_router.storage_models"
                and CLOCKS & {alias.name for alias in node.names}
            ):
                found.add(".".join(path.relative_to(SRC).with_suffix("").parts))
    return found


def test_every_module_that_copies_the_clock_loads_before_any_test() -> None:
    copies = modules_that_copy_the_clock()
    assert "trusted_router.storage_gcp_wallet_challenges" in copies
    late = {name.removesuffix(".__init__") for name in copies} - LOADED_BEFORE_ANY_TEST
    assert not late, f"import these in tests/clock_readers.py: {sorted(late)}"
