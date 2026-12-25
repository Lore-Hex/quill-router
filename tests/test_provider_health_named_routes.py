"""A provider_health test that names a route asks assert_still_served.

The hourly report (provider-catalog-health.yml) fails for what needs a person.
A route the price refresh took down with its reason on record is a warning in
it (tests/provider_holds.py): the refresh looks at the route again every hour
and brings it back by itself.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests import provider_holds
from tests.provider_holds import assert_still_served, why_dark

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
ROUTE = "vendor/model@host/prepaid"


def _held(hours_ago: float, count: int = 1) -> dict[str, Any]:
    return {
        "routable": False,
        "routable_reason": "provider-route-unserved",
        "unserved_held_at": (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z"),
        "unserved_hold_count": count,
    }


@pytest.mark.parametrize(("row", "reason"), [
    ({"routable": False, "routable_reason": "delisted-upstream", "missing_since": "2026-12-24"},
     "delisted-upstream since 2026-12-24"),
    ({"routable": False, "routable_reason": "provider-canary-failed"}, "provider-canary-failed"),
    (_held(1), "provider-route-unserved, held until 2026-12-26 11:00Z"),
    # The refresh ends a hold in its first run after the hold's time.
    (_held(24 + 5.9), "provider-route-unserved, held until 2026-12-25 06:06Z"),
    (_held(47, count=2), "provider-route-unserved, held until 2026-12-25 13:00Z"),
])
def test_the_refreshs_own_reasons_explain_a_dark_route(row: dict[str, Any], reason: str) -> None:
    assert why_dark(row, now=NOW) == reason


@pytest.mark.parametrize("row", [
    {},  # no row: the provider's file lost it
    {"routable": True},  # listed, and still without a route
    {"status": 1},
    {"routable": False},
    {"routable": False, "routable_reason": "operator-hold"},
    {"routable": False, "routable_reason": "price-unavailable"},
    {"routable": False, "routable_reason": "delisted-upstream"},  # since when?
    {"routable": False, "routable_reason": "provider-route-unserved"},
    _held(24 + 6.1),  # should have ended
    _held(48 + 6.1, count=2),
])
def test_nothing_else_explains_one(row: dict[str, Any]) -> None:
    assert why_dark(row, now=NOW) is None


def test_a_named_route_is_served_or_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    monkeypatch.setattr(provider_holds, "committed_row", lambda provider, model: rows.get((provider, model)))

    assert_still_served(ROUTE, {ROUTE})
    with pytest.raises(AssertionError, match="vendor/model@host/prepaid is not served"):
        assert_still_served(ROUTE, set())
    rows["host", "vendor/model"] = {"routable": True}
    with pytest.raises(AssertionError, match="recorded no reason"):
        assert_still_served(ROUTE, set())
    rows["host", "vendor/model"] = {
        "routable": False, "routable_reason": "delisted-upstream", "missing_since": "2026-12-24",
    }
    with pytest.warns(UserWarning, match="vendor/model@host/prepaid is not served: delisted-upstream since 2026-12-24"):
        assert_still_served(ROUTE, set())


def _demands_a_named_route(function: ast.FunctionDef) -> bool:
    """`assert <a route's id> in <endpoints>`: an id is a string with an @, or a
    parameter called endpoint_id."""
    for node in ast.walk(function):
        if not (isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare)):
            continue
        compared = node.test
        if not any(isinstance(operator, ast.In) for operator in compared.ops):
            continue
        texts = [n.value for n in ast.walk(compared.left) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        names = [n.id for n in ast.walk(compared.left) if isinstance(n, ast.Name)]
        if any("@" in text for text in texts) or "endpoint_id" in names:
            return True
    return False


def _health_tests(source: str) -> list[ast.FunctionDef]:
    return [
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef)
        and any(isinstance(d, ast.Attribute) and d.attr == "provider_health" for d in node.decorator_list)
    ]


def test_health_tests_that_name_a_route_accept_the_refreshs_reasons() -> None:
    wrong = [
        f"{path.name}::{function.name}"
        for path in sorted(Path(__file__).parent.rglob("test_*.py"))
        if "provider_health" in (source := path.read_text(encoding="utf-8"))
        for function in _health_tests(source)
        if _demands_a_named_route(function)
    ]
    assert wrong == [], f"use tests.provider_holds.assert_still_served in {wrong}"


@pytest.mark.parametrize(("line", "found"), [
    ('assert "z-ai/glm-5.3@venice/prepaid" in MODEL_ENDPOINTS', True),
    ('assert f"{model}@venice/prepaid" in endpoints', True),
    ("assert endpoint_id in MODEL_ENDPOINTS, endpoint_id", True),
    ('assert_still_served(f"{model}@venice/prepaid")', False),
    ('assert "z-ai/glm-5.3@venice/prepaid" not in MODEL_ENDPOINTS', False),
    ('assert "z-ai/glm-5.3" in MODELS', False),
])
def test_the_guard_sees_the_usual_forms(line: str, found: bool) -> None:
    [function] = _health_tests(f"@pytest.mark.provider_health\ndef test_x():\n    {line}\n")
    assert _demands_a_named_route(function) is found
