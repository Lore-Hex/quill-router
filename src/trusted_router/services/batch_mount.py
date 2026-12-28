"""Opt-in internal FastAPI route binder for signed batch transport."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute, Host, Match

from trusted_router.security import constant_time_equal
from trusted_router.services.batch_controller import ClassificationController
from trusted_router.services.batch_transport import (
    CLASSIFICATION_PATH,
    DISPATCH_PATH,
    Exchange,
    _is_visible_ascii,
    batch_exchange,
)

__all__ = ["BatchBindings", "mount_batch_routes", "validate_batch_startup"]

_INTERNAL_SURFACE = "internal"
_INVALID_BINDINGS = "invalid batch bindings"
_INVALID_ROUTER = "invalid batch router"
_INVALID_SURFACE = "invalid batch surface"
_ROUTE_COLLISION = "batch route collision"


@dataclass(frozen=True, slots=True, repr=False)
class BatchBindings:
    """Immutable validated server bindings for signed internal batch routes."""

    expected_service: str
    classify: ClassificationController
    dispatch: Exchange

    def __post_init__(self) -> None:
        self._validate()

    def _validate(self) -> None:
        if type(self) is not BatchBindings:
            raise ValueError(_INVALID_BINDINGS)

        try:
            expected_service = self.expected_service
            classify = self.classify
            dispatch = self.dispatch
        except AttributeError:
            raise ValueError(_INVALID_BINDINGS) from None

        if not _is_visible_ascii(expected_service):
            raise ValueError(_INVALID_BINDINGS)

        if type(classify) is not ClassificationController:
            raise ValueError(_INVALID_BINDINGS)

        try:
            classify._check_bindings()
            identity = classify.identity
            admission = classify.admission
        except Exception:
            raise ValueError(_INVALID_BINDINGS) from None

        if identity is classify or admission is classify:
            raise ValueError(_INVALID_BINDINGS)

        if (
            not callable(dispatch)
            or dispatch is classify
            or dispatch is identity
            or dispatch is admission
        ):
            raise ValueError(_INVALID_BINDINGS)


def validate_batch_startup(
    *, surface: str, service: str | None, bindings: BatchBindings
) -> None:
    """Require the same service identity as the internal HTTP middleware."""
    if type(surface) is not str or surface != _INTERNAL_SURFACE:
        raise ValueError(_INVALID_SURFACE)
    if type(bindings) is not BatchBindings:
        raise ValueError(_INVALID_BINDINGS)
    bindings._validate()
    if type(service) is not str or not constant_time_equal(service, bindings.expected_service):
        raise ValueError(_INVALID_BINDINGS)


def _probe_scope(scope_type: str, path: str) -> dict[str, Any]:
    scope: dict[str, Any] = {
        "type": scope_type,
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [],
    }
    if scope_type == "http":
        scope["method"] = "POST"
    return scope


def _route_collides(route: BaseRoute, target_path: str) -> bool:
    if isinstance(route, Host):
        return True

    if getattr(route, "path", None) == target_path:
        return True

    # A mount can match only the slash form, including inside an included router.
    probes = (
        _probe_scope(kind, path)
        for path in (target_path, f"{target_path}/")
        for kind in ("http", "websocket")
    )
    for scope in probes:
        try:
            match, _ = route.matches(scope)
        except Exception:
            return True
        if match is not Match.NONE:
            return True

    return False


def mount_batch_routes(
    router: APIRouter,
    *,
    surface: str,
    bindings: BatchBindings | None,
) -> None:
    """Mount opt-in internal signed batch POST routes on an unprefixed APIRouter."""
    if type(router) is not APIRouter:
        raise ValueError(_INVALID_ROUTER)
    if bindings is None:
        return

    if type(surface) is not str or surface != _INTERNAL_SURFACE:
        raise ValueError(_INVALID_SURFACE)
    if type(router.prefix) is not str or router.prefix != "":
        raise ValueError(_INVALID_ROUTER)
    if type(router.routes) is not list or router.dependencies:
        raise ValueError(_INVALID_ROUTER)
    if type(bindings) is not BatchBindings:
        raise ValueError(_INVALID_BINDINGS)
    bindings._validate()

    target_paths = (CLASSIFICATION_PATH, DISPATCH_PATH)
    if (
        not _is_visible_ascii(CLASSIFICATION_PATH)
        or not _is_visible_ascii(DISPATCH_PATH)
        or not CLASSIFICATION_PATH.startswith("/")
        or not DISPATCH_PATH.startswith("/")
        or CLASSIFICATION_PATH == DISPATCH_PATH
    ):
        raise ValueError(_INVALID_BINDINGS)

    for existing in router.routes:
        if not isinstance(existing, BaseRoute):
            raise ValueError(_INVALID_ROUTER)
        for target_path in target_paths:
            if _route_collides(existing, target_path):
                raise ValueError(_ROUTE_COLLISION)

    expected_service = bindings.expected_service
    classify = bindings.classify
    dispatch = bindings.dispatch

    async def signed_exchange(request: Request) -> Response:
        return await batch_exchange(
            request,
            expected_service=expected_service,
            classify=classify,
            dispatch=dispatch,
        )

    for path, name in (
        (CLASSIFICATION_PATH, "batch_classification"),
        (DISPATCH_PATH, "batch_dispatch"),
    ):
        router.add_api_route(
            path,
            signed_exchange,
            name=name,
            methods=["POST"],
            include_in_schema=False,
            response_model=None,
            route_class_override=APIRoute,
        )
