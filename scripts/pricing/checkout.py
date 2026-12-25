"""The scripts that write the catalog write to the checkout they belong to."""
from __future__ import annotations

from pathlib import Path

from trusted_router import refreshed_data

DATA = Path(__file__).resolve().parents[2] / "src/trusted_router/data"


def require_own_data() -> None:
    """Stop unless trusted_router, and so every file these scripts read and
    write, is this checkout's: not another checkout's or an installed copy, and
    not the test suite's frozen files."""
    if refreshed_data.DIRECTORY.resolve() != DATA:
        raise SystemExit(f"refusing to run: the catalog in use is {refreshed_data.DIRECTORY}, not {DATA}; "
                         "use `uv run` from this checkout, without TR_TEST_CATALOG")
