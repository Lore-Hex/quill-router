"""Route inventory, surface isolation, sync-handler, and URL-map routing tests for Pool."""

from __future__ import annotations

import inspect

import pytest
from fastapi import FastAPI

from tests.route_inventory import effective_routes, route_methods
from tests.test_service_surface_routing import (
    URL_MAP,
    _concrete,
    _emitted_backend,
    _emitted_map,
)
from trusted_router.config import Settings
from trusted_router.main import create_app

EXPECTED_API_POOL_ROUTE_METHODS: frozenset[tuple[str, str]] = frozenset(
    {
        ("/pool/orders", "GET"),
        ("/v1/pool/orders", "GET"),
        ("/v1/pool/prices", "GET"),
    }
)

EXPECTED_CONSOLE_POOL_ROUTE_METHODS: frozenset[tuple[str, str]] = frozenset(
    {
        ("/provider/{provider}/offers", "GET"),
        ("/provider/{provider}/offers", "POST"),
        ("/provider/{provider}/offers/{offer_id:path}/turn-on", "POST"),
        ("/provider/{provider}/offers/{offer_id:path}/pause", "POST"),
        ("/provider/{provider}/offers/{offer_id:path}/withdraw", "POST"),
        ("/provider/{provider}/offers/{offer_id:path}/limit", "POST"),
        ("/provider/{provider}/offers/{offer_id:path}/capacity", "POST"),
        ("/provider/{provider}/pool", "GET"),
        ("/provider/{provider}/pool.csv", "GET"),
        ("/console/pool", "GET"),
        ("/console/pool/orders/{order_id:path}", "GET"),
    }
)

EXPECTED_PUBLIC_POOL_ROUTE_METHODS: frozenset[tuple[str, str]] = frozenset(
    {
        ("/docs/pool", "GET"),
        ("/docs/pool", "HEAD"),
        ("/docs/pool/", "GET"),
        ("/docs/pool/", "HEAD"),
        ("/docs/pool/providers", "GET"),
        ("/docs/pool/providers", "HEAD"),
        ("/docs/pool/providers/", "GET"),
        ("/docs/pool/providers/", "HEAD"),
    }
)

EXPECTED_API_POOL_PATHS: frozenset[str] = frozenset(
    path for path, _ in EXPECTED_API_POOL_ROUTE_METHODS
)
EXPECTED_CONSOLE_POOL_PATHS: frozenset[str] = frozenset(
    path for path, _ in EXPECTED_CONSOLE_POOL_ROUTE_METHODS
)
EXPECTED_PUBLIC_POOL_PATHS: frozenset[str] = frozenset(
    path for path, _ in EXPECTED_PUBLIC_POOL_ROUTE_METHODS
)

ALL_SURFACES = ("combined", "control", "public", "actions", "internal", "observer", "settle-drain")
CONSOLE_SURFACES = ("combined", "control")
PUBLIC_SURFACES = ("combined", "public", "observer")


def _build_app(
    surface: str,
    *,
    auction_enabled: bool = False,
    auction_docs_enabled: bool = False,
) -> FastAPI:
    extra: dict[str, object] = {}
    if auction_enabled:
        extra["auction_database_url"] = "postgresql://unused@127.0.0.1:9/unused"
    settings = Settings(
        _env_file=None,
        environment="test",
        service_surface=surface,
        auction_enabled=auction_enabled,
        auction_docs_enabled=auction_docs_enabled,
        **extra,
    )
    return create_app(settings, configure_store_arg=False, init_observability=False)


def _is_pool_path(path: str) -> bool:
    return (
        "pool" in path.lower()
        or path == "/provider/{provider}/offers"
        or path.startswith("/provider/{provider}/offers/")
    )


def _assert_sync_pool_handlers(
    app: FastAPI,
    expected_methods: frozenset[tuple[str, str]],
) -> None:
    inspected: set[tuple[str, str]] = set()
    for path, route in effective_routes(app):
        if not _is_pool_path(path):
            continue
        endpoint = getattr(route, "endpoint", None)
        assert endpoint is not None, f"{path} missing endpoint"
        assert inspect.isfunction(endpoint), f"{path} endpoint is not a plain function"
        assert not inspect.iscoroutinefunction(endpoint), (
            f"{path} handler {endpoint.__qualname__} must be plain def, not async def"
        )
        for method in getattr(route, "methods", set()) or set():
            inspected.add((path, method))
    assert inspected == expected_methods


