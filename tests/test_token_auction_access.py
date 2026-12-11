"""Tests for Pool workspace allow-list access and overload settings."""

from __future__ import annotations

import subprocess
import sys

import pytest
from pydantic import ValidationError

from trusted_router.config import (
    Settings,
    parse_auction_allowed_workspaces,
    parse_auction_overload_statuses,
)
from trusted_router.token_auction.access import selling_allowed, workspace_allowed


def test_access_import_stays_light() -> None:
    code = (
        "import sys, trusted_router.token_auction.access; "
        "forbidden = ('psycopg', 'psycopg_pool', 'trusted_router.token_auction.book', "
        "'trusted_router.config'); "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "assert not loaded, f'unexpectedly imported: {loaded}'"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_parse_auction_allowed_workspaces_valid() -> None:
    assert parse_auction_allowed_workspaces("") == frozenset()
    assert parse_auction_allowed_workspaces("   ") == frozenset()
    assert parse_auction_allowed_workspaces("ws-1") == frozenset({"ws-1"})
    assert parse_auction_allowed_workspaces(" ws-1 , ws-2 ") == frozenset({"ws-1", "ws-2"})
    assert parse_auction_allowed_workspaces(",ws-1, , ws-2,") == frozenset({"ws-1", "ws-2"})
    assert parse_auction_allowed_workspaces("ws-1,ws-1") == frozenset({"ws-1"})


@pytest.mark.parametrize("raw", [",", " , ", ",,", " , , "])
def test_parse_auction_allowed_workspaces_rejects_commas_without_ids(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_auction_allowed_workspaces(raw)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test", auction_allowed_workspaces=raw)


def test_workspace_allowed_empty_listed_and_unlisted() -> None:
    open_cfg = Settings(_env_file=None, environment="test", auction_allowed_workspaces="")
    assert open_cfg.auction_allowed_workspace_ids == frozenset()
    assert workspace_allowed(open_cfg, "ws-any") is True
    assert workspace_allowed(open_cfg, "ws-other") is True

    spaces_cfg = Settings(_env_file=None, environment="test", auction_allowed_workspaces="   ")
    assert spaces_cfg.auction_allowed_workspace_ids == frozenset()
    assert workspace_allowed(spaces_cfg, "ws-any") is True

    scoped_cfg = Settings(
        _env_file=None,
        environment="test",
        auction_allowed_workspaces=" ws-alpha , , ws-beta , ",
    )
    assert scoped_cfg.auction_allowed_workspace_ids == frozenset({"ws-alpha", "ws-beta"})
    assert workspace_allowed(scoped_cfg, "ws-alpha") is True
    assert workspace_allowed(scoped_cfg, "ws-beta") is True
    assert workspace_allowed(scoped_cfg, "ws-gamma") is False


def test_allowed_workspaces_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TR_AUCTION_ALLOWED_WORKSPACES", "ws-env-1, ws-env-2")
    cfg = Settings(_env_file=None, environment="test")
    assert cfg.auction_allowed_workspace_ids == frozenset({"ws-env-1", "ws-env-2"})
    assert workspace_allowed(cfg, "ws-env-1") is True
    assert workspace_allowed(cfg, "ws-env-3") is False


@pytest.mark.parametrize("listed", ["", "ws-alpha"])
def test_only_a_listed_provider_sells_whoever_may_buy(listed: str) -> None:
    off = Settings(_env_file=None, environment="test", auction_allowed_workspaces=listed)
    assert workspace_allowed(off, "ws-alpha") is True
    assert selling_allowed(off, "prov-a", "ws-alpha") is False

    on = Settings(
        _env_file=None,
        environment="test",
        auction_allowed_workspaces=listed,
        auction_selling_providers=" prov-a , , prov-b,",
    )
    assert on.auction_selling_provider_slugs == frozenset({"prov-a", "prov-b"})
    for provider in ("prov-a", "prov-b"):
        assert selling_allowed(on, provider, "ws-alpha") is True
        assert selling_allowed(on, provider, "ws-beta") is (listed == "")
    for provider in ("prov", "prov-c", "", "prov-a,prov-b", "PROV-A"):
        assert selling_allowed(on, provider, "ws-alpha") is False


@pytest.mark.parametrize("raw", ["", " ", ",", " , "])
def test_an_empty_selling_list_lets_nobody_sell(raw: str) -> None:
    cfg = Settings(_env_file=None, environment="test", auction_selling_providers=raw)
    assert cfg.auction_selling_provider_slugs == frozenset()
    assert selling_allowed(cfg, "", "ws-alpha") is False
    assert selling_allowed(cfg, "prov-a", "ws-alpha") is False


def test_overload_statuses_default_exact_set() -> None:
    cfg = Settings(_env_file=None, environment="test")
    expected = frozenset({401, 402, 403, 404, 408, 429} | set(range(500, 600)))
    assert cfg.auction_overload_status_set == expected
    assert parse_auction_overload_statuses(cfg.auction_overload_statuses) == expected
    for excluded in (400, 413, 415, 422, 499):
        assert excluded not in cfg.auction_overload_status_set


def test_parse_auction_overload_statuses_valid_shapes() -> None:
    assert parse_auction_overload_statuses("429") == frozenset({429})
    assert parse_auction_overload_statuses("100, 599") == frozenset({100, 599})
    assert parse_auction_overload_statuses("500-503") == frozenset({500, 501, 502, 503})
    assert parse_auction_overload_statuses(" 429 , , 500 - 502 , 529 , ") == frozenset(
        {429, 500, 501, 502, 529}
    )
    assert parse_auction_overload_statuses("529-529") == frozenset({529})


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        ",",
        " , , ",
        "abc",
        "429,abc",
        "500-abc",
        "505-500",
        "99",
        "600",
        "99-105",
        "595-600",
        "500-",
        "-500",
        "500-501-502",
        "4_29",
        "+429",
    ],
)
def test_parse_auction_overload_statuses_refusals(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_auction_overload_statuses(raw)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test", auction_overload_statuses=raw)


def test_overload_statuses_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TR_AUCTION_OVERLOAD_STATUSES", "429, 529, 502 - 504")
    cfg = Settings(_env_file=None, environment="test")
    assert cfg.auction_overload_status_set == frozenset({429, 502, 503, 504, 529})


def test_overload_report_and_window_defaults_and_bounds() -> None:
    default_cfg = Settings(_env_file=None, environment="test")
    assert default_cfg.auction_overload_reports == 3
    assert default_cfg.auction_overload_window_seconds == 300

    for valid_reports in (1, 3, 1000):
        cfg = Settings(_env_file=None, environment="test", auction_overload_reports=valid_reports)
        assert cfg.auction_overload_reports == valid_reports
    for invalid_reports in (0, -1, 1001):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, environment="test", auction_overload_reports=invalid_reports)

    for valid_window in (1, 300, 86_400):
        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_overload_window_seconds=valid_window,
        )
        assert cfg.auction_overload_window_seconds == valid_window
    for invalid_window in (0, -10, 86_401):
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None,
                environment="test",
                auction_overload_window_seconds=invalid_window,
            )
