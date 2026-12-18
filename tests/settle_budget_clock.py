"""Shared deterministic handoff budget clock for settle-handler tests and standalone corpus replay.

The settle handler's handoff budget (0.5 s async, 2 s sync) is spent only by
time a test injects, never by runner scheduling load or profiling overhead.
Real elapsed time (`time.perf_counter`) and dynamic `time.time` patches stay
untouched.
"""

from __future__ import annotations

import importlib
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

_BUDGET_MODULES_CORE = (
    "services.async_settle_handler",
    "storage_gcp_async_settle",
    "storage_gcp_io",
)
_BUDGET_MODULES_WITH_ROUTES = (
    "services.async_settle_handler",
    "routes.settlements",
    "storage_gcp_async_settle",
    "storage_gcp_io",
)


class HandoffBudgetClock:
    """Fixed monotonic instant unless a test patches `time.monotonic` after installation."""

    now = 0.0

    def __init__(self) -> None:
        self._real_monotonic = time.monotonic

    def monotonic(self) -> Any:
        current = time.monotonic
        return self.now if current is self._real_monotonic else current()

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def pin_settle_handler_budgets(monkeypatch: Any, package: str = "trusted_router") -> None:
    """Pin handler, route, and outbox handoff budgets and lift the route loop deadline."""
    import anyio

    modules = tuple(
        importlib.import_module(f"{package}.{name}") for name in _BUDGET_MODULES_WITH_ROUTES
    )
    async_settle_handler, settlements, storage_gcp_async_settle, storage_gcp_io = modules
    clock = HandoffBudgetClock()
    for module in (async_settle_handler, settlements, storage_gcp_async_settle, storage_gcp_io):
        monkeypatch.setattr(module, "time", clock)

    class _NoLoopDeadline:
        def fail_after(self, delay: Any, shield: bool = False) -> Any:
            return anyio.fail_after(None, shield)

        def __getattr__(self, name: str) -> Any:
            return getattr(anyio, name)

    monkeypatch.setattr(settlements, "anyio", _NoLoopDeadline())


@contextmanager
def pinned_settle_handler_budgets(
    *,
    package: str = "trusted_router",
    include_routes: bool = False,
) -> Iterator[None]:
    """Context manager pinning settle handoff budgets without requiring pytest."""
    names = _BUDGET_MODULES_WITH_ROUTES if include_routes else _BUDGET_MODULES_CORE
    modules: tuple[Any, ...] = tuple(importlib.import_module(f"{package}.{name}") for name in names)
    clock = HandoffBudgetClock()
    previous: list[tuple[Any, Any]] = []
    for module in modules:
        orig = module.time
        if orig is time:
            previous.append((module, orig))
            module.time = clock
    try:
        yield
    finally:
        for module, orig in reversed(previous):
            module.time = orig