@pytest.mark.parametrize("surface", ALL_SURFACES)
def test_both_switches_off_mount_only_api_routes_on_control_surfaces(surface: str) -> None:
    """With both switches off, only the orders and tape APIs mount, both on control surfaces."""
    app_off = _build_app(surface, auction_enabled=False, auction_docs_enabled=False)
    methods_off = route_methods(app_off)
    expected_api = (
        EXPECTED_API_POOL_ROUTE_METHODS if surface in CONSOLE_SURFACES else frozenset()
    )

    pool_methods = {(path, method) for path, method in methods_off if _is_pool_path(path)}
    assert pool_methods == expected_api
    assert methods_off.isdisjoint(EXPECTED_CONSOLE_POOL_ROUTE_METHODS)
    assert methods_off.isdisjoint(EXPECTED_PUBLIC_POOL_ROUTE_METHODS)
    _assert_sync_pool_handlers(app_off, expected_api)


@pytest.mark.parametrize("surface", ALL_SURFACES)
def test_docs_switch_only_mounts_public_pool_docs_on_public_surfaces(surface: str) -> None:
    app_off = _build_app(surface, auction_enabled=False, auction_docs_enabled=False)
    app_docs = _build_app(surface, auction_enabled=False, auction_docs_enabled=True)

    methods_off = route_methods(app_off)
    methods_docs = route_methods(app_docs)
    expected_added = (
        EXPECTED_PUBLIC_POOL_ROUTE_METHODS
        if surface in PUBLIC_SURFACES
        else frozenset()
    )
    expected_total = expected_added | (
        EXPECTED_API_POOL_ROUTE_METHODS if surface in CONSOLE_SURFACES else frozenset()
    )

    assert methods_docs.isdisjoint(EXPECTED_CONSOLE_POOL_ROUTE_METHODS)
    assert methods_docs - methods_off == expected_added
    pool_methods = {(path, method) for path, method in methods_docs if _is_pool_path(path)}
    assert pool_methods == expected_total
    _assert_sync_pool_handlers(app_docs, expected_total)


@pytest.mark.parametrize("surface", ALL_SURFACES)
def test_auction_enabled_mounts_exact_pool_routes_per_surface(surface: str) -> None:
    app_off = _build_app(surface, auction_enabled=False, auction_docs_enabled=False)
    app_on = _build_app(surface, auction_enabled=True, auction_docs_enabled=False)

    methods_off = route_methods(app_off)
    methods_on = route_methods(app_on)
    expected_added: frozenset[tuple[str, str]] = (
        (EXPECTED_CONSOLE_POOL_ROUTE_METHODS if surface in CONSOLE_SURFACES else frozenset())
        | (EXPECTED_PUBLIC_POOL_ROUTE_METHODS if surface in PUBLIC_SURFACES else frozenset())
    )
    expected_total = expected_added | (
        EXPECTED_API_POOL_ROUTE_METHODS if surface in CONSOLE_SURFACES else frozenset()
    )

    assert methods_on - methods_off == expected_added
    pool_methods = {(path, method) for path, method in methods_on if _is_pool_path(path)}
    assert pool_methods == expected_total
    _assert_sync_pool_handlers(app_on, expected_total)


def test_pool_paths_route_to_same_backend_as_console_and_provider() -> None:
    emitted = _emitted_map()
    console_surface = URL_MAP.route_surface("/console")
    provider_surface = URL_MAP.route_surface("/provider")
    assert console_surface == provider_surface == "control"

    console_backend = _emitted_backend(emitted, "/console")
    provider_backend = _emitted_backend(emitted, "/provider")
    assert console_backend == provider_backend

    for path in sorted(EXPECTED_CONSOLE_POOL_PATHS | EXPECTED_API_POOL_PATHS):
        concrete = _concrete(path)
        assert URL_MAP.route_surface(concrete) == console_surface, path
        assert _emitted_backend(emitted, concrete) == console_backend, path
