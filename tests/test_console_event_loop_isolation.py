"""Pin the async console routes and verify blocking operations run off the event loop."""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.real_time_free import GUARD, FakeTimeLoop, record_waits, thread_family
from trusted_router import storage_auth_sessions, storage_models
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.console import credits as console_credits
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.storage_rate_limits import InMemoryRateLimits

_ROOT = Path(__file__).resolve().parents[1]
_CONSOLE_DIR = _ROOT / "src" / "trusted_router" / "routes" / "console"
_ASYNC_CONSOLE_HANDLERS = {
    "console_credit_stripe_details",
    "support_inquiry",
}


def _console_route_functions() -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for path in sorted(_CONSOLE_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for decorator in node.decorator_list:
                if not (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.args
                    and isinstance(decorator.args[0], ast.Constant)
                    and isinstance(decorator.args[0].value, str)
                    and decorator.args[0].value.startswith("/console")
                ):
                    continue
                functions.append(node)
                break
    return functions


def _walk_without_nested_functions(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[ast.AST]:
    nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(function.body)
    while stack:
        node = stack.pop()
        nodes.append(node)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        stack.extend(ast.iter_child_nodes(node))
    return nodes


def _offload_targets(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    targets: list[str] = []
    for node in _walk_without_nested_functions(function):
        if not (
            isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "run_in_threadpool"
            and node.value.args
        ):
            continue
        targets.append(ast.unparse(node.value.args[0]))
    return targets


def _threadpool_targets(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """Include workers passed to an awaited ``asyncio.gather`` call."""
    return [
        ast.unparse(node.args[0])
        for node in _walk_without_nested_functions(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run_in_threadpool"
        and node.args
    ]


def _nested_function(
    function: ast.FunctionDef | ast.AsyncFunctionDef, name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    match = next(
        (
            node
            for node in ast.walk(function)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node is not function
            and node.name == name
        ),
        None,
    )
    assert match is not None, f"{function.name} lost its {name} worker callback"
    return match


def test_console_route_async_split_and_worker_boundaries_are_total() -> None:
    routes = _console_route_functions()
    # The guard must inspect every console route the app serves. Compare with
    # the app's own routes rather than a pinned count, which every new console
    # page had to bump.
    app = create_app(
        Settings(
            environment="test",
            auction_enabled=True,
            auction_database_url="postgresql://unused@127.0.0.1:9/unused",
        ),
        init_observability=False,
    )
    served = {
        route.endpoint.__name__
        for route in app.routes
        if getattr(route, "path", "").startswith("/console") and hasattr(route, "endpoint")
    }
    assert served and {node.name for node in routes} == served, (
        "guard must inspect every decorated console route"
    )
    async_routes = {node.name for node in routes if isinstance(node, ast.AsyncFunctionDef)}
    assert async_routes == _ASYNC_CONSOLE_HANDLERS

    by_name = {node.name: node for node in routes}
    for name in (
        "confirm_account_deletion", "review_account_deletion", "delete_account",
        "console_create_management_key",
    ):
        assert isinstance(by_name[name], ast.FunctionDef)
    assert "STORE.close_user_account" in ast.unparse(by_name["delete_account"])
    assert set(_threadpool_targets(by_name["console_credit_stripe_details"])) == {
        "STORE.get_credit_account",
        "_load_saved_payment_method",
        "_load_workspace_payments",
        "render_stripe_details",
    }
    assert not any("user_model" in name or "custom_model" in name for name in by_name)

    stripe_render_callback = ast.unparse(
        _nested_function(by_name["console_credit_stripe_details"], "render_stripe_details")
    )
    assert "render_template" in stripe_render_callback
    assert "is_wallet_only_user" in stripe_render_callback


def test_limiter_stays_storage_free() -> None:
    path = _ROOT / "src" / "trusted_router" / "middleware.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    limiter = next(node for node in ast.walk(tree)
                   if isinstance(node, ast.AsyncFunctionDef) and node.name == "_rate_limit_request")
    assert _offload_targets(limiter) == []
    source = ast.unparse(limiter)
    assert "ingress_rate_limits.hit" in source
    assert "STORE.hit_rate_limit" not in source
    assert "run_in_threadpool" not in source


def test_authenticated_support_mail_is_sent_off_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes import public as public_routes

    with public_routes._INQUIRY_RATE_LOCK:
        public_routes._INQUIRY_HITS.clear()
        public_routes._INQUIRY_GLOBAL_HITS.clear()
    app = create_app(Settings(environment="test"), init_observability=False)
    token = _active_console_session(app, "support-loop@example.com", monkeypatch)
    send_threads: list[int] = []

    class Mail:
        def send(self, _message: Any) -> bool:
            if threading.current_thread() in family:
                send_threads.append(threading.get_ident())
            return True

    monkeypatch.setattr("trusted_router.routes.public.get_email_service", lambda settings: Mail())

    async def scenario() -> None:
        # The loop's clock moves only on its own timers, so no request
        # deadline (the body read's) can run out on a slow machine; none ran.
        began = asyncio.get_running_loop().time()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            cookies={"tr_session": token},
        ) as client:
            response = await client.post(
                "/console/support/inquiry", headers={"Origin": "http://testserver"},
                json={"name": "Test", "email": "reply@example.com", "subject": "Help", "message": "Test"},
            )
        assert response.status_code == 200
        assert len(send_threads) == 1 and send_threads[0] != threading.get_ident()
        assert asyncio.get_running_loop().time() == began

    with thread_family() as family:
        asyncio.run(scenario(), loop_factory=FakeTimeLoop)


def test_anonymous_partner_inquiry_mail_is_sent_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled SES connect held the loop for 30 s on 2026-12-07 and ended the instance."""
    from trusted_router.routes import public as public_routes

    with public_routes._INQUIRY_RATE_LOCK:
        public_routes._INQUIRY_HITS.clear()
        public_routes._INQUIRY_GLOBAL_HITS.clear()
    app = create_app(Settings(environment="test"), init_observability=False)
    threads: list[int] = []

    class Mail:
        def send(self, _message: Any) -> bool:
            if threading.current_thread() in family:
                threads.append(threading.get_ident())
            return True

    def mail(_settings: Any) -> Mail:
        # Building the SES client blocks too: boto3 loads its service models.
        if threading.current_thread() in family:
            threads.append(threading.get_ident())
        return Mail()

    monkeypatch.setattr("trusted_router.routes.public.get_email_service", mail)

    async def scenario() -> None:
        # The loop's clock moves only on its own timers, so no request
        # deadline (the body read's) can run out on a slow machine; none ran.
        began = asyncio.get_running_loop().time()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            response = await client.post(
                "/trustedos/inquiry",
                json={"name": "Test", "email": "reply@example.com", "message": "Test"},
            )
        assert response.status_code == 200
        assert len(threads) == 2 and threading.get_ident() not in threads
        assert asyncio.get_running_loop().time() == began

    with thread_family() as family:
        asyncio.run(scenario(), loop_factory=FakeTimeLoop)


def test_no_async_function_builds_the_mail_service_on_the_event_loop() -> None:
    callers: set[str] = set()
    on_loop: list[str] = []
    for path in sorted((_ROOT / "src" / "trusted_router").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in _walk_without_nested_functions(function):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name | ast.Attribute)
                    and ast.unparse(node.func).rpartition(".")[2] in {"get_email_service", "EmailService"}
                ):
                    callers.add(function.name)
                    if isinstance(function, ast.AsyncFunctionDef):
                        on_loop.append(f"{path.name}:{node.lineno} {function.name}")
    assert "_send_email" in callers, "guard must see the public forms' sender"
    assert on_loop == []


async def _five_heartbeats() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _freeze_session_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(storage_models, "utcnow", lambda: fixed)
    monkeypatch.setattr(storage_auth_sessions, "utcnow", lambda: fixed)


def _active_console_session(app: Any, email: str, monkeypatch: pytest.MonkeyPatch) -> str:
    del app
    _freeze_session_clock(monkeypatch)
    user = STORE.ensure_user(email)
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="test",
        label=email,
        ttl_seconds=3600,
        state="active",
        workspace_id=workspace.id,
    )
    return raw_session


def test_sync_console_handler_runs_storage_off_loop_and_keeps_heartbeat_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(Settings(environment="test"), init_observability=False)
    raw_session = _active_console_session(app, "console-loop@example.com", monkeypatch)
    target_store = STORE.target
    release = threading.Event()
    storage_thread: dict[str, int] = {}
    worker_errors: list[str] = []
    original = InMemoryStore.list_api_keys_with_usage

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        assert isinstance(loop, FakeTimeLoop)
        loop_obj = threading.current_thread()
        loop_thread = threading.get_ident()
        started = asyncio.Event()

        with record_waits() as waits:
            with loop.watch_workers(waits), pytest.MonkeyPatch.context() as mp:
                def blocking_list_api_keys_with_usage(self: InMemoryStore, workspace_id: str) -> Any:
                    current = threading.current_thread()
                    if self is not target_store or (
                        current is not loop_obj and not loop.owns_worker(current)
                    ):
                        return original(self, workspace_id)
                    tid = threading.get_ident()
                    storage_thread["id"] = tid
                    loop.call_soon_threadsafe(started.set)
                    if tid == loop_thread:
                        worker_errors.append("console storage ran on the event loop")
                        return original(self, workspace_id)
                    with waits.unwatched():
                        if not release.wait(timeout=GUARD):
                            worker_errors.append("console storage ran on the blocked event loop")
                    return original(self, workspace_id)

                mp.setattr(
                    InMemoryStore,
                    "list_api_keys_with_usage",
                    blocking_list_api_keys_with_usage,
                )
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    cookies={"tr_session": raw_session},
                ) as client:
                    began = loop.time()
                    request = asyncio.create_task(client.get("/console/api-keys"))
                    request.add_done_callback(lambda _: started.set())
                    try:
                        await started.wait()
                        assert not request.done(), "blocked operation never started"
                        await _five_heartbeats()
                        assert not request.done()
                        assert storage_thread["id"] != loop_thread
                        assert loop.time() - began == 0
                    except BaseException:
                        release.set()
                        await asyncio.gather(request, return_exceptions=True)
                        raise
                    release.set()
                    response = await request
                    assert response.status_code == 200
                    assert loop.time() - began == 0
        assert waits.waits == []
        assert sum(waits.waits) == 0

    asyncio.run(scenario(), loop_factory=FakeTimeLoop)
    assert worker_errors == []


def test_stripe_fragment_template_render_runs_off_loop_and_keeps_heartbeat_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(Settings(environment="test"), init_observability=False)
    raw_session = _active_console_session(app, "stripe-render-loop@example.com", monkeypatch)
    release = threading.Event()
    render_thread: dict[str, int] = {}
    worker_errors: list[str] = []
    original_render = console_credits.render_template

    monkeypatch.setattr(
        console_credits,
        "_load_saved_payment_method",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        console_credits,
        "_load_workspace_payments",
        lambda *_args, **_kwargs: ([], True),
    )

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        assert isinstance(loop, FakeTimeLoop)
        loop_obj = threading.current_thread()
        loop_thread = threading.get_ident()
        started = asyncio.Event()

        with record_waits() as waits:
            with loop.watch_workers(waits), pytest.MonkeyPatch.context() as mp:
                def blocking_render(*args: Any, **kwargs: Any) -> str:
                    current = threading.current_thread()
                    if current is not loop_obj and not loop.owns_worker(current):
                        return original_render(*args, **kwargs)
                    tid = threading.get_ident()
                    render_thread["id"] = tid
                    loop.call_soon_threadsafe(started.set)
                    if tid == loop_thread:
                        worker_errors.append("Stripe template ran on the event loop")
                        return original_render(*args, **kwargs)
                    with waits.unwatched():
                        if not release.wait(timeout=GUARD):
                            worker_errors.append("Stripe template blocked the event loop")
                    return original_render(*args, **kwargs)

                mp.setattr(console_credits, "render_template", blocking_render)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    cookies={"tr_session": raw_session},
                ) as client:
                    began = loop.time()
                    request = asyncio.create_task(client.get("/console/credits/stripe-details"))
                    request.add_done_callback(lambda _: started.set())
                    try:
                        await started.wait()
                        assert not request.done(), "blocked operation never started"
                        await _five_heartbeats()
                        assert not request.done()
                        assert render_thread["id"] != loop_thread
                        assert loop.time() - began == 0
                    except BaseException:
                        release.set()
                        await asyncio.gather(request, return_exceptions=True)
                        raise
                    release.set()
                    response = await request
                    assert response.status_code == 200
                    assert loop.time() - began == 0
        assert waits.waits == []
        assert sum(waits.waits) == 0

    asyncio.run(scenario(), loop_factory=FakeTimeLoop)
    assert worker_errors == []


def test_http_rate_limit_never_schedules_durable_store_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(
        Settings(environment="test", rate_limit_enabled=True),
        init_observability=False,
    )
    store_calls = 0
    target_store = STORE.target
    original = InMemoryStore.hit_rate_limit

    def reject_store_hit(self: InMemoryStore, **kwargs: Any) -> Any:
        nonlocal store_calls
        if self is not target_store:
            return original(self, **kwargs)  # another test's store
        store_calls += 1
        raise AssertionError("HTTP limiter touched durable storage")

    monkeypatch.setattr(InMemoryStore, "hit_rate_limit", reject_store_hit)

    async def scenario() -> None:
        # The loop's clock moves only on its own timers, so no request
        # deadline (the body read's) can run out on a slow machine; none ran.
        began = asyncio.get_running_loop().time()
        loop_thread = threading.get_ident()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            response = await client.post(
                "/v1/signup",
                headers={"x-forwarded-for": "203.0.113.111"},
                json={},
            )
            assert response.status_code == 400
            assert threading.get_ident() == loop_thread
            assert store_calls == 0
        assert asyncio.get_running_loop().time() == began

    asyncio.run(scenario(), loop_factory=FakeTimeLoop)


def test_public_read_rate_limit_stays_inline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_threads: list[int] = []
    original = InMemoryRateLimits.hit
    original_init = InMemoryRateLimits.__init__
    owner = threading.current_thread()
    limits: list[InMemoryRateLimits] = []

    def kept_init(self: InMemoryRateLimits, *args: Any, **kwargs: Any) -> None:
        if threading.current_thread() is owner:
            limits.append(self)
        original_init(self, *args, **kwargs)

    def spy_hit(self: InMemoryRateLimits, **kwargs: Any) -> Any:
        # Any thread's, but only of this app's limiters.
        if any(self is limiter for limiter in limits):
            seen_threads.append(threading.get_ident())
        return original(self, **kwargs)

    monkeypatch.setattr(InMemoryRateLimits, "hit", spy_hit)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(InMemoryRateLimits, "__init__", kept_init)
        app = create_app(
            Settings(environment="test", rate_limit_enabled=True),
            init_observability=False,
        )

    async def scenario() -> None:
        # The loop's clock moves only on its own timers, so no request
        # deadline (the body read's) can run out on a slow machine; none ran.
        began = asyncio.get_running_loop().time()
        loop_thread = threading.get_ident()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            response = await client.get("/v1/models")
        assert response.status_code == 200
        assert seen_threads == [loop_thread]
        assert asyncio.get_running_loop().time() == began

    asyncio.run(scenario(), loop_factory=FakeTimeLoop)
