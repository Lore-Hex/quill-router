"""Tests judge catalog freshness at a pinned instant; live monitors do not.

See tests/catalog_freshness_freeze.py and the provider_health exemption in
tests/conftest.py.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.catalog_freshness_freeze import CATALOG_FRESHNESS_INSTANT
from trusted_router import catalog_data


def test_tests_judge_catalog_freshness_before_every_committed_deadline() -> None:
    assert catalog_data._utc_now() == CATALOG_FRESHNESS_INSTANT == datetime(2000, 1, 1, tzinfo=UTC)


def _fixed_catalog_checks(source: str) -> list[int]:
    """Catch inline dates on the rolling catalog, not tests of fixed fixtures."""
    if "catalog_is_current" not in source or "MODEL_ENDPOINTS" not in source:
        return []
    lines = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(isinstance(n, ast.Name) and n.id == "MODEL_ENDPOINTS" or
                   isinstance(n, ast.Attribute) and n.attr == "MODEL_ENDPOINTS" for n in ast.walk(fn)):
            continue
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr != "catalog_is_current":
                continue
            for kw in call.keywords:
                if kw.arg == "at" and any(
                    isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] in {"datetime", "fromisoformat"}
                    and any(isinstance(arg, ast.Constant) for arg in n.args)
                    for n in ast.walk(kw.value)
                ):
                    lines.append(call.lineno)
    return lines


def test_published_catalog_checks_do_not_hardcode_calendar_dates() -> None:
    # Run 50195437837: the next ordinary manifest renewal moved the deadline
    # past a test's fixed January 1 cutoff. No prices changed for that provider.
    example = "def test_route():\n    ep = MODEL_ENDPOINTS[key]\n    assert not ep.catalog_is_current(at={})"
    assert _fixed_catalog_checks(example.format("datetime(2027, 1, 1, tzinfo=UTC)")) == [3]
    assert not _fixed_catalog_checks(example.format("ep.catalog_valid_until"))
    assert not _fixed_catalog_checks(example.replace("MODEL_ENDPOINTS", "fixture").format("datetime(2027, 1, 1)"))
    root = Path(__file__).parent
    offenders = [
        f"{path.relative_to(root)}:{line}"
        for path in sorted(root.rglob("test_*.py"))
        for line in _fixed_catalog_checks(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, f"Use the manifest deadline or a fixed fixture for catalog expiry: {offenders}"


def test_the_app_built_at_import_judges_freshness_at_the_pinned_instant() -> None:
    # conftest imports trusted_router.main, whose module-level app prewarms
    # the public catalog cache before any fixture runs.
    result = subprocess.run(  # noqa: S603 - fixed Python regression script
        [sys.executable, "-c", textwrap.dedent("""
            from trusted_router import catalog_data

            seen = []
            judge = catalog_data.ModelEndpoint.catalog_is_current

            def recording(self, *, at=None):
                seen.append(at or catalog_data._utc_now())
                return judge(self, at=at)

            catalog_data.ModelEndpoint.catalog_is_current = recording
            import tests.conftest  # noqa: F401 - builds the app, as pytest does

            from tests.catalog_freshness_freeze import CATALOG_FRESHNESS_INSTANT

            assert seen, "building the app judged no catalog freshness"
            assert set(seen) == {CATALOG_FRESHNESS_INSTANT}, sorted(set(seen))[-3:]
        """)],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.provider_health
def test_live_monitors_judge_catalog_freshness_on_the_real_clock() -> None:
    # The social-card monitor compares the catalog with cards that
    # scripts/generate_provider_og.py rendered on the real clock.
    assert abs(catalog_data._utc_now() - datetime.now(UTC)) < timedelta(minutes=1)
