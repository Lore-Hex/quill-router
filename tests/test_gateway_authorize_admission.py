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
    "error_body",
    "error_response",
})
_RAW_HTTP_EXCEPTIONS = frozenset({
    "HTTPException",
    "ExpectedHTTPException",
})

# In gateway.py, the two spend-window 429 refusals in _authorize_gateway_sync_impl
# (near lines 2237 and 2309) pass ErrorType.KEY_WINDOW_LIMIT_EXCEEDED rather than
# ErrorType.RATE_LIMITED. No function in gateway.py other than authorize_gateway
# may construct an ErrorType.RATE_LIMITED error, and only _authorize_gateway_sync_impl
# may construct a non-RATE_LIMITED 429 (specifically ErrorType.KEY_WINDOW_LIMIT_EXCEEDED).
_ALLOWED_SPEND_WINDOW_429_FUNCTIONS = frozenset({"_authorize_gateway_sync_impl"})

# Normalized AST dump (annotate_fields=True, include_attributes=False) of the
# enclosing if-statement around authorize_gateway's per-key in-flight refusal.
# Locations, comments and formatting do not change this fingerprint.
_EXPECTED_IN_FLIGHT_REFUSAL_IF_AST = (
    "If("
    "test=UnaryOp(op=Not(), operand=Call("
    "func=Attribute(value=Name(id='_AUTHORIZE_ADMISSION', ctx=Load()), attr='try_acquire', ctx=Load()), "
    "args=[Name(id='subject', ctx=Load())], "
    "keywords=[keyword(arg='limit', value=Name(id='limit', ctx=Load()))])), "
    "body=["
    "Expr(value=Call("
    "func=Attribute(value=Name(id='logger', ctx=Load()), attr='warning', ctx=Load()), "
    "args=[IfExp(test=Name(id='narrowed', ctx=Load()), "
    "body=Constant(value='billing.authorize_reserve_backpressure'), "
    "orelse=Constant(value='billing.authorize_admission_limited'))], "
    "keywords=[keyword(arg='extra', value=Dict("
    "keys=[Constant(value='request_id'), Constant(value='key_subject_fingerprint'), Constant(value='limit')], "
    "values=["
    "Call(func=Name(id='getattr', ctx=Load()), "
    "args=[Attribute(value=Name(id='request', ctx=Load()), attr='state', ctx=Load()), "
    "Constant(value='request_id'), Constant(value=None)], keywords=[]), "
    "Subscript(value=Call(func=Attribute(value=Call("
    "func=Attribute(value=Name(id='hashlib', ctx=Load()), attr='sha256', ctx=Load()), "
    "args=[Call(func=Attribute(value=Name(id='subject', ctx=Load()), attr='encode', ctx=Load()), "
    "args=[Constant(value='utf-8')], keywords=[])], keywords=[]), "
    "attr='hexdigest', ctx=Load()), args=[], keywords=[]), "
    "slice=Slice(upper=Constant(value=16)), ctx=Load()), "
    "Name(id='limit', ctx=Load())]))])), "
    "Raise(exc=Call("
    "func=Name(id='api_error', ctx=Load()), "
    "args=["
    "Constant(value=429), "
    "IfExp(test=Name(id='narrowed', ctx=Load()), "
    "body=Constant(value='Too many concurrent reserves for this API key'), "
    "orelse=Constant(value='Too many concurrent requests for this API key')), "
    "Attribute(value=Name(id='ErrorType', ctx=Load()), attr='RATE_LIMITED', ctx=Load())], "
    "keywords=[keyword(arg='headers', value=Dict("
    "keys=[Constant(value='Retry-After')], values=[Constant(value='1')]))]))], "
    "orelse=[])"
)


