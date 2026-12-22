"""Unit tests for the opt-in internal signed batch FastAPI route binder."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.routing import APIRoute
from starlette.routing import Mount, Router
from starlette.types import Message, Receive, Scope, Send

from trusted_router.services import batch_mount
from trusted_router.services.batch_classification import Query
from trusted_router.services.batch_controller import ClassificationController
from trusted_router.services.batch_mount import (
    BatchBindings,
    mount_batch_routes,
    validate_batch_startup,
)
from trusted_router.services.batch_prepare import PrepareQuery
from trusted_router.services.batch_transport import (
    CLASSIFICATION_PATH,
    CLASSIFICATION_PROOF_HEADER,
    DISPATCH_PATH,
    DISPATCH_PROOF_HEADER,
)

SYNTHETIC_SERVICE = "synthetic-service-credential-01"
SYNTHETIC_BOOT_HEADER = "kid=synthetic-boot-kid,sig=synthetic-boot-sig"
SYNTHETIC_BODY = b'{"v":1}'


class _SurfaceStr(str):
    pass


class _ServiceStr(str):
    pass


class _RouterSub(APIRouter):
    pass


class _ControllerSub(ClassificationController):
    pass


class _BindingsSub(BatchBindings):
    pass


@dataclass(frozen=True, slots=True)
class _AsgiResponse:
    status_code: int
    headers: dict[str, list[str]]
    body: bytes
    reads: int


def _base_headers(
    body_len: int = len(SYNTHETIC_BODY),
    *,
    token: bytes = SYNTHETIC_SERVICE.encode("ascii"),
    boot: bytes = SYNTHETIC_BOOT_HEADER.encode("ascii"),
    content_type: bytes = b"application/json",
    content_length: bytes | None = None,
) -> list[tuple[bytes, bytes]]:
    length_bytes = str(body_len).encode("ascii") if content_length is None else content_length
    return [
        (b"x-trustedrouter-internal-token", token),
        (b"x-tr-boot-auth", boot),
        (b"content-type", content_type),
        (b"content-length", length_bytes),
    ]


def _make_delegate(
    called: list[str],
    label: str,
    *,
    reply: bytes = b'{"ok":true}',
    proof: str = "synthetic.proof.value",
) -> Callable[..., tuple[bytes, str]]:
    def _exchange(
        *,
        authenticate_service: Callable[[], bool],
        method: str,
        path: str,
        body: bytes,
        boot_headers: tuple[str, ...],
    ) -> tuple[bytes, str]:
        _ = (authenticate_service, method, path, body, boot_headers)
        called.append(label)
        return reply, proof

    return _exchange


def _make_bindings(
    called: list[str] | None = None,
    *,
    expected_service: str = SYNTHETIC_SERVICE,
) -> BatchBindings:
    sink: list[str] = [] if called is None else called
    controller = ClassificationController(
        identity=_make_delegate(sink, "identity"),
        admission=_make_delegate(sink, "admission"),
    )
    dispatch = _make_delegate(sink, "dispatch")
    return BatchBindings(
        expected_service=expected_service,
        classify=controller,
        dispatch=dispatch,
    )


async def _noop_asgi_app(scope: Scope, receive: Receive, send: Send) -> None:
    _ = (scope, receive, send)


def _call_app(
    app: FastAPI,
    *,
    path: str,
    method: str = "POST",
    raw_path: bytes | None = None,
    include_raw_path: bool = True,
    root_path: str = "",
    query_string: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
    body: bytes = SYNTHETIC_BODY,
    events: list[dict[str, Any]] | None = None,
) -> _AsgiResponse:
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "root_path": root_path,
        "query_string": query_string,
        "headers": _base_headers(len(body)) if headers is None else headers,
    }
    if include_raw_path:
        scope["raw_path"] = path.encode("ascii") if raw_path is None else raw_path

    queue = (
        [{"type": "http.request", "body": body, "more_body": False}]
        if events is None
        else list(events)
    )
    reads = 0
    status_code = 0
    raw_headers: list[tuple[bytes, bytes]] = []
    chunks = bytearray()

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        if not queue:
            return {"type": "http.disconnect"}
        return queue.pop(0)

    async def send(message: Message) -> None:
        nonlocal status_code, raw_headers
        msg_type = message["type"]
        if msg_type == "http.response.start":
            status_code = int(message["status"])
            raw_headers = list(message.get("headers", []))
        elif msg_type == "http.response.body":
            chunks.extend(message.get("body", b""))

    async def _run() -> None:
        await app(scope, receive, send)

    asyncio.run(_run())

    parsed_headers: dict[str, list[str]] = {}
    for name, value in raw_headers:
        key = name.decode("latin-1").lower()
        parsed_headers.setdefault(key, []).append(value.decode("latin-1"))

    return _AsgiResponse(
        status_code=status_code,
        headers=parsed_headers,
        body=bytes(chunks),
        reads=reads,
    )


def _assert_refused(response: _AsgiResponse) -> None:
    assert response.status_code == 403
    assert response.body == b""
    assert response.headers.get("cache-control") == ["no-store"]
    assert CLASSIFICATION_PROOF_HEADER.lower() not in response.headers
    assert DISPATCH_PROOF_HEADER.lower() not in response.headers
    assert "content-type" not in response.headers


def _dynamic_parent_path(path: str) -> str:
    head, _ = path.rsplit("/", 1)
    return f"{head}/{{item}}"


def _dynamic_second_only_path(path: str) -> str:
    parts = [part for part in path.split("/") if part]
    return "/" + "/".join(["{segment}", *parts[1:]])


@pytest.mark.parametrize(
    ("surface", "prefix"),
    [
        ("internal", ""),
        ("combined", ""),
        ("control", ""),
        ("observer", ""),
        ("public", ""),
        ("", ""),
        ("control", "/control"),
    ],
)
def test_absent_bindings_adds_zero_routes(surface: str, prefix: str) -> None:
    router = APIRouter(prefix=prefix)

    @router.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    before = list(router.routes)
    mount_batch_routes(router, surface=surface, bindings=None)
    assert router.routes == before


@pytest.mark.parametrize(
    "surface",
    [
        "combined",
        "settle-drain",
        "actions",
        "control",
        "observer",
        "public",
        "",
        "INTERNAL",
        " internal",
        "internal ",
        _SurfaceStr("internal"),
        None,
        123,
        b"internal",
    ],
)
def test_wrong_surface_refused_without_adding_routes(surface: Any) -> None:
    router = APIRouter()
    bindings = _make_bindings()

    with pytest.raises(ValueError) as exc_info:
        mount_batch_routes(router, surface=surface, bindings=bindings)

    with pytest.raises(ValueError, match="invalid batch surface"):
        validate_batch_startup(surface=surface, service=SYNTHETIC_SERVICE, bindings=bindings)

    assert router.routes == []
    assert SYNTHETIC_SERVICE not in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_service",
    [
        "",
        "   ",
        "service with space",
        "service\nline",
        "service-\u00e9",
        b"synthetic-service",
        _ServiceStr(SYNTHETIC_SERVICE),
        None,
        42,
    ],
)
def test_bindings_constructor_rejects_invalid_service(bad_service: Any) -> None:
    controller = ClassificationController(
        identity=_make_delegate([], "identity"),
        admission=_make_delegate([], "admission"),
    )
    dispatch = _make_delegate([], "dispatch")

    with pytest.raises(ValueError) as exc_info:
        BatchBindings(
            expected_service=bad_service,
            classify=controller,
            dispatch=dispatch,
        )

    assert SYNTHETIC_SERVICE not in str(exc_info.value)


def test_bindings_constructor_rejects_invalid_controller_and_dispatch() -> None:
    identity = _make_delegate([], "identity")
    admission = _make_delegate([], "admission")
    controller = ClassificationController(identity=identity, admission=admission)
    sub_controller = _ControllerSub(identity=identity, admission=admission)
    dispatch = _make_delegate([], "dispatch")

    bad_classify_cases: list[Any] = [None, identity, sub_controller, "not-a-controller"]
    for bad_classify in bad_classify_cases:
        with pytest.raises(ValueError):
            BatchBindings(
                expected_service=SYNTHETIC_SERVICE,
                classify=bad_classify,
                dispatch=dispatch,
            )

    mutated_same = ClassificationController(identity=identity, admission=admission)
    object.__setattr__(mutated_same, "admission", identity)
    with pytest.raises(ValueError):
        BatchBindings(
            expected_service=SYNTHETIC_SERVICE,
            classify=mutated_same,
            dispatch=dispatch,
        )

    mutated_noncallable = ClassificationController(identity=identity, admission=admission)
    object.__setattr__(mutated_noncallable, "identity", None)
    with pytest.raises(ValueError):
        BatchBindings(
            expected_service=SYNTHETIC_SERVICE,
            classify=mutated_noncallable,
            dispatch=dispatch,
        )

    bad_dispatch_cases: list[Any] = [None, "not-callable", 99, controller, identity, admission]
    for bad_dispatch in bad_dispatch_cases:
        with pytest.raises(ValueError):
            BatchBindings(
                expected_service=SYNTHETIC_SERVICE,
                classify=controller,
                dispatch=bad_dispatch,
            )

    with pytest.raises(ValueError):
        _BindingsSub(
            expected_service=SYNTHETIC_SERVICE,
            classify=controller,
            dispatch=dispatch,
        )


def test_bindings_no_repr_and_immutable() -> None:
    bindings = _make_bindings()
    assert SYNTHETIC_SERVICE not in repr(bindings)
    assert SYNTHETIC_SERVICE not in str(bindings)

    with pytest.raises(AttributeError):
        bindings.__setattr__("expected_service", "mutated-service")


def test_registration_revalidates_bindings_and_router() -> None:
    bindings = _make_bindings()

    invalid_prefix = APIRouter()
    invalid_prefix.prefix = "/"
    bad_routers: list[Any] = [
        None,
        object(),
        FastAPI(),
        Router(),
        _RouterSub(),
        APIRouter(prefix="/internal"),
        invalid_prefix,
        APIRouter(dependencies=[Depends(_dummy_endpoint)]),
    ]
    for bad_router in bad_routers:
        with pytest.raises(ValueError):
            mount_batch_routes(bad_router, surface="internal", bindings=bindings)

    bad_binding_values: list[Any] = [
        SimpleNamespace(
            expected_service=SYNTHETIC_SERVICE,
            classify=bindings.classify,
            dispatch=bindings.dispatch,
        ),
        {"expected_service": SYNTHETIC_SERVICE},
        object(),
    ]
    for bad_binding in bad_binding_values:
        router = APIRouter()
        with pytest.raises(ValueError):
            mount_batch_routes(router, surface="internal", bindings=bad_binding)
        assert router.routes == []

    uninitialized = object.__new__(BatchBindings)
    router = APIRouter()
    with pytest.raises(ValueError):
        mount_batch_routes(router, surface="internal", bindings=uninitialized)
    assert router.routes == []

    mutated_service = _make_bindings()
    object.__setattr__(mutated_service, "expected_service", "invalid service")
    router = APIRouter()
    with pytest.raises(ValueError):
        mount_batch_routes(router, surface="internal", bindings=mutated_service)
    assert router.routes == []

    mutated_controller = _make_bindings()
    object.__setattr__(
        mutated_controller.classify,
        "admission",
        mutated_controller.classify.identity,
    )
    router = APIRouter()
    with pytest.raises(ValueError):
        mount_batch_routes(router, surface="internal", bindings=mutated_controller)
    assert router.routes == []

    mutated_dispatch = _make_bindings()
    object.__setattr__(mutated_dispatch, "dispatch", mutated_dispatch.classify.identity)
    router = APIRouter()
    with pytest.raises(ValueError):
        mount_batch_routes(router, surface="internal", bindings=mutated_dispatch)
    assert router.routes == []

    sub_bindings = object.__new__(_BindingsSub)
    object.__setattr__(sub_bindings, "expected_service", SYNTHETIC_SERVICE)
    object.__setattr__(sub_bindings, "classify", bindings.classify)
    object.__setattr__(sub_bindings, "dispatch", bindings.dispatch)
    router = APIRouter()
    with pytest.raises(ValueError):
        mount_batch_routes(router, surface="internal", bindings=sub_bindings)
    assert router.routes == []


def test_duplicate_mount_refused_without_partial_addition() -> None:
    router = APIRouter()
    bindings = _make_bindings()

    mount_batch_routes(router, surface="internal", bindings=bindings)
    mounted = list(router.routes)
    assert len(mounted) == 2

    with pytest.raises(ValueError):
        mount_batch_routes(router, surface="internal", bindings=_make_bindings())

    assert router.routes == mounted


async def _dummy_endpoint() -> dict[str, bool]:
    return {"ok": True}


async def _dummy_item_endpoint(item: str) -> dict[str, str]:
    return {"item": item}


async def _dummy_segment_endpoint(segment: str) -> dict[str, str]:
    return {"segment": segment}


async def _dummy_rest_endpoint(rest: str) -> dict[str, str]:
    return {"rest": rest}


@pytest.mark.parametrize(
    ("kind", "path", "methods"),
    [
        ("route", CLASSIFICATION_PATH, ["POST"]),
        ("route", CLASSIFICATION_PATH, ["GET"]),
        ("route", DISPATCH_PATH, ["POST"]),
        ("route", DISPATCH_PATH, ["GET"]),
        ("route", DISPATCH_PATH, ["DELETE"]),
        ("dynamic_item", _dynamic_parent_path(CLASSIFICATION_PATH), ["GET"]),
        ("dynamic_segment", _dynamic_second_only_path(DISPATCH_PATH), ["GET"]),
        ("dynamic_rest", "/{rest:path}", ["GET"]),
        ("mount", "/", []),
        ("mount", CLASSIFICATION_PATH.rsplit("/", 1)[0], []),
        ("mount", DISPATCH_PATH, []),
    ],
)
def test_collisions_refused_without_partial_addition(
    kind: str,
    path: str,
    methods: list[str],
) -> None:
    router = APIRouter()
    if kind == "route":
        router.add_api_route(path, _dummy_endpoint, methods=methods)
    elif kind == "dynamic_item":
        router.add_api_route(path, _dummy_item_endpoint, methods=methods)
    elif kind == "dynamic_segment":
        router.add_api_route(path, _dummy_segment_endpoint, methods=methods)
    elif kind == "dynamic_rest":
        router.add_api_route(path, _dummy_rest_endpoint, methods=methods)
    else:
        router.routes.append(Mount(path, app=_noop_asgi_app))

    before = list(router.routes)

    with pytest.raises(ValueError):
        mount_batch_routes(router, surface="internal", bindings=_make_bindings())

    assert router.routes == before


def test_no_openapi_no_get_and_existing_route_preserved() -> None:
    called: list[str] = []
    router = APIRouter()

    @router.get("/internal/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    mount_batch_routes(router, surface="internal", bindings=_make_bindings(called))

    mounted = [
        route
        for route in router.routes
        if isinstance(route, APIRoute) and route.path in {CLASSIFICATION_PATH, DISPATCH_PATH}
    ]
    assert len(mounted) == 2
    for route in mounted:
        assert route.methods == {"POST"}
        assert route.include_in_schema is False
        assert route.dependant.path_params == []
        assert route.dependant.query_params == []
        assert route.dependant.header_params == []
        assert route.dependant.cookie_params == []
        assert route.dependant.body_params == []

    app = FastAPI()
    app.include_router(router)

    schema_paths = app.openapi()["paths"]
    assert "/internal/health" in schema_paths
    assert CLASSIFICATION_PATH not in schema_paths
    assert DISPATCH_PATH not in schema_paths

    health_resp = _call_app(app, path="/internal/health", method="GET", headers=[])
    assert health_resp.status_code == 200

    for target_path in (CLASSIFICATION_PATH, DISPATCH_PATH):
        for method in ("GET", "HEAD", "PUT"):
            resp = _call_app(app, path=target_path, method=method, headers=[])
            assert resp.status_code == 405

    assert called == []


def test_dispatch_exact_forwarding_and_worker_offload() -> None:
    caller_thread = threading.get_ident()
    observed: dict[str, Any] = {}
    unused: list[str] = []
    reply_bytes = b'{"dispatched":true,"v":1}'
    proof = "dispatch.header.proof"

    def dispatch(
        *,
        authenticate_service: Callable[[], bool],
        method: str,
        path: str,
        body: bytes,
        boot_headers: tuple[str, ...],
    ) -> tuple[bytes, str]:
        observed["thread"] = threading.get_ident()
        observed["auth"] = authenticate_service()
        observed["method"] = method
        observed["path"] = path
        observed["body"] = body
        observed["boot_headers"] = boot_headers
        return reply_bytes, proof

    bindings = BatchBindings(
        expected_service=SYNTHETIC_SERVICE,
        classify=ClassificationController(
            identity=_make_delegate(unused, "identity"),
            admission=_make_delegate(unused, "admission"),
        ),
        dispatch=dispatch,
    )
    router = APIRouter()
    mount_batch_routes(router, surface="internal", bindings=bindings)
    app = FastAPI()
    app.include_router(router)

    response = _call_app(app, path=DISPATCH_PATH)

    assert response.status_code == 200
    assert response.body == reply_bytes
    assert response.headers["content-type"] == ["application/json"]
    assert response.headers["cache-control"] == ["no-store"]
    assert response.headers[DISPATCH_PROOF_HEADER.lower()] == [proof]
    assert CLASSIFICATION_PROOF_HEADER.lower() not in response.headers
    assert unused == []
    assert observed == {
        "thread": observed["thread"],
        "auth": True,
        "method": "POST",
        "path": DISPATCH_PATH,
        "body": SYNTHETIC_BODY,
        "boot_headers": (SYNTHETIC_BOOT_HEADER,),
    }
    assert observed["thread"] != caller_thread


def test_classification_route_observed_via_real_transport_and_fixture_delegate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller_thread = threading.get_ident()
    observed: dict[str, Any] = {}
    unused: list[str] = []
    reply_bytes = b'{"classification":"ordinary","v":1}'
    proof = "classify.header.proof"

    def identity(
        *,
        authenticate_service: Callable[[], bool],
        method: str,
        path: str,
        body: bytes,
        boot_headers: tuple[str, ...],
    ) -> tuple[bytes, str]:
        observed["thread"] = threading.get_ident()
        observed["auth"] = authenticate_service()
        observed["method"] = method
        observed["path"] = path
        observed["body"] = body
        observed["boot_headers"] = boot_headers
        return reply_bytes, proof

    def _select_identity(controller: ClassificationController, body: bytes) -> Any:
        _ = body
        return controller.identity

    monkeypatch.setattr(ClassificationController, "_select_delegate", _select_identity)

    bindings = BatchBindings(
        expected_service=SYNTHETIC_SERVICE,
        classify=ClassificationController(
            identity=identity,
            admission=_make_delegate(unused, "admission"),
        ),
        dispatch=_make_delegate(unused, "dispatch"),
    )
    router = APIRouter()
    mount_batch_routes(router, surface="internal", bindings=bindings)
    app = FastAPI()
    app.include_router(router)

    response = _call_app(app, path=CLASSIFICATION_PATH)

    assert response.status_code == 200
    assert response.body == reply_bytes
    assert response.headers["content-type"] == ["application/json"]
    assert response.headers["cache-control"] == ["no-store"]
    assert response.headers[CLASSIFICATION_PROOF_HEADER.lower()] == [proof]
    assert DISPATCH_PROOF_HEADER.lower() not in response.headers
    assert unused == []
    assert observed == {
        "thread": observed["thread"],
        "auth": True,
        "method": "POST",
        "path": CLASSIFICATION_PATH,
        "body": SYNTHETIC_BODY,
        "boot_headers": (SYNTHETIC_BOOT_HEADER,),
    }
    assert observed["thread"] != caller_thread


def test_both_routes_invoke_transport_once_without_prereading_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bindings = _make_bindings()
    calls: list[tuple[str, str, bool, bool]] = []

    async def spy_exchange(
        request: Request,
        *,
        expected_service: str,
        classify: Any,
        dispatch: Any,
    ) -> Response:
        assert isinstance(request, Request)
        calls.append(
            (
                request.scope["path"],
                expected_service,
                classify is bindings.classify,
                dispatch is bindings.dispatch,
            )
        )
        return Response(content=b"{}", status_code=200, media_type="application/json")

    monkeypatch.setattr(batch_mount, "batch_exchange", spy_exchange)

    router = APIRouter()
    mount_batch_routes(router, surface="internal", bindings=bindings)
    app = FastAPI()
    app.include_router(router)

    for target_path in (CLASSIFICATION_PATH, DISPATCH_PATH):
        resp = _call_app(app, path=target_path)
        assert resp.status_code == 200
        assert resp.reads == 0

    assert calls == [
        (CLASSIFICATION_PATH, SYNTHETIC_SERVICE, True, True),
        (DISPATCH_PATH, SYNTHETIC_SERVICE, True, True),
    ]


@pytest.mark.parametrize("target_path", [CLASSIFICATION_PATH, DISPATCH_PATH])
@pytest.mark.parametrize(
    "overrides",
    [
        {"headers": _base_headers(token=b"wrong-service-credential")},
        {"headers": [h for h in _base_headers() if h[0] != b"x-trustedrouter-internal-token"]},
        {"headers": [h for h in _base_headers() if h[0] != b"x-tr-boot-auth"]},
        {"headers": _base_headers() + [(b"Authorization", b"Bearer synthetic")]},
        {"headers": _base_headers(content_type=b"text/plain")},
        {"query_string": b"extra=1"},
        {"include_raw_path": False},
        {"raw_path": b"/internal/gateway/mismatched"},
    ],
)
def test_invalid_service_and_malformed_request_fail_closed_before_reading(
    target_path: str,
    overrides: dict[str, Any],
) -> None:
    called: list[str] = []
    router = APIRouter()
    mount_batch_routes(router, surface="internal", bindings=_make_bindings(called))
    app = FastAPI()
    app.include_router(router)

    response = _call_app(app, path=target_path, **overrides)

    _assert_refused(response)
    assert response.reads == 0
    assert called == []


def test_unpatched_classification_controller_fails_closed_on_malformed_body() -> None:
    called: list[str] = []
    router = APIRouter()
    mount_batch_routes(router, surface="internal", bindings=_make_bindings(called))
    app = FastAPI()
    app.include_router(router)

    response = _call_app(app, path=CLASSIFICATION_PATH, body=b"not-valid-classification")

    _assert_refused(response)
    assert response.reads == 1
    assert called == []



def test_nested_conflict_refused_before_registration() -> None:
    app = FastAPI()
    nested = APIRouter()
    nested.add_api_route(_dynamic_second_only_path(DISPATCH_PATH), _dummy_segment_endpoint)
    app.include_router(nested)
    before = list(app.router.routes)
    with pytest.raises(ValueError, match="batch route collision"):
        mount_batch_routes(app.router, surface="internal", bindings=_make_bindings())
    assert app.router.routes == before


def test_only_canonical_routes_reach_the_classifier() -> None:
    app = FastAPI()
    shared = APIRouter()
    shared.add_api_route("/health", _dummy_endpoint)
    app.include_router(shared)
    app.include_router(shared, prefix="/v1")
    called: list[str] = []
    mount_batch_routes(app.router, surface="internal", bindings=_make_bindings(called))

    for path in (CLASSIFICATION_PATH, DISPATCH_PATH):
        response = _call_app(app, path="/v1" + path)
        assert response.status_code == 404 and response.reads == 0
    assert called == []

    create = Query(
        api_key_lookup_hash="a" * 64,
        boot_id="b" * 32,
        expires_at=1_700_000_030,
        nonce="c" * 32,
        operation="create",
        v=1,
    )
    prepare = PrepareQuery(
        api_key_lookup_hash=create.api_key_lookup_hash,
        batch_id="batch_" + "d" * 32,
        boot_id=create.boot_id,
        expires_at=create.expires_at,
        nonce=create.nonce,
        operation="prepare",
        record_digest="e" * 64,
        run_generation=1,
        sequence=1,
        v=1,
    )
    for query in (create, prepare):
        response = _call_app(app, path=CLASSIFICATION_PATH, body=query.encode())
        assert response.status_code == 200 and response.reads == 1
        assert response.headers[CLASSIFICATION_PROOF_HEADER.lower()] == ["synthetic.proof.value"]
    assert called == ["identity", "admission"]


def test_startup_requires_matching_internal_service() -> None:
    bindings = _make_bindings()
    validate_batch_startup(surface="internal", service=SYNTHETIC_SERVICE, bindings=bindings)
    for service in (None, "", "other", _ServiceStr(SYNTHETIC_SERVICE)):
        with pytest.raises(ValueError, match="^invalid batch bindings$"):
            validate_batch_startup(surface="internal", service=service, bindings=bindings)
