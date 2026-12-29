"""A provider_health test that names a route asks assert_still_served.

The hourly report (provider-catalog-health.yml) fails for what needs a person.
A route the price refresh took down with its reason on record is a warning in
it (tests/provider_holds.py): the refresh looks at the route again every hour
and brings it back by itself.
"""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests import provider_holds
from tests.provider_holds import assert_provider_still_serves, assert_still_served, why_dark
from trusted_router import catalog

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
ROUTE = "vendor/model@host/prepaid"
DELISTED = {"routable": False, "routable_reason": "delisted-upstream", "missing_since": "2026-12-24"}
UNCONFIRMED = {**DELISTED, "routable_reason": "upstream-revision-unconfirmed"}


def _serve(monkeypatch: pytest.MonkeyPatch, *usage_types: str) -> None:
    """What the catalog serves now: ROUTE, paid this way, or nothing."""
    served = [SimpleNamespace(id=ROUTE, usage_type=usage_type) for usage_type in usage_types]
    monkeypatch.setattr(catalog, "endpoints_for_model", lambda _model: served)


def _held(hours_ago: float, count: int = 1) -> dict[str, Any]:
    return {
        "routable": False,
        "routable_reason": "provider-route-unserved",
        "unserved_held_at": (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z"),
        "unserved_hold_count": count,
    }


@pytest.mark.parametrize(("row", "reason"), [
    (DELISTED, "delisted-upstream since 2026-12-24"),
    (UNCONFIRMED, "upstream-revision-unconfirmed since 2026-12-24"),
    (_held(1), "provider-route-unserved, held until 2026-12-26 11:00Z"),
    # The refresh ends a hold in its first run after the hold's time.
    (_held(24 + 5.9), "provider-route-unserved, held until 2026-12-25 06:06Z"),
    (_held(47, count=2), "provider-route-unserved, held until 2026-12-25 13:00Z"),
    # As the refresh reads it: a time in any zone, and one hold where the count is broken.
    ({**_held(1), "unserved_held_at": "2026-12-25T13:00:00+02:00"}, "provider-route-unserved, held until 2026-12-26 11:00Z"),
    ({**_held(1), "unserved_prior_routable": True}, "provider-route-unserved, held until 2026-12-26 11:00Z"),
    ({**_held(1), "unserved_hold_count": "9"}, "provider-route-unserved, held until 2026-12-26 11:00Z"),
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
    {**DELISTED, "missing_since": True},
    {**DELISTED, "missing_since": "unknown"},
    {**DELISTED, "missing_since": "2099-01-01"},
    {**DELISTED, "missing_since": "2026-W52"},  # on which day?
    {**DELISTED, "routable": True},
    {**UNCONFIRMED, "missing_since": None},
    {**UNCONFIRMED, "missing_since": "2099-01-01"},
    {**UNCONFIRMED, "routable": True},
    {"routable": False, "routable_reason": ["delisted-upstream"]},
    {"routable": False, "routable_reason": "upstream-output-limit-unenforced"},  # given by hand
    {"routable": False, "routable_reason": "provider-canary-failed"},  # lifted by hand at some providers
    {"routable": False, "routable_reason": "provider-route-unserved"},
    {**_held(1), "unserved_held_at": "yesterday"},
    {**_held(1), "unserved_held_at": "2026-12-25T11:00:00"},  # in which zone?
    {**_held(1), "unserved_held_at": "0001-01-01T00:00:00+01:00"},  # before all time in UTC
    {**_held(1), "unserved_prior_routable": False},  # dark before, and dark after
    _held(-1),  # held in an hour from now
    _held(24 + 6.1),  # should have ended
    _held(48 + 6.1, count=2),
    {**_held(24 + 6.1), "unserved_hold_count": 18.0},
])
def test_nothing_else_explains_one(row: dict[str, Any]) -> None:
    assert why_dark(row, now=NOW) is None


def test_a_named_route_is_served_or_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
    monkeypatch.setattr(provider_holds, "committed_rows", lambda provider, model: rows.get((provider, model), []))

    _serve(monkeypatch, "Credits")
    assert assert_still_served(ROUTE)
    _serve(monkeypatch, "BYOK")
    with pytest.raises(AssertionError, match="vendor/model@host/prepaid is a BYOK route"):
        assert_still_served(ROUTE)
    _serve(monkeypatch)
    with pytest.raises(AssertionError, match="vendor/model@host/prepaid is not served"):
        assert_still_served(ROUTE)
    rows["host", "vendor/model"] = [{"routable": True}]
    with pytest.raises(AssertionError, match="recorded no reason"):
        assert_still_served(ROUTE)
    rows["host", "vendor/model"] = [DELISTED]
    with pytest.warns(UserWarning, match="vendor/model@host/prepaid is not served: delisted-upstream since 2026-12-24"):
        assert_still_served(ROUTE)
    # Listed again under another name of the provider's: that row should route.
    rows["host", "vendor/model"] = [DELISTED, {"routable": True}]
    with pytest.raises(AssertionError, match="recorded no reason"):
        assert_still_served(ROUTE)


@pytest.mark.parametrize("row", [DELISTED, UNCONFIRMED], ids=["delisted", "revision-unconfirmed"])
def test_a_route_others_depend_on_needs_a_hold_that_ends(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> None:
    monkeypatch.setattr(provider_holds, "committed_rows", lambda *_: [row])
    _serve(monkeypatch)
    with pytest.warns(UserWarning):
        assert not assert_still_served(ROUTE)
    with pytest.raises(AssertionError, match="recorded no reason"):
        assert_still_served(ROUTE, timed_hold_only=True)


def test_a_route_in_an_expired_file_is_not_served(monkeypatch: pytest.MonkeyPatch) -> None:
    route = next(iter(catalog.MODEL_ENDPOINTS))
    model = catalog.MODEL_ENDPOINTS[route].model_id
    monkeypatch.setattr(provider_holds, "committed_rows", lambda *_: [{"routable": True}])
    monkeypatch.setattr(catalog, "endpoints_for_model", lambda model_id: {model: [catalog.MODEL_ENDPOINTS[route]]}[model_id])
    assert assert_still_served(route)
    monkeypatch.setattr(catalog, "endpoints_for_model", lambda _: [])
    with pytest.raises(AssertionError, match="recorded no reason"):
        assert_still_served(route)


def test_a_hold_explains_a_byok_route_only_where_the_providers_file_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    held = _held(1) | {"unserved_held_at": datetime.now(UTC).isoformat()}
    row = {"now": held}
    monkeypatch.setattr(provider_holds, "committed_rows", lambda *_: [row["now"]])
    monkeypatch.setattr(provider_holds, "_AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS", frozenset({"strict"}))
    _serve(monkeypatch)

    with pytest.warns(UserWarning):
        assert not assert_still_served("vendor/model@host/prepaid")
    with pytest.raises(AssertionError, match="recorded no reason"):
        assert_still_served("vendor/model@host/byok")
    with pytest.warns(UserWarning):
        assert not assert_still_served("vendor/model@strict/byok")
    row["now"] = DELISTED  # the provider has no such model for anybody
    with pytest.warns(UserWarning):
        assert not assert_still_served("vendor/model@host/byok")


def test_a_hold_on_the_prepaid_route_does_not_hide_a_lost_byok_route(monkeypatch: pytest.MonkeyPatch) -> None:
    held = _held(1) | {"unserved_held_at": datetime.now(UTC).isoformat()}
    monkeypatch.setattr(provider_holds, "committed_rows", lambda *_: [held])
    both, prepaid_only = SimpleNamespace(supports_byok=True), SimpleNamespace(supports_byok=False)
    monkeypatch.setattr(catalog, "PROVIDERS", {"host": both, "shop": prepaid_only})
    byok = SimpleNamespace(id="vendor/model@host/byok", usage_type="BYOK")

    monkeypatch.setattr(catalog, "endpoints_for_model", lambda _: [byok])
    with pytest.warns(UserWarning):
        assert not assert_provider_still_serves("vendor/model", "host")
    monkeypatch.setattr(catalog, "endpoints_for_model", lambda _: [])
    with pytest.warns(UserWarning), pytest.raises(AssertionError, match="host/byok is not served"):
        assert_provider_still_serves("vendor/model", "host")
    with pytest.warns(UserWarning):
        assert not assert_provider_still_serves("vendor/model", "shop")
    _serve(monkeypatch, "Credits")
    assert assert_provider_still_serves("vendor/model", "host")


@pytest.mark.parametrize("name", ["vendor/model@host", "vendor/model@host/prepaidd", "vendor/model", "@host/prepaid"])
def test_a_misspelled_route_is_not_explained(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provider_holds, "committed_rows", lambda *_: [DELISTED])
    with pytest.raises(AssertionError, match="is no route"):
        assert_still_served(name)


# The id of a route, whole or as an f-string leaves its fixed parts.
_ROUTE_TEXT = re.compile(r"@$|@[a-z0-9-]*/(?:prepaid|byok)?$|/(?:prepaid|byok)$")


def _names_a_route(node: ast.AST) -> bool:
    """A string with a route's id in it, or a parameter called endpoint_id."""
    texts = [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    names = [n.id for n in ast.walk(node) if isinstance(n, ast.Name)]
    return any(_ROUTE_TEXT.search(text) for text in texts) or "endpoint_id" in names


def _demands_a_named_route(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """`assert <route> in <endpoints>`, and nothing that asks why it is not."""
    return any(
        isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare)
        and any(isinstance(operator, ast.In) for operator in node.test.ops) and _names_a_route(node.test.left)
        for node in ast.walk(function)
    )


def _health_tests(source: str) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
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
    ('assert f"{model}@{host}/{kind}" in endpoints', True),
    ('assert "alerts@example.com" in recipients', False),
])
def test_the_guard_sees_the_usual_forms(line: str, found: bool) -> None:
    [function] = _health_tests(f"@pytest.mark.provider_health\ndef test_x():\n    {line}\n")
    assert _demands_a_named_route(function) is found