def _call_target_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _is_error_type_attr(node: ast.AST | None, attr: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ErrorType"
        and node.attr == attr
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


def _find_in_flight_raises_in_own_body(
    stmts: list[ast.stmt],
    enclosing_if: ast.If | None = None,
) -> list[tuple[ast.Raise, ast.Call, ast.AST, ast.If | None]]:
    """Find every `raise api_error(..., ErrorType.RATE_LIMITED)` in a function's own body."""
    found: list[tuple[ast.Raise, ast.Call, ast.AST, ast.If | None]] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.Raise):
            if isinstance(stmt.exc, ast.Call) and _call_target_name(stmt.exc) == "api_error":
                type_arg = _call_arg(stmt.exc, 2, "type_")
                if _is_error_type_attr(type_arg, "RATE_LIMITED"):
                    assert type_arg is not None
                    found.append((stmt, stmt.exc, type_arg, enclosing_if))
            continue
        if isinstance(stmt, ast.If):
            found.extend(_find_in_flight_raises_in_own_body(stmt.body, stmt))
            found.extend(_find_in_flight_raises_in_own_body(stmt.orelse, stmt))
            continue
        for child_body_attr in ("body", "orelse", "finalbody"):
            child_stmts = getattr(stmt, child_body_attr, None)
            if isinstance(child_stmts, list) and all(isinstance(s, ast.stmt) for s in child_stmts):
                found.extend(_find_in_flight_raises_in_own_body(child_stmts, enclosing_if))
        if isinstance(stmt, (ast.Try, ast.TryStar)):
            for handler in stmt.handlers:
                found.extend(_find_in_flight_raises_in_own_body(handler.body, enclosing_if))
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                found.extend(_find_in_flight_raises_in_own_body(case.body, enclosing_if))
    return found


def _iter_scoped_nodes(
    node: ast.AST,
    scope: str = "<module>",
) -> list[tuple[str, ast.AST]]:
    """Return every AST node paired with its enclosing function (or '<module>') name."""
    items: list[tuple[str, ast.AST]] = []

    def visit(cur: ast.AST, cur_scope: str) -> None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            next_scope = cur.name if cur_scope == "<module>" else f"{cur_scope}.{cur.name}"
            for child in ast.iter_child_nodes(cur):
                visit(child, next_scope)
            return
        if isinstance(cur, ast.ClassDef):
            next_scope = cur.name if cur_scope == "<module>" else f"{cur_scope}.{cur.name}"
            for child in ast.iter_child_nodes(cur):
                visit(child, next_scope)
            return
        items.append((cur_scope, cur))
        for child in ast.iter_child_nodes(cur):
            visit(child, cur_scope)

    visit(node, scope)
    return items


