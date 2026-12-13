from __future__ import annotations

import ast
import asyncio
import re
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from trusted_router import workspace_billing_gate as gate
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest
from trusted_router.services.keyed_admission import KeyedConcurrencyAdmission


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": []})


def _body(subject: str) -> GatewayAuthorizeRequest:
    return GatewayAuthorizeRequest(
        api_key_lookup_hash=subject,
        model="anthropic/claude-haiku-4.5",
        estimated_input_tokens=1,
        max_output_tokens=1,
    )


def test_keyed_admission_isolates_subjects_and_releases_capacity() -> None:
    admission = KeyedConcurrencyAdmission(max_subjects=2)

    assert admission.try_acquire("hot", limit=2)
    assert admission.try_acquire("hot", limit=2)
    assert not admission.try_acquire("hot", limit=2)
    assert admission.try_acquire("other", limit=1)
    assert not admission.try_acquire("third", limit=1)

    admission.release("hot")
    assert admission.try_acquire("hot", limit=2)
    admission.release("hot")
    admission.release("hot")
    assert admission.count("hot") == 0
    assert admission.try_acquire("third", limit=1)


def test_authorize_rejects_same_key_saturation_without_queueing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject = "lookup-admission-regression"
    started = threading.Event()
    release = threading.Event()

    def blocking_authorize(*_args: object) -> dict[str, object]:
        started.set()
        assert release.wait(timeout=5)
        return {"data": {"authorization_id": "gwa-admitted"}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync", blocking_authorize)
    settings = Settings(
        environment="test",
        gateway_authorize_max_in_flight_per_key=1,
    )

    async def scenario() -> None:
        first = asyncio.create_task(gateway.authorize_gateway(_request(), _body(subject), settings))
        assert await asyncio.to_thread(started.wait, 5)

        with pytest.raises(HTTPException) as raised:
            await gateway.authorize_gateway(_request(), _body(subject), settings)
        assert raised.value.status_code == 429
        assert raised.value.headers == {"Retry-After": "1"}
        assert raised.value.detail["error"]["type"] == "rate_limited"

        # Another key retains capacity while the hot key is blocked.
        other = asyncio.create_task(
            gateway.authorize_gateway(_request(), _body(f"{subject}-other"), settings)
        )
        release.set()
        assert (await first)["data"]["authorization_id"] == "gwa-admitted"
        assert (await other)["data"]["authorization_id"] == "gwa-admitted"

        # The finally block returns capacity after completion.
        assert gateway._AUTHORIZE_ADMISSION.count(subject) == 0
        again = await gateway.authorize_gateway(_request(), _body(subject), settings)
        assert again["data"]["authorization_id"] == "gwa-admitted"

    asyncio.run(scenario())


def test_gateway_authorize_admission_limit_must_be_positive() -> None:
    with pytest.raises(
        ValueError,
        match="TR_GATEWAY_AUTHORIZE_MAX_IN_FLIGHT_PER_KEY must be positive",
    ):
        Settings(environment="test", gateway_authorize_max_in_flight_per_key=0)


@pytest.mark.parametrize(("kind", "outcome", "wait", "queued", "expected"), [
    ("authorize", gate.WAITERS_FULL, 0, 8, True),
    ("authorize", gate.WAITERS_FULL, 0, 1, False),  # process-wide queue, not this workspace
    ("authorize", gate.TIMEOUT, 1, 0, True),
    ("authorize", gate.TIMEOUT, 0.1, 0, False),
    ("authorize", gate.WAITED, 2, 8, False),
    ("settle_one_commit", gate.TIMEOUT, 2, 8, False),
    ("finalize", gate.WAITERS_FULL, 0, 8, False),
])
def test_only_an_active_overflowing_reserve_marks_its_subject(
    monkeypatch: pytest.MonkeyPatch, kind: str, outcome: str, wait: float, queued: int, expected: bool,
) -> None:
    monkeypatch.setattr(gate.WORKSPACE_GATE, "acquire", lambda *a, **kw: (
        None, gate.GatePass(outcome, False, wait_seconds=wait, queued=queued),
    ))
    gate.forget_request_waits()
    with gate.observe_reserve_pressure("a"), pytest.raises(RuntimeError, match="rollback"):
        with gate.workspace_billing_gate("ws", width=1, max_waiters=8, wait_seconds=5, budget_seconds=20, kind=kind):
            assert gate.reserve_under_pressure("a") is expected
            assert not gate.reserve_under_pressure("b")
            raise RuntimeError("rollback")
    assert not gate.reserve_under_pressure("a")


@pytest.mark.parametrize("enabled", [False, True])
def test_spanner_bypass_backpressures_only_its_own_key_and_recovers(
    monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    subject = "reserve-backpressure"
    both_started = threading.Event()
    finish = threading.Event()
    lock = threading.Lock()
    calls = 0
    settings = Settings(environment="test").model_copy(update={
        "storage_backend": "spanner-clickhouse", "gateway_authorize_reserve_backpressure": enabled,
    })
    monkeypatch.setattr(gate.WORKSPACE_GATE, "acquire", lambda *a, **kw: (
        None, gate.GatePass(gate.WAITERS_FULL, False, queued=8),
    ))

    def worker(_req: Request, body: GatewayAuthorizeRequest, *_args: Any) -> dict:
        nonlocal calls
        if body.api_key_lookup_hash == subject:
            with gate.workspace_billing_gate("ws", width=1, max_waiters=8, wait_seconds=5, budget_seconds=20, kind="authorize"):
                with lock:
                    calls += 1
                    ordinal = calls
                    if ordinal == 2:
                        both_started.set()
                if ordinal <= 2:
                    assert finish.wait(5)
        return {"data": {"authorization_id": "ok"}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync", worker)

    async def call(key: str) -> dict:
        return await gateway.authorize_gateway(_request(), _body(key), settings)

    async def scenario() -> None:
        pending = [asyncio.create_task(call(subject)) for _ in range(2)]
        try:
            assert await asyncio.to_thread(both_started.wait, 5)
            if enabled:
                with pytest.raises(HTTPException) as err:
                    await call(subject)
                assert err.value.status_code == 429
                assert err.value.headers == {"Retry-After": "1"}
                assert "concurrent reserves" in err.value.detail["error"]["message"]
                assert calls == 2
            else:
                await call(subject)
            await call("unrelated")
        finally:
            finish.set()
            await asyncio.gather(*pending)
        assert not gate.reserve_under_pressure(subject)
        await call(subject)

    asyncio.run(scenario())


_ERROR_CONSTRUCTORS = frozenset({
    "api_error",
    "expected_api_error",
    "HTTPException",
    "ExpectedHTTPException",
    "error_body",
    "error_response",
})


def _call_target_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _is_rate_limited_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "RATE_LIMITED":
        return True
    if isinstance(node, ast.Name) and node.id == "RATE_LIMITED":
        return True
    return isinstance(node, ast.Constant) and node.value == "rate_limited"


def _is_error_type_rate_limited(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ErrorType"
        and node.attr == "RATE_LIMITED"
    )


def _is_known_non_rate_limited_error_type(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "ErrorType":
        return node.attr != "RATE_LIMITED"
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value != "rate_limited"


def _call_arg(call: ast.Call, pos: int, kw_name: str) -> ast.AST | None:
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(kw.arg is None for kw in call.keywords):
        raise AssertionError(
            f"Unsupported starred/unpacked arguments in api_error call at line {call.lineno}: {ast.dump(call)}"
        )
    kw_match = next((kw.value for kw in call.keywords if kw.arg == kw_name), None)
    if pos < len(call.args):
        assert kw_match is None, f"Duplicate argument {kw_name!r} in api_error call at line {call.lineno}"
        return call.args[pos]
    return kw_match


def _extract_gate_message_literals(node: ast.AST) -> set[str]:
    """Require a string literal or a conditional expression whose two arms are string literals."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        if (
            isinstance(node.body, ast.Constant)
            and isinstance(node.body.value, str)
            and isinstance(node.orelse, ast.Constant)
            and isinstance(node.orelse.value, str)
        ):
            return {node.body.value, node.orelse.value}
        raise AssertionError(
            "authorize_gateway RATE_LIMITED api_error conditional message must have two string literal arms; "
            f"got {ast.dump(node)}"
        )
    raise AssertionError(
        "authorize_gateway RATE_LIMITED api_error message must be a string literal or a conditional expression "
        f"whose two arms are string literals; got {ast.dump(node)}"
    )


def _reachable_module_helpers(
    tree: ast.Module,
    root_func: ast.FunctionDef | ast.AsyncFunctionDef,
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """Return every top-level function in tree reachable via calls from root_func."""
    module_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not root_func
    }
    reachable: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    queue: list[ast.FunctionDef | ast.AsyncFunctionDef] = [root_func]
    while queue:
        current = queue.pop()
        for node in ast.walk(current):
            if not isinstance(node, ast.Call):
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and sub.id in module_funcs and sub.id not in reachable:
                    helper = module_funcs[sub.id]
                    reachable[sub.id] = helper
                    queue.append(helper)
    return reachable


def _helper_raises_rate_limited(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    has_raise_or_error = any(
        isinstance(node, ast.Raise)
        or (isinstance(node, ast.Call) and _call_target_name(node) in _ERROR_CONSTRUCTORS)
        for node in ast.walk(fn)
    )
    if not has_raise_or_error:
        return False
    return any(_is_rate_limited_expr(node) for node in ast.walk(fn))


def _authorize_gateway_in_flight_messages_from_source(source: str) -> set[str]:
    """Pin the per-key in-flight refusal construction in authorize_gateway."""
    tree = ast.parse(source)
    func = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == "authorize_gateway"
        ),
        None,
    )
    assert func is not None, "authorize_gateway not found in gateway.py"

    for helper_name, helper_fn in _reachable_module_helpers(tree, func).items():
        if _helper_raises_rate_limited(helper_fn):
            raise AssertionError(
                f"authorize_gateway reaches module helper {helper_name!r} (line {helper_fn.lineno}) "
                "which raises or constructs a RATE_LIMITED error"
            )

    direct_raises = {
        node.exc
        for node in ast.walk(func)
        if isinstance(node, ast.Raise) and node.exc is not None
    }

    rate_limited_calls: list[tuple[ast.Call, ast.AST]] = []
    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        target = _call_target_name(node)
        if target not in {"api_error", "expected_api_error"}:
            continue
        type_arg = _call_arg(node, 2, "type_")
        assert type_arg is not None, f"{target} call in authorize_gateway at line {node.lineno} has no type_ argument"
        if _is_rate_limited_expr(type_arg):
            rate_limited_calls.append((node, type_arg))
        elif not _is_known_non_rate_limited_error_type(type_arg):
            raise AssertionError(
                f"Cannot statically verify error type of {target} call in authorize_gateway at line {node.lineno}: "
                f"{ast.dump(type_arg)}"
            )

    if len(rate_limited_calls) != 1:
        lines = [call.lineno for call, _ in rate_limited_calls]
        raise AssertionError(
            "Expected exactly one ErrorType.RATE_LIMITED api_error call in authorize_gateway, "
            f"found {len(rate_limited_calls)} (lines {lines})"
        )

    call, type_arg = rate_limited_calls[0]
    if _call_target_name(call) != "api_error":
        raise AssertionError(
            f"Expected authorize_gateway RATE_LIMITED refusal at line {call.lineno} to use api_error, "
            f"got {_call_target_name(call)!r}"
        )
    if not _is_error_type_rate_limited(type_arg):
        raise AssertionError(
            f"Expected authorize_gateway RATE_LIMITED api_error at line {call.lineno} to pass ErrorType.RATE_LIMITED; "
            f"got {ast.dump(type_arg)}"
        )
    if call not in direct_raises:
        raise AssertionError(
            f"Expected authorize_gateway RATE_LIMITED api_error call at line {call.lineno} to be directly raised"
        )

    for node in ast.walk(func):
        if node is type_arg:
            continue
        if _is_rate_limited_expr(node):
            raise AssertionError(
                f"Unexpected second RATE_LIMITED reference in authorize_gateway at line {getattr(node, 'lineno', '?')}: "
                f"{ast.dump(node)}"
            )

    code_arg = _call_arg(call, 0, "code")
    if not (isinstance(code_arg, ast.Constant) and type(code_arg.value) is int and code_arg.value == 429):
        raise AssertionError(
            f"authorize_gateway RATE_LIMITED api_error status (code) at line {call.lineno} must be integer literal 429; "
            f"got {ast.dump(code_arg) if code_arg is not None else None}"
        )

    msg_arg = _call_arg(call, 1, "message")
    assert msg_arg is not None, f"authorize_gateway RATE_LIMITED api_error at line {call.lineno} has no message argument"
    return _extract_gate_message_literals(msg_arg)


def _authorize_gateway_in_flight_messages(gateway_path: Path) -> set[str]:
    return _authorize_gateway_in_flight_messages_from_source(gateway_path.read_text(encoding="utf-8"))


def _go_in_flight_pin(go_path: Path) -> tuple[str, set[str]]:
    """Read the in-flight refusal type and exact message set from shadow_full.go."""
    go = go_path.read_text(encoding="utf-8")
    refusals = re.findall(r'^\s*inFlightRefusal\s*=\s*"([^"]*)"', go, re.M)
    assert len(refusals) == 1, f"Expected one inFlightRefusal const, found {refusals!r}"
    msg_consts = dict(re.findall(r'^\s*(inFlight\w*Message)\s*=\s*"([^"]*)"', go, re.M))
    assert msg_consts, "No inFlight*Message constants found in shadow_full.go"
    match = re.search(r"^\s*var\s+inFlightMessages\s*=\s*\[\]string\{([^}]*)\}", go, re.M | re.S)
    assert match is not None, "inFlightMessages slice not found in shadow_full.go"
    assert "slices.Contains(inFlightMessages, errorOf(a).message)" in go

    body = re.sub(r"//.*", "", match.group(1))
    messages: set[str] = set()
    for raw_item in body.split(","):
        item = raw_item.strip()
        if not item:
            continue
        if len(item) >= 2 and item[0] == '"' and item[-1] == '"':
            messages.add(item[1:-1])
        else:
            assert item in msg_consts, f"Unknown identifier {item!r} in inFlightMessages"
            messages.add(msg_consts[item])
    assert set(msg_consts.values()) == messages, (
        f"inFlight*Message constants {set(msg_consts.values())!r} do not match inFlightMessages {messages!r}"
    )
    return refusals[0], messages


def test_edge_full_shadow_reads_this_refusal_by_its_type_and_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The edge's full shadow tells this gate's 429 from any other by its
    type and exact messages (fastpath/internal/edge/shadow_full.go,
    inFlightRefusal, inFlightMessage, inFlightReserveMessage and
    inFlightMessages): a request the edge's decide path passed at its own
    per-key in-flight limit that this gate refuses is the same call,
    passed.inflight.key, and any other is inflight_unchecked.<pass>, never a
    paging would-admit. The ingress limiter's 429 shares the type, so the
    messages must stay exact and distinct."""
    root = Path(__file__).resolve().parents[1]

    # 1. Unnarrowed refusal at gateway_authorize_max_in_flight_per_key.
    normal_subject = "lookup-admission-edge-pin"
    started = threading.Event()
    release = threading.Event()

    def blocking_authorize(*_args: object) -> dict[str, object]:
        started.set()
        assert release.wait(timeout=5)
        return {"data": {"authorization_id": "gwa-admitted"}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync", blocking_authorize)
    normal_settings = Settings(environment="test", gateway_authorize_max_in_flight_per_key=1)

    async def normal_refused() -> dict[str, object]:
        first = asyncio.create_task(gateway.authorize_gateway(_request(), _body(normal_subject), normal_settings))
        assert await asyncio.to_thread(started.wait, 5)
        try:
            with pytest.raises(HTTPException) as raised:
                await gateway.authorize_gateway(_request(), _body(normal_subject), normal_settings)
        finally:
            release.set()
            await first
        assert raised.value.status_code == 429
        detail = raised.value.detail
        assert isinstance(detail, dict)
        return detail

    normal_error = asyncio.run(normal_refused())["error"]
    assert isinstance(normal_error, dict)

    # 2. Narrowed refusal while reserve_under_pressure lowers the limit to 2.
    narrowed_subject = "lookup-admission-edge-pin-narrowed"
    both_started = threading.Event()
    finish = threading.Event()
    lock = threading.Lock()
    calls = 0
    narrowed_settings = Settings(environment="test").model_copy(update={
        "storage_backend": "spanner-clickhouse",
        "gateway_authorize_reserve_backpressure": True,
        "gateway_authorize_max_in_flight_per_key": 4,
    })
    monkeypatch.setattr(gate.WORKSPACE_GATE, "acquire", lambda *a, **kw: (
        None, gate.GatePass(gate.WAITERS_FULL, False, queued=8),
    ))

    def narrowed_worker(_req: Request, body: GatewayAuthorizeRequest, *_args: Any) -> dict[str, object]:
        nonlocal calls
        with gate.workspace_billing_gate("ws", width=1, max_waiters=8, wait_seconds=5, budget_seconds=20, kind="authorize"):
            with lock:
                calls += 1
                ordinal = calls
                if ordinal == 2:
                    both_started.set()
            if ordinal <= 2:
                assert finish.wait(5)
        return {"data": {"authorization_id": "ok"}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync", narrowed_worker)

    async def narrowed_refused() -> dict[str, object]:
        pending = [
            asyncio.create_task(gateway.authorize_gateway(_request(), _body(narrowed_subject), narrowed_settings))
            for _ in range(2)
        ]
        try:
            assert await asyncio.to_thread(both_started.wait, 5)
            with pytest.raises(HTTPException) as raised:
                await gateway.authorize_gateway(_request(), _body(narrowed_subject), narrowed_settings)
        finally:
            finish.set()
            await asyncio.gather(*pending)
        assert not gate.reserve_under_pressure(narrowed_subject)
        assert gateway._AUTHORIZE_ADMISSION.count(narrowed_subject) == 0
        assert raised.value.status_code == 429
        detail = raised.value.detail
        assert isinstance(detail, dict)
        return detail

    narrowed_error = asyncio.run(narrowed_refused())["error"]
    assert isinstance(narrowed_error, dict)

    assert normal_error["type"] == narrowed_error["type"]
    produced_messages = {normal_error["message"], narrowed_error["message"]}
    assert len(produced_messages) == 2

    gate_messages = _authorize_gateway_in_flight_messages(root / "src/trusted_router/routes/internal/gateway.py")
    go_refusal, go_messages = _go_in_flight_pin(root / "fastpath/internal/edge/shadow_full.go")

    assert go_refusal == normal_error["type"]
    assert produced_messages == gate_messages
    assert go_messages == gate_messages
    assert "Rate limit exceeded" not in go_messages


def test_authorize_gateway_in_flight_source_pin_accepts_and_rejects_constructions() -> None:
    """The AST pin accepts only a single direct ErrorType.RATE_LIMITED 429 api_error
    whose message is a string literal or two-arm conditional of string literals,
    ignores non-RATE_LIMITED 429s in downstream helpers, and rejects every other
    construction loudly."""
    assert _authorize_gateway_in_flight_messages_from_source(
        """
async def authorize_gateway():
    if cond:
        raise api_error(code=429, message="Only one message", type_=ErrorType.RATE_LIMITED)
    return _authorize_gateway_sync()

def _authorize_gateway_sync():
    raise api_error(429, spend_window_limit_error_message(d), ErrorType.KEY_WINDOW_LIMIT_EXCEEDED)
"""
    ) == {"Only one message"}

    assert _authorize_gateway_in_flight_messages_from_source(
        """
async def authorize_gateway():
    raise api_error(429, "A" if narrowed else "B", ErrorType.RATE_LIMITED)
"""
    ) == {"A", "B"}

    bad_sources = [
        (
            "nested conditional",
            """
async def authorize_gateway():
    raise api_error(429, "A" if narrowed else ("B" if other else "C"), ErrorType.RATE_LIMITED)
""",
            "two string literal arms",
        ),
        (
            "status via variable",
            """
async def authorize_gateway():
    status = 429
    raise api_error(status, "A" if narrowed else "B", ErrorType.RATE_LIMITED)
""",
            "integer literal 429",
        ),
        (
            "message via += variable",
            """
async def authorize_gateway():
    msg = "A" if narrowed else "B"
    msg += "!"
    raise api_error(429, msg, ErrorType.RATE_LIMITED)
""",
            "string literal or a conditional expression",
        ),
        (
            "second RATE_LIMITED api_error",
            """
async def authorize_gateway():
    if a:
        raise api_error(429, "A", ErrorType.RATE_LIMITED)
    raise api_error(code=429, message="B", type_=ErrorType.RATE_LIMITED)
""",
            "Expected exactly one ErrorType.RATE_LIMITED api_error call",
        ),
        (
            "changed error type",
            """
async def authorize_gateway():
    raise api_error(429, "A" if narrowed else "B", ErrorType.FORBIDDEN)
""",
            "Expected exactly one ErrorType.RATE_LIMITED api_error call",
        ),
        (
            "helper raising RATE_LIMITED",
            """
def _reject_in_flight():
    raise api_error(429, "Hidden", ErrorType.RATE_LIMITED)

async def authorize_gateway():
    if other:
        _reject_in_flight()
    raise api_error(429, "A" if narrowed else "B", ErrorType.RATE_LIMITED)
""",
            "reaches module helper '_reject_in_flight'",
        ),
        (
            "transitive helper raising RATE_LIMITED",
            """
def _leaf_reject():
    raise api_error(code=429, message="Hidden", type_=ErrorType.RATE_LIMITED)

def _mid():
    _leaf_reject()

async def authorize_gateway():
    _mid()
    raise api_error(429, "A" if narrowed else "B", ErrorType.RATE_LIMITED)
""",
            "reaches module helper '_leaf_reject'",
        ),
    ]
    for label, src, pattern in bad_sources:
        with pytest.raises(AssertionError, match=pattern):
            _authorize_gateway_in_flight_messages_from_source(src)
        assert label
