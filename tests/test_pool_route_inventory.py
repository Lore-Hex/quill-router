"""Route inventory, surface isolation, sync-handler, and URL-map routing tests for Pool."""

from __future__ import annotations

import inspect

import pytest
from fastapi import FastAPI

from tests.route_inventory import effective_routes, route_methods, route_paths
from tests.test_service_surface_routing import (
    URL_MAP,
    _concrete,
    _emitted_backend,
    _emitted_map,
)
from trusted_router.config import Settings
from trusted_router.main import create_app

EXPECTED_POOL_ROUTE_METHODS: frozenset[tuple[str, str]] = frozenset(
    {
        ("/provider/{provider}/offers", "GET"),
        ("/provider/{provider}/offers", "POST"),
        ("/provider/{provider}/offers/{offer_id}/turn-on", "POST"),
        ("/provider/{provider}/offers/{offer_id}/pause", "POST"),
        ("/provider/{provider}/offers/{offer_id}/withdraw", "POST"),
        ("/provider/{provider}/offers/{offer_id}/limit", "POST"),
        ("/provider/{provider}/offers/{offer_id}/capacity", "POST"),
        ("/provider/{provider}/pool", "GET"),
        ("/provider/{provider}/pool.csv", "GET"),
        ("/console/pool", "GET"),
        ("/console/pool/orders/{order_id}", "GET"),
    }
)

EXPECTED_POOL_PATHS: frozenset[str] = frozenset(path for path, _ in EXPECTED_POOL_ROUTE_METHODS)

CONSOLE_SURFACES = ("combined", "control")
NON_CONSOLE_SURFACES = ("public", "actions", "internal", "observer", "settle-drain")


def _build_app(surface: str, *, auction_enabled: bool) -> FastAPI:
    extra: dict[str, object] = {}
    if auction_enabled:
        extra["auction_database_url"] = "postgresql://unused@127.0.0.1:9/unused"
    settings = Settings(
        _env_file=None,
        environment="test",
        service_surface=surface,
        auction_enabled=auction_enabled,
        **extra,
    )
    return create_app(settings, configure_store_arg=False, init_observability=False)


def _is_pool_path(path: str) -> bool:
    return (
        path == "/console/pool"
        or path.startswith("/console/pool/")
        or path == "/provider/{provider}/pool"
        or path == "/provider/{provider}/pool.csv"
        or path == "/provider/{provider}/offers"
        or path.startswith("/provider/{provider}/offers/")
    )


@pytest.mark.parametrize("surface", CONSOLE_SURFACES)
def test_pool_routes_match_exact_inventory_when_enabled_and_absent_when_disabled(
    surface: str,
) -> None:
    app_off = _build_app(surface, auction_enabled=False)
    app_on = _build_app(surface, auction_enabled=True)

    methods_off = route_methods(app_off)
    methods_on = route_methods(app_on)

    # With the switch off, none of the Pool routes exist.
    assert methods_off.isdisjoint(EXPECTED_POOL_ROUTE_METHODS)
    assert not any(_is_pool_path(path) for path in route_paths(app_off))

    # With the switch on, the Pool paths and methods are exactly the written-out list,
    # and the switch adds no undocumented routes.
    pool_methods_on = {
        (path, method) for path, method in methods_on if _is_pool_path(path)
    }
    assert pool_methods_on == EXPECTED_POOL_ROUTE_METHODS
    assert methods_on - methods_off == EXPECTED_POOL_ROUTE_METHODS

    # Every Pool route handler is a plain synchronous function, never a coroutine function.
    inspected = 0
    for path, route in effective_routes(app_on):
        if _is_pool_path(path):
            inspected += 1
            endpoint = getattr(route, "endpoint", None)
            assert endpoint is not None, f"{path} missing endpoint"
            assert inspect.isfunction(endpoint), f"{path} endpoint is not a plain function"
            assert not inspect.iscoroutinefunction(endpoint), (
                f"{path} handler {endpoint.__qualname__} must be plain def, not async def"
            )
    assert inspected == len(EXPECTED_POOL_ROUTE_METHODS)


@pytest.mark.parametrize("surface", NON_CONSOLE_SURFACES)
def test_non_console_surfaces_mount_no_pool_routes_even_when_enabled(surface: str) -> None:
    app = _build_app(surface, auction_enabled=True)
    assert route_methods(app).isdisjoint(EXPECTED_POOL_ROUTE_METHODS)
    assert route_paths(app).isdisjoint(EXPECTED_POOL_PATHS)
    assert not any(_is_pool_path(path) for path in route_paths(app))


def test_pool_paths_route_to_same_backend_as_console_and_provider() -> None:
    emitted = _emitted_map()
    console_surface = URL_MAP.route_surface("/console")
    provider_surface = URL_MAP.route_surface("/provider")
    assert console_surface == provider_surface == "control"

    console_backend = _emitted_backend(emitted, "/console")
    provider_backend = _emitted_backend(emitted, "/provider")
    assert console_backend == provider_backend

    for path in sorted(EXPECTED_POOL_PATHS):
        concrete = _concrete(path)
        assert URL_MAP.route_surface(concrete) == console_surface, path
        assert _emitted_backend(emitted, concrete) == console_backend, path