def _authorize_gateway_in_flight_messages_from_source(
    source: str,
    *,
    expected_fingerprint: str | None = _EXPECTED_IN_FLIGHT_REFUSAL_IF_AST,
) -> set[str]:
    """Pin the per-key in-flight refusal block in authorize_gateway and guard the gateway module."""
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

    in_flight_raises = _find_in_flight_raises_in_own_body(func.body)
    if len(in_flight_raises) != 1:
        lines = [r.lineno for r, _, _, _ in in_flight_raises]
        raise AssertionError(
            "Expected exactly one raise api_error(..., ErrorType.RATE_LIMITED) in authorize_gateway, "
            f"found {len(in_flight_raises)} (lines {lines})"
        )

    raise_node, refusal_call, refusal_type_arg, enclosing_if = in_flight_raises[0]
    if enclosing_if is None:
        raise AssertionError(
            f"authorize_gateway RATE_LIMITED raise at line {raise_node.lineno} has no enclosing if statement"
        )

    fingerprint = ast.dump(enclosing_if, annotate_fields=True, include_attributes=False)
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        raise AssertionError(
            "the in-flight gate's refusal changed; check every message it can now send against "
            "inFlightMessages in fastpath/internal/edge/shadow_full.go, then update this fingerprint\n"
            f"expected: {expected_fingerprint}\n"
            f"got:      {fingerprint}"
        )

    code_arg = _call_arg(refusal_call, 0, "code")
    if not (isinstance(code_arg, ast.Constant) and type(code_arg.value) is int and code_arg.value == 429):
        raise AssertionError(
            f"authorize_gateway RATE_LIMITED api_error status (code) at line {refusal_call.lineno} "
            f"must be integer literal 429; got {ast.dump(code_arg) if code_arg is not None else None}"
        )
    msg_arg = _call_arg(refusal_call, 1, "message")
    assert msg_arg is not None, f"authorize_gateway RATE_LIMITED api_error at line {refusal_call.lineno} has no message argument"
    messages = _extract_gate_message_literals(msg_arg)

    scoped_nodes = _iter_scoped_nodes(tree)
    for scope, node in scoped_nodes:
        if not isinstance(node, ast.Call) or node is refusal_call:
            continue
        target = _call_target_name(node)
        if target in _RAW_HTTP_EXCEPTIONS:
            raise AssertionError(
                f"Function {scope!r} (line {node.lineno}) constructs {target} directly instead of api_error"
            )
        if target not in _ERROR_CONSTRUCTORS:
            continue
        type_arg = _call_arg(node, 2, "type_")
        if type_arg is None or not _is_known_non_rate_limited_error_type(type_arg):
            raise AssertionError(
                f"Function {scope!r} (line {node.lineno}) constructs {target} with RATE_LIMITED or "
                f"unverified error type: {ast.dump(type_arg) if type_arg is not None else None}"
            )
        other_code_arg = _call_arg(node, 0, "code")
        if (
            isinstance(other_code_arg, ast.Constant)
            and type(other_code_arg.value) is int
            and other_code_arg.value == 429
            and not (
                scope in _ALLOWED_SPEND_WINDOW_429_FUNCTIONS
                and _is_error_type_attr(type_arg, "KEY_WINDOW_LIMIT_EXCEEDED")
            )
        ):
            raise AssertionError(
                f"Function {scope!r} (line {node.lineno}) constructs 429 {target} outside allowed "
                f"spend-window refusals ({sorted(_ALLOWED_SPEND_WINDOW_429_FUNCTIONS)}): {ast.dump(type_arg)}"
            )

    for scope, node in scoped_nodes:
        if node is refusal_type_arg:
            continue
        if (
            (isinstance(node, ast.Attribute) and node.attr == "RATE_LIMITED")
            or (isinstance(node, ast.Name) and node.id == "RATE_LIMITED")
            or (isinstance(node, ast.alias) and node.name == "RATE_LIMITED")
        ):
            raise AssertionError(
                f"Unexpected RATE_LIMITED reference in {scope!r} (line {getattr(node, 'lineno', '?')}): "
                f"{ast.dump(node)}"
            )

    return messages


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
    monkeypatch.delenv("TR_GATEWAY_AUTHORIZE_MAX_IN_FLIGHT_PER_KEY", raising=False)
    default_settings = Settings(environment="test")
    default_limit = default_settings.gateway_authorize_max_in_flight_per_key
    assert default_limit == Settings.model_fields["gateway_authorize_max_in_flight_per_key"].default
    assert isinstance(default_limit, int) and default_limit > 2

    def _saturate_refusal(subject: str, settings: Settings, limit: int) -> dict[str, Any]:
        all_started = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        calls = 0

        def blocking_authorize(*_args: object) -> dict[str, object]:
            nonlocal calls
            with lock:
                calls += 1
                if calls == limit:
                    all_started.set()
            assert release.wait(timeout=5)
            return {"data": {"authorization_id": "gwa-admitted"}}

        monkeypatch.setattr(gateway, "_authorize_gateway_sync", blocking_authorize)

        async def run() -> dict[str, Any]:
            pending = [
                asyncio.create_task(gateway.authorize_gateway(_request(), _body(subject), settings))
                for _ in range(limit)
            ]
            try:
                assert await asyncio.to_thread(all_started.wait, 5)
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == limit
                with pytest.raises(HTTPException) as raised:
                    await gateway.authorize_gateway(_request(), _body(subject), settings)
            finally:
                release.set()
                await asyncio.gather(*pending)
            assert gateway._AUTHORIZE_ADMISSION.count(subject) == 0
            assert raised.value.status_code == 429
            detail = raised.value.detail
            assert isinstance(detail, dict)
            err = detail["error"]
            assert isinstance(err, dict)
            return err

        return asyncio.run(run())

    # 1. Unnarrowed refusal at the real default gateway_authorize_max_in_flight_per_key.
    default_error = _saturate_refusal("lookup-admission-edge-pin-default", default_settings, default_limit)

    # 2. Unnarrowed refusal at a small configured limit.
    small_settings = Settings(environment="test", gateway_authorize_max_in_flight_per_key=1)
    small_error = _saturate_refusal("lookup-admission-edge-pin-small", small_settings, 1)

    # 3. Narrowed refusal while reserve_under_pressure lowers the default limit to 2.
    narrowed_subject = "lookup-admission-edge-pin-narrowed"
    both_started = threading.Event()
    finish = threading.Event()
    lock = threading.Lock()
    calls = 0
    narrowed_settings = default_settings.model_copy(update={
        "storage_backend": "spanner-clickhouse",
        "gateway_authorize_reserve_backpressure": True,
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

    async def narrowed_refused() -> dict[str, Any]:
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
        err = detail["error"]
        assert isinstance(err, dict)
        return err

    narrowed_error = asyncio.run(narrowed_refused())

    refusals = [default_error, narrowed_error, small_error]
    produced_types = {err["type"] for err in refusals}
    produced_messages = {err["message"] for err in refusals}

    go_refusal, go_messages = _go_in_flight_pin(root / "fastpath/internal/edge/shadow_full.go")
    assert produced_types == {go_refusal}
    assert produced_messages == go_messages
    assert "Rate limit exceeded" not in go_messages

    gate_messages = _authorize_gateway_in_flight_messages(root / "src/trusted_router/routes/internal/gateway.py")
    assert gate_messages == go_messages


def test_authorize_gateway_in_flight_source_pin_accepts_and_rejects_constructions() -> None:
    """The AST pin fingerprints authorize_gateway's enclosing in-flight refusal
    if-block (ignoring formatting and comments), checks its message literal set,
    allows unrelated 'rate_limited' logging and spend-window 429s in
    _authorize_gateway_sync_impl, and rejects any other RATE_LIMITED or
    unverified error construction anywhere in the gateway module."""
    root = Path(__file__).resolve().parents[1]
    expected_messages = {
        "Too many concurrent requests for this API key",
        "Too many concurrent reserves for this API key",
    }

    # Check the real gateway.py directly (reformatting gateway.py must keep this passing).
    assert _authorize_gateway_in_flight_messages(root / "src/trusted_router/routes/internal/gateway.py") == expected_messages

    refusal_block = """    if not _AUTHORIZE_ADMISSION.try_acquire(
        subject,
        limit=limit,
    ):
        logger.warning(
            "billing.authorize_reserve_backpressure" if narrowed else "billing.authorize_admission_limited",
            extra={
                "request_id": getattr(request.state, "request_id", None),
                "key_subject_fingerprint": hashlib.sha256(subject.encode("utf-8")).hexdigest()[:16],
                "limit": limit,
            },
        )
        raise api_error(
            429,
            "Too many concurrent reserves for this API key"
            if narrowed else "Too many concurrent requests for this API key",
            ErrorType.RATE_LIMITED,
            headers={"Retry-After": "1"},
        )"""

    canonical_src = (
        "async def authorize_gateway(request, body, settings):\n"
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n"
        f"{refusal_block}\n"
        "    return {}\n\n"
        "def _authorize_gateway_sync_impl():\n"
        "    if a:\n"
        "        raise api_error(429, spend_window_limit_error_message(window_decision), ErrorType.KEY_WINDOW_LIMIT_EXCEEDED)\n"
        "    raise api_error(429, spend_window_limit_error_message(exc.decision), ErrorType.KEY_WINDOW_LIMIT_EXCEEDED)\n\n"
        "def _heartbeat_rejection(code, reason):\n"
        '    return api_error(code, "Gateway heartbeat rejected", ErrorType.HEARTBEAT_REJECTED, extra={"reason": reason})\n\n'
        "def _gateway_authorization_by_gateway_request_id_sync():\n"
        '    raise api_error(409, "Multiple authorizations", "ambiguous_gateway_request_id")\n'
    )
    assert _authorize_gateway_in_flight_messages_from_source(canonical_src) == expected_messages

    # Reformatting and adding comments inside the refusal block must pass.
    reformatted_block = """    if not _AUTHORIZE_ADMISSION.try_acquire(subject, limit=limit):
        # Comment inside the refusal block does not alter the AST fingerprint.
        logger.warning(
            "billing.authorize_reserve_backpressure"
            if narrowed
            else "billing.authorize_admission_limited",
            extra={
                "request_id": getattr(request.state, "request_id", None),
                "key_subject_fingerprint": hashlib.sha256(subject.encode("utf-8")).hexdigest()[:16],
                "limit": limit,
            },
        )
        raise api_error(
            429,
            "Too many concurrent reserves for this API key" if narrowed else "Too many concurrent requests for this API key",
            ErrorType.RATE_LIMITED,
            headers={"Retry-After": "1"},  # Retry-After stays pinned
        )"""
    assert (
        _authorize_gateway_in_flight_messages_from_source(canonical_src.replace(refusal_block, reformatted_block, 1))
        == expected_messages
    )

    # Unrelated logging of "rate_limited" in authorize_gateway and downstream helpers must pass.
    with_logging = canonical_src.replace(
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        '    logger.debug("rate_limited", extra={"tag": "rate_limited"})\n'
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        1,
    ) + (
        "\n\ndef _unrelated_helper() -> None:\n"
        '    logger.info("rate_limited")\n'
        '    raise api_error(400, "rate_limited", ErrorType.BAD_REQUEST)\n'
    )
    assert _authorize_gateway_in_flight_messages_from_source(with_logging) == expected_messages

    # Changing spend-window 429 messages in _authorize_gateway_sync_impl must pass.
    window_msg_changed = canonical_src.replace(
        "spend_window_limit_error_message(window_decision)",
        '"Custom typed spend window limit"',
        1,
    ).replace(
        "spend_window_limit_error_message(exc.decision)",
        '"Custom legacy spend window limit"',
        1,
    )
    assert _authorize_gateway_in_flight_messages_from_source(window_msg_changed) == expected_messages

    fingerprint_msg = (
        "the in-flight gate's refusal changed; check every message it can now send against "
        "inFlightMessages in fastpath/internal/edge/shadow_full.go, then update this fingerprint"
    )

    extra_variant = canonical_src.replace(
        '            headers={"Retry-After": "1"},\n        )',
        '            headers={"Retry-After": "1"},\n'
        '            extra={"message": "Additional in-flight refusal"} if limit > 2 else None,\n        )',
        1,
    )
    assert extra_variant != canonical_src

    alias_helper_variant = (
        canonical_src
        + "\n\nRL = ErrorType.RATE_LIMITED\n\n"
        + "def _reject_via_alias() -> None:\n"
        + '    raise api_error(429, "Hidden", RL)\n'
    ).replace(
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        "    _reject_via_alias()\n    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        1,
    )

    local_bound_helper_variant = (
        canonical_src
        + "\n\ndef _reject_via_local_binding() -> None:\n"
        + '    raise api_error(429, "Hidden", ErrorType.RATE_LIMITED)\n'
    ).replace(
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        "    reject_fn = _reject_via_local_binding\n"
        "    reject_fn()\n"
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        1,
    )

    nested_helper_variant = canonical_src.replace(
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        "    def _nested_reject() -> None:\n"
        '        raise api_error(429, "Hidden", ErrorType.RATE_LIMITED)\n'
        "    fn = _nested_reject\n"
        "    fn()\n"
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        1,
    )

    second_raise_variant = canonical_src.replace(
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        '    if False:\n        raise api_error(429, "Extra", ErrorType.RATE_LIMITED)\n'
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        1,
    )

    extra_429_helper_variant = (
        canonical_src
        + "\n\ndef _extra_429_helper() -> None:\n"
        + '    raise api_error(429, "Window", ErrorType.KEY_WINDOW_LIMIT_EXCEEDED)\n'
    )

    indirect_alias_variant = (
        canonical_src
        + "\n\nRL = ErrorType.RATE_LIMITED\n\n"
        + "def _indirect_alias_helper() -> None:\n"
        + "    maker = api_error\n"
        + '    raise maker(429, "Hidden", RL)\n'
    )

    bad_variants = [
        ("extra message override", extra_variant, re.escape(fingerprint_msg)),
        ("module-level alias helper", alias_helper_variant, "_reject_via_alias"),
        ("local-bound helper", local_bound_helper_variant, "_reject_via_local_binding"),
        ("nested helper", nested_helper_variant, r"authorize_gateway\._nested_reject"),
        ("second RATE_LIMITED raise in authorize_gateway", second_raise_variant, "Expected exactly one raise api_error"),
        ("429 helper outside spend-window allowlist", extra_429_helper_variant, "_extra_429_helper"),
        ("indirect module-level alias", indirect_alias_variant, "Unexpected RATE_LIMITED reference"),
    ]
    for label, src, pattern in bad_variants:
        with pytest.raises(AssertionError, match=pattern):
            _authorize_gateway_in_flight_messages_from_source(src)
        assert label

    # Even if a caller bypasses the fingerprint, the message literal-set check rejects non-literal/3-arm messages.
    for label, src, pattern in [
        (
            "nested conditional",
            """
async def authorize_gateway():
    if cond:
        raise api_error(429, "A" if narrowed else ("B" if other else "C"), ErrorType.RATE_LIMITED)
""",
            "two string literal arms",
        ),
        (
            "status via variable",
            """
async def authorize_gateway():
    if cond:
        status = 429
        raise api_error(status, "A" if narrowed else "B", ErrorType.RATE_LIMITED)
""",
            "integer literal 429",
        ),
        (
            "message via += variable",
            """
async def authorize_gateway():
    if cond:
        msg = "A" if narrowed else "B"
        msg += "!"
        raise api_error(429, msg, ErrorType.RATE_LIMITED)
""",
            "string literal or a conditional expression",
        ),
        (
            "no enclosing if statement",
            """
async def authorize_gateway():
    raise api_error(429, "A", ErrorType.RATE_LIMITED)
""",
            "has no enclosing if statement",
        ),
    ]:
        with pytest.raises(AssertionError, match=pattern):
            _authorize_gateway_in_flight_messages_from_source(src, expected_fingerprint=None)
        assert label
