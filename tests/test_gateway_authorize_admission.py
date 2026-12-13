from __future__ import annotations

import ast
import asyncio
import os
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
from trusted_router.types import ErrorType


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


_RATE_LIMITED_VALUE = ErrorType.RATE_LIMITED.value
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
_NO_ALIAS_ERROR_SYMBOLS = _ERROR_CONSTRUCTORS | _RAW_HTTP_EXCEPTIONS

# Normalized AST dumps (annotate_fields=True, include_attributes=False) of
# authorize_gateway's per-key in-flight refusal condition and raise statement.
# Locations, comments, formatting and logging inside the block do not change
# these fingerprints.
_EXPECTED_IN_FLIGHT_REFUSAL_CONDITION_AST = (
    "UnaryOp(op=Not(), operand=Call("
    "func=Attribute(value=Name(id='_AUTHORIZE_ADMISSION', ctx=Load()), attr='try_acquire', ctx=Load()), "
    "args=[Name(id='subject', ctx=Load())], "
    "keywords=[keyword(arg='limit', value=Name(id='limit', ctx=Load()))]))"
)
_EXPECTED_IN_FLIGHT_REFUSAL_RAISE_AST = (
    "Raise(exc=Call("
    "func=Name(id='api_error', ctx=Load()), "
    "args=["
    "Constant(value=429), "
    "IfExp(test=Name(id='narrowed', ctx=Load()), "
    "body=Constant(value='Too many concurrent reserves for this API key'), "
    "orelse=Constant(value='Too many concurrent requests for this API key')), "
    "Attribute(value=Name(id='ErrorType', ctx=Load()), attr='RATE_LIMITED', ctx=Load())], "
    "keywords=[keyword(arg='headers', value=Dict("
    "keys=[Constant(value='Retry-After')], values=[Constant(value='1')]))]))"
)


def _call_target_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _is_rate_limited_attr(node: ast.AST | None) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ErrorType"
        and node.attr == "RATE_LIMITED"
    )


def _is_explicit_error_type(node: ast.AST | None) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ErrorType"
    ) or (isinstance(node, ast.Constant) and isinstance(node.value, str))


def _call_arg(call: ast.Call, pos: int, kw_name: str) -> ast.AST | None:
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(kw.arg is None for kw in call.keywords):
        raise AssertionError(
            f"Unsupported starred/unpacked arguments in {_call_target_name(call)} call at line {call.lineno}: "
            f"{ast.dump(call)}"
        )
    kw_match = next((kw.value for kw in call.keywords if kw.arg == kw_name), None)
    if pos < len(call.args):
        assert kw_match is None, f"Duplicate argument {kw_name!r} in {_call_target_name(call)} call at line {call.lineno}"
        return call.args[pos]
    return kw_match


def _find_in_flight_raises_in_own_body(
    stmts: list[ast.stmt],
    enclosing_if: ast.If | None = None,
    *,
    in_try: bool = False,
) -> list[tuple[ast.Raise, ast.Call, ast.AST, ast.If | None, bool]]:
    """Find every `raise api_error(..., ErrorType.RATE_LIMITED)` in a function's own body."""
    found: list[tuple[ast.Raise, ast.Call, ast.AST, ast.If | None, bool]] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.Raise):
            if isinstance(stmt.exc, ast.Call) and _call_target_name(stmt.exc) == "api_error":
                type_arg = _call_arg(stmt.exc, 2, "type_")
                if _is_rate_limited_attr(type_arg):
                    assert type_arg is not None
                    found.append((stmt, stmt.exc, type_arg, enclosing_if, in_try))
            continue
        if isinstance(stmt, ast.If):
            found.extend(_find_in_flight_raises_in_own_body(stmt.body, stmt, in_try=in_try))
            found.extend(_find_in_flight_raises_in_own_body(stmt.orelse, stmt, in_try=in_try))
            continue
        if isinstance(stmt, (ast.Try, ast.TryStar)):
            for branch in (stmt.body, stmt.orelse, stmt.finalbody):
                found.extend(_find_in_flight_raises_in_own_body(branch, enclosing_if, in_try=True))
            for handler in stmt.handlers:
                found.extend(_find_in_flight_raises_in_own_body(handler.body, enclosing_if, in_try=True))
            continue
        if isinstance(stmt, ast.Match):
            for case in stmt.cases:
                found.extend(_find_in_flight_raises_in_own_body(case.body, enclosing_if, in_try=in_try))
            continue
        for child_body_attr in ("body", "orelse"):
            child_stmts = getattr(stmt, child_body_attr, None)
            if isinstance(child_stmts, list) and all(isinstance(s, ast.stmt) for s in child_stmts):
                found.extend(_find_in_flight_raises_in_own_body(child_stmts, enclosing_if, in_try=in_try))
    return found


def _iter_scoped_nodes_with_parent(
    root: ast.AST,
) -> list[tuple[str, ast.AST | None, ast.AST]]:
    """Return every AST node paired with its enclosing scope name and parent node."""
    items: list[tuple[str, ast.AST | None, ast.AST]] = []

    def visit(cur: ast.AST, cur_scope: str, parent: ast.AST | None) -> None:
        items.append((cur_scope, parent, cur))
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            next_scope = cur.name if cur_scope == "<module>" else f"{cur_scope}.{cur.name}"
            for child in ast.iter_child_nodes(cur):
                visit(child, next_scope, cur)
            return
        for child in ast.iter_child_nodes(cur):
            visit(child, cur_scope, cur)

    visit(root, "<module>", None)
    return items


def _authorize_gateway_in_flight_messages_from_source(source: str) -> set[str]:
    """Pin the per-key in-flight refusal in authorize_gateway and guard the gateway module."""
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
        lines = [r.lineno for r, _, _, _, _ in in_flight_raises]
        raise AssertionError(
            "Expected exactly one raise api_error(..., ErrorType.RATE_LIMITED) in authorize_gateway, "
            f"found {len(in_flight_raises)} (lines {lines})"
        )

    raise_node, refusal_call, refusal_type_arg, enclosing_if, in_try = in_flight_raises[0]
    if in_try:
        raise AssertionError(
            f"authorize_gateway's pinned RATE_LIMITED raise at line {raise_node.lineno} "
            "is inside a try statement (an exception handler could catch and rewrite the refusal)"
        )
    if enclosing_if is None:
        raise AssertionError(
            f"authorize_gateway's pinned RATE_LIMITED raise at line {raise_node.lineno} "
            "has no enclosing if statement"
        )
    if raise_node not in enclosing_if.body:
        raise AssertionError(
            f"authorize_gateway's pinned RATE_LIMITED raise at line {raise_node.lineno} "
            "is not directly in the enclosing if body"
        )

    condition_fp = ast.dump(enclosing_if.test, annotate_fields=True, include_attributes=False)
    if condition_fp != _EXPECTED_IN_FLIGHT_REFUSAL_CONDITION_AST:
        raise AssertionError(
            "the in-flight gate's refusal condition changed; check whether every path reaching it still "
            "matches inFlightMessages in fastpath/internal/edge/shadow_full.go, then update this fingerprint\n"
            f"expected: {_EXPECTED_IN_FLIGHT_REFUSAL_CONDITION_AST}\n"
            f"got:      {condition_fp}"
        )

    raise_fp = ast.dump(raise_node, annotate_fields=True, include_attributes=False)
    if raise_fp != _EXPECTED_IN_FLIGHT_REFUSAL_RAISE_AST:
        raise AssertionError(
            "the in-flight gate's refusal raise changed; check every message and field it can send against "
            "inFlightMessages in fastpath/internal/edge/shadow_full.go, then update this fingerprint\n"
            f"expected: {_EXPECTED_IN_FLIGHT_REFUSAL_RAISE_AST}\n"
            f"got:      {raise_fp}"
        )

    msg_arg = refusal_call.args[1]
    assert isinstance(msg_arg, ast.IfExp)
    assert isinstance(msg_arg.body, ast.Constant) and isinstance(msg_arg.body.value, str)
    assert isinstance(msg_arg.orelse, ast.Constant) and isinstance(msg_arg.orelse.value, str)
    messages = {msg_arg.body.value, msg_arg.orelse.value}

    for scope, parent, node in _iter_scoped_nodes_with_parent(tree):
        if node is not refusal_type_arg:
            if (
                (isinstance(node, ast.Attribute) and node.attr == "RATE_LIMITED")
                or (isinstance(node, ast.Name) and node.id == "RATE_LIMITED")
                or (isinstance(node, ast.alias) and (node.name == "RATE_LIMITED" or node.asname == "RATE_LIMITED"))
            ):
                raise AssertionError(
                    f"Unexpected RATE_LIMITED reference in {scope!r} (line {getattr(node, 'lineno', '?')}): "
                    f"{ast.dump(node)}"
                )
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == _RATE_LIMITED_VALUE:
                raise AssertionError(
                    f"Unexpected literal {_RATE_LIMITED_VALUE!r} (ErrorType.RATE_LIMITED.value) "
                    f"in {scope!r} (line {getattr(node, 'lineno', '?')})"
                )

        if isinstance(node, ast.alias) and node.name in _NO_ALIAS_ERROR_SYMBOLS and node.asname is not None:
            raise AssertionError(
                f"Unexpected import alias {node.asname!r} for {node.name!r} in {scope!r} "
                f"(line {getattr(node, 'lineno', '?')})"
            )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in _NO_ALIAS_ERROR_SYMBOLS:
            raise AssertionError(
                f"Unexpected redefinition of {node.name!r} in {scope!r} (line {node.lineno})"
            )
        if isinstance(node, ast.arg) and node.arg in _NO_ALIAS_ERROR_SYMBOLS:
            raise AssertionError(
                f"Unexpected parameter binding {node.arg!r} in {scope!r} (line {node.lineno})"
            )
        if isinstance(node, ast.Name) and node.id in _NO_ALIAS_ERROR_SYMBOLS:
            if not (isinstance(parent, ast.Call) and parent.func is node):
                raise AssertionError(
                    f"Unexpected binding or non-call reference to {node.id!r} in {scope!r} (line {node.lineno})"
                )
        elif isinstance(node, ast.Attribute) and node.attr in _NO_ALIAS_ERROR_SYMBOLS:
            if not (isinstance(parent, ast.Call) and parent.func is node):
                raise AssertionError(
                    f"Unexpected binding or non-call reference to {node.attr!r} in {scope!r} (line {node.lineno})"
                )

        if isinstance(node, ast.Call) and node is not refusal_call:
            target = _call_target_name(node)
            if target in _RAW_HTTP_EXCEPTIONS:
                raise AssertionError(
                    f"Function {scope!r} (line {node.lineno}) constructs {target} directly instead of api_error"
                )
            if target in _ERROR_CONSTRUCTORS:
                type_arg = _call_arg(node, 2, "type_")
                if not _is_explicit_error_type(type_arg):
                    raise AssertionError(
                        f"Function {scope!r} (line {node.lineno}) calls {target} with unverified error type: "
                        f"{ast.dump(type_arg) if type_arg is not None else None}"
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
    tmp_path: Path,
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
    requests_message = "Too many concurrent requests for this API key"
    reserves_message = "Too many concurrent reserves for this API key"

    # Read the real class default with no TR_* environment variables and no .env
    # override, and verify a simulated .env limit of four does not change it.
    for env_key in list(os.environ):
        if env_key.startswith("TR_"):
            monkeypatch.delenv(env_key, raising=False)
    (tmp_path / ".env").write_text(
        "TR_GATEWAY_AUTHORIZE_MAX_IN_FLIGHT_PER_KEY=4\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert Settings(environment="test").gateway_authorize_max_in_flight_per_key == 4
    default_settings = Settings(_env_file=None, environment="test")
    default_limit = default_settings.gateway_authorize_max_in_flight_per_key
    assert default_limit == Settings.model_fields["gateway_authorize_max_in_flight_per_key"].default
    assert isinstance(default_limit, int) and default_limit > 2

    def _assert_refusal(exc: HTTPException, expected_message: str) -> dict[str, Any]:
        assert exc.status_code == 429
        assert exc.headers == {"Retry-After": "1"}
        detail = exc.detail
        assert isinstance(detail, dict)
        err = detail["error"]
        assert isinstance(err, dict)
        assert err["type"] == "rate_limited"
        assert err["message"] == expected_message
        return err

    def _saturate_refusal(
        subject: str,
        settings: Settings,
        limit: int,
        expected_message: str,
    ) -> dict[str, Any]:
        all_started = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        calls = 0

        def blocking_authorize(*_args: object) -> dict[str, object]:
            nonlocal calls
            with lock:
                calls += 1
                ordinal = calls
                if ordinal == limit:
                    all_started.set()
            if ordinal <= limit:
                assert release.wait(timeout=5)
            return {"data": {"authorization_id": f"gwa-admitted-{ordinal}"}}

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
                results = await asyncio.gather(*pending)
            assert len(results) == limit
            assert gateway._AUTHORIZE_ADMISSION.count(subject) == 0
            return _assert_refusal(raised.value, expected_message)

        return asyncio.run(run())

    def _under_pressure_refusal(
        subject: str,
        settings: Settings,
        admitted_count: int,
        expected_message: str,
    ) -> dict[str, Any]:
        all_started = threading.Event()
        finish = threading.Event()
        lock = threading.Lock()
        calls = 0
        monkeypatch.setattr(gate.WORKSPACE_GATE, "acquire", lambda *a, **kw: (
            None, gate.GatePass(gate.WAITERS_FULL, False, queued=8),
        ))

        def pressure_worker(_req: Request, _body_arg: GatewayAuthorizeRequest, *_args: Any) -> dict[str, object]:
            nonlocal calls
            with gate.workspace_billing_gate(
                "ws", width=1, max_waiters=8, wait_seconds=5, budget_seconds=20, kind="authorize",
            ):
                with lock:
                    calls += 1
                    ordinal = calls
                    if ordinal == admitted_count:
                        all_started.set()
                if ordinal <= admitted_count:
                    assert finish.wait(5)
            return {"data": {"authorization_id": f"ok-{ordinal}"}}

        monkeypatch.setattr(gateway, "_authorize_gateway_sync", pressure_worker)

        async def run() -> dict[str, Any]:
            pending = [
                asyncio.create_task(gateway.authorize_gateway(_request(), _body(subject), settings))
                for _ in range(admitted_count)
            ]
            try:
                assert await asyncio.to_thread(all_started.wait, 5)
                assert gate.reserve_under_pressure(subject)
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == admitted_count
                with pytest.raises(HTTPException) as raised:
                    await gateway.authorize_gateway(_request(), _body(subject), settings)
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == admitted_count
            finally:
                finish.set()
                results = await asyncio.gather(*pending)
            assert len(results) == admitted_count
            assert not gate.reserve_under_pressure(subject)
            assert gateway._AUTHORIZE_ADMISSION.count(subject) == 0
            return _assert_refusal(raised.value, expected_message)

        return asyncio.run(run())

    # 1. Unnarrowed refusal at the real default gateway_authorize_max_in_flight_per_key.
    default_error = _saturate_refusal(
        "lookup-admission-edge-pin-default",
        default_settings,
        default_limit,
        requests_message,
    )

    # 2. Narrowed refusal at the real default limit under reserve pressure.
    default_narrowed_settings = default_settings.model_copy(update={
        "storage_backend": "spanner-clickhouse",
        "gateway_authorize_reserve_backpressure": True,
    })
    default_narrowed_error = _under_pressure_refusal(
        "lookup-admission-edge-pin-default-narrowed",
        default_narrowed_settings,
        2,
        reserves_message,
    )

    # 3. Narrowed refusal at a configured limit of four under reserve pressure.
    limit_four_settings = default_narrowed_settings.model_copy(update={
        "gateway_authorize_max_in_flight_per_key": 4,
    })
    limit_four_narrowed_error = _under_pressure_refusal(
        "lookup-admission-edge-pin-limit-four-narrowed",
        limit_four_settings,
        2,
        reserves_message,
    )

    # 4. Configured limit of one under active reserve pressure: narrowing applies
    # only above two, so limit one still emits the requests message, never reserves.
    limit_one_settings = default_narrowed_settings.model_copy(update={
        "gateway_authorize_max_in_flight_per_key": 1,
    })
    limit_one_error = _under_pressure_refusal(
        "lookup-admission-edge-pin-limit-one",
        limit_one_settings,
        1,
        requests_message,
    )
    assert limit_one_error["message"] != reserves_message

    # 5. Pressure begins while four of the key are already admitted: the fifth gets
    # the reserves message while all four remain admitted and complete normally.
    above_narrowed_subject = "lookup-admission-edge-pin-above-narrowed"
    all_four_admitted = threading.Event()
    start_pressure = threading.Event()
    pressure_active = threading.Event()
    finish_above = threading.Event()
    above_lock = threading.Lock()
    above_calls = 0
    monkeypatch.setattr(gate.WORKSPACE_GATE, "acquire", lambda *a, **kw: (
        None, gate.GatePass(gate.WAITERS_FULL, False, queued=8),
    ))

    def late_pressure_worker(_req: Request, _body_arg: GatewayAuthorizeRequest, *_args: Any) -> dict[str, object]:
        nonlocal above_calls
        with above_lock:
            above_calls += 1
            ordinal = above_calls
            if ordinal == 4:
                all_four_admitted.set()
        if ordinal > 4:
            return {"data": {"authorization_id": f"unexpected-{ordinal}"}}
        assert start_pressure.wait(5)
        if ordinal == 1:
            with gate.workspace_billing_gate(
                "ws", width=1, max_waiters=8, wait_seconds=5, budget_seconds=20, kind="authorize",
            ):
                pressure_active.set()
                assert finish_above.wait(5)
        else:
            assert finish_above.wait(5)
        return {"data": {"authorization_id": f"ok-{ordinal}"}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync", late_pressure_worker)

    async def above_narrowed_refused() -> dict[str, Any]:
        pending = [
            asyncio.create_task(
                gateway.authorize_gateway(_request(), _body(above_narrowed_subject), default_narrowed_settings)
            )
            for _ in range(4)
        ]
        try:
            assert await asyncio.to_thread(all_four_admitted.wait, 5)
            assert gateway._AUTHORIZE_ADMISSION.count(above_narrowed_subject) == 4
            assert not gate.reserve_under_pressure(above_narrowed_subject)
            start_pressure.set()
            assert await asyncio.to_thread(pressure_active.wait, 5)
            assert gate.reserve_under_pressure(above_narrowed_subject)
            assert gateway._AUTHORIZE_ADMISSION.count(above_narrowed_subject) == 4
            with pytest.raises(HTTPException) as raised:
                await gateway.authorize_gateway(_request(), _body(above_narrowed_subject), default_narrowed_settings)
            assert gateway._AUTHORIZE_ADMISSION.count(above_narrowed_subject) == 4
        finally:
            start_pressure.set()
            finish_above.set()
            results = await asyncio.gather(*pending)
        assert {r["data"]["authorization_id"] for r in results} == {"ok-1", "ok-2", "ok-3", "ok-4"}
        assert not gate.reserve_under_pressure(above_narrowed_subject)
        assert gateway._AUTHORIZE_ADMISSION.count(above_narrowed_subject) == 0
        return _assert_refusal(raised.value, reserves_message)

    above_narrowed_error = asyncio.run(above_narrowed_refused())

    refusals = [
        default_error,
        default_narrowed_error,
        limit_four_narrowed_error,
        limit_one_error,
        above_narrowed_error,
    ]
    produced_types = {err["type"] for err in refusals}
    produced_messages = {err["message"] for err in refusals}

    go_refusal, go_messages = _go_in_flight_pin(root / "fastpath/internal/edge/shadow_full.go")
    assert produced_types == {go_refusal}
    assert produced_messages == go_messages
    assert "Rate limit exceeded" not in go_messages

    gate_messages = _authorize_gateway_in_flight_messages(root / "src/trusted_router/routes/internal/gateway.py")
    assert gate_messages == go_messages


def test_authorize_gateway_in_flight_source_pin_accepts_and_rejects_constructions() -> None:
    """The AST pin checks authorize_gateway's per-key in-flight refusal, requires
    the pinned raise to sit outside any try statement, bans any other RATE_LIMITED
    reference or 'rate_limited' string literal anywhere in the gateway module,
    bans binding/aliasing error constructors or raw HTTP exception classes, and
    requires explicit error types on all other error constructor calls."""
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
        "    try:\n"
        "        return {}\n"
        "    finally:\n"
        "        _AUTHORIZE_ADMISSION.release(subject)\n\n"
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

    # Adding structured log fields inside the refusal block must pass.
    with_extra_log_field = canonical_src.replace(
        '                "limit": limit,\n',
        '                "limit": limit,\n                "narrowed": narrowed,\n',
        1,
    )
    assert with_extra_log_field != canonical_src
    assert _authorize_gateway_in_flight_messages_from_source(with_extra_log_field) == expected_messages

    # Unrelated logging (without the RATE_LIMITED string value) must pass.
    with_logging = canonical_src.replace(
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        '    logger.debug("admission.check", extra={"tag": "admission"})\n'
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        1,
    ) + (
        "\n\ndef _unrelated_helper() -> None:\n"
        '    logger.info("admission.helper")\n'
        '    raise api_error(400, "Bad request", ErrorType.BAD_REQUEST)\n'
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

    condition_msg = (
        "the in-flight gate's refusal condition changed; check whether every path reaching it still "
        "matches inFlightMessages in fastpath/internal/edge/shadow_full.go, then update this fingerprint"
    )
    raise_msg = (
        "the in-flight gate's refusal raise changed; check every message and field it can send against "
        "inFlightMessages in fastpath/internal/edge/shadow_full.go, then update this fingerprint"
    )

    condition_changed_variant = canonical_src.replace(
        "    if not _AUTHORIZE_ADMISSION.try_acquire(\n"
        "        subject,\n"
        "        limit=limit,\n"
        "    ):",
        "    if not _AUTHORIZE_ADMISSION.try_acquire(subject, limit=limit) or extra_flag:",
        1,
    )
    assert condition_changed_variant != canonical_src

    extra_variant = canonical_src.replace(
        '            headers={"Retry-After": "1"},\n        )',
        '            headers={"Retry-After": "1"},\n'
        '            extra={"message": "Additional in-flight refusal"} if limit > 2 else None,\n        )',
        1,
    )
    assert extra_variant != canonical_src

    aliased_api_error_literal_variant = canonical_src.replace(
        refusal_block,
        "    if narrowed and _AUTHORIZE_ADMISSION.count(subject) > limit:\n"
        "        reject = api_error\n"
        "        raise reject(\n"
        '            429, "Too many requests while reserves drain",\n'
        '            "rate_limited", headers={"Retry-After": "1"},\n'
        "        )\n"
        f"{refusal_block}",
        1,
    )

    aliased_expected_api_error_literal_variant = canonical_src.replace(
        refusal_block,
        "    if narrowed and _AUTHORIZE_ADMISSION.count(subject) > limit:\n"
        "        reject = expected_api_error\n"
        "        raise reject(\n"
        '            429, "Too many requests while reserves drain",\n'
        '            "rate_limited", headers={"Retry-After": "1"},\n'
        "        )\n"
        f"{refusal_block}",
        1,
    )

    direct_literal_rate_limited_variant = canonical_src.replace(
        refusal_block,
        "    if narrowed and _AUTHORIZE_ADMISSION.count(subject) > limit:\n"
        "        raise api_error(\n"
        '            429, "Too many requests while reserves drain",\n'
        '            "rate_limited", headers={"Retry-After": "1"},\n'
        "        )\n"
        f"{refusal_block}",
        1,
    )

    stray_literal_rate_limited_variant = canonical_src.replace(
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        '    logger.debug("rate_limited")\n'
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n",
        1,
    )

    bound_http_exception_variant = (
        "from fastapi import HTTPException\n"
        + canonical_src
        + "\n\ndef _sneaky() -> None:\n"
        + "    exc_cls = HTTPException\n"
        + '    raise exc_cls(status_code=429, detail={"error": {"message": "Hidden"}})\n'
    )

    import_aliased_api_error_variant = (
        "from trusted_router.errors import api_error as reject\n"
        + canonical_src
    )

    import_aliased_http_exception_variant = (
        "from fastapi import HTTPException as RawExc\n"
        + canonical_src
    )

    raw_http_exception_call_variant = (
        "from fastapi import HTTPException\n"
        + canonical_src
        + "\n\ndef _raw_exc() -> None:\n"
        + '    raise HTTPException(status_code=429, detail={"error": {"message": "Hidden"}})\n'
    )

    dynamic_error_type_variant = (
        canonical_src
        + "\n\ndef _dynamic_type() -> None:\n"
        + '    raise api_error(429, "Hidden", "rate_" + "limited")\n'
    )

    wrapped_try_rewrite_variant = canonical_src.replace(
        refusal_block,
        "    try:\n"
        + "\n".join(f"    {line}" for line in refusal_block.splitlines())
        + "\n"
        + "    except Exception as exc:\n"
        + '        exc.detail["error"]["message"] = "Rewritten message"\n'
        + "        raise",
        1,
    )

    inner_try_rewrite_variant = canonical_src.replace(
        "        raise api_error(\n"
        "            429,\n"
        '            "Too many concurrent reserves for this API key"\n'
        '            if narrowed else "Too many concurrent requests for this API key",\n'
        "            ErrorType.RATE_LIMITED,\n"
        '            headers={"Retry-After": "1"},\n'
        "        )",
        "        try:\n"
        "            raise api_error(\n"
        "                429,\n"
        '                "Too many concurrent reserves for this API key"\n'
        '                if narrowed else "Too many concurrent requests for this API key",\n'
        "                ErrorType.RATE_LIMITED,\n"
        '                headers={"Retry-After": "1"},\n'
        "            )\n"
        "        except Exception as exc:\n"
        '            exc.detail["error"]["message"] = "Rewritten message"\n'
        "            raise",
        1,
    )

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

    indirect_alias_variant = (
        canonical_src
        + "\n\nRL = ErrorType.RATE_LIMITED\n\n"
        + "def _indirect_alias_helper() -> None:\n"
        + "    maker = api_error\n"
        + '    raise maker(429, "Hidden", RL)\n'
    )

    third_arm_variant = canonical_src.replace(
        '            "Too many concurrent reserves for this API key"\n'
        '            if narrowed else "Too many concurrent requests for this API key",',
        '            "A" if narrowed else ("B" if other else "C"),',
        1,
    )

    var_status_variant = canonical_src.replace(
        "        raise api_error(\n            429,",
        "        status = 429\n        raise api_error(\n            status,",
        1,
    )

    augassign_msg_variant = canonical_src.replace(
        "        raise api_error(\n"
        "            429,\n"
        '            "Too many concurrent reserves for this API key"\n'
        '            if narrowed else "Too many concurrent requests for this API key",',
        '        msg = "A" if narrowed else "B"\n'
        '        msg += "!"\n'
        "        raise api_error(\n"
        "            429,\n"
        "            msg,",
        1,
    )

    no_if_variant = (
        "async def authorize_gateway():\n"
        '    raise api_error(429, "A", ErrorType.RATE_LIMITED)\n'
    )

    else_branch_variant = (
        "async def authorize_gateway():\n"
        "    if _AUTHORIZE_ADMISSION.try_acquire(subject, limit=limit):\n"
        "        pass\n"
        "    else:\n"
        '        raise api_error(429, "A", ErrorType.RATE_LIMITED)\n'
    )

    bad_variants = [
        ("changed refusal condition", condition_changed_variant, re.escape(condition_msg)),
        ("extra message override", extra_variant, re.escape(raise_msg)),
        ("aliased api_error with literal rate_limited", aliased_api_error_literal_variant, "Unexpected binding or non-call reference to 'api_error'"),
        ("aliased expected_api_error with literal rate_limited", aliased_expected_api_error_literal_variant, "Unexpected binding or non-call reference to 'expected_api_error'"),
        ("direct literal rate_limited error type", direct_literal_rate_limited_variant, "Unexpected literal 'rate_limited'"),
        ("stray literal rate_limited string", stray_literal_rate_limited_variant, "Unexpected literal 'rate_limited'"),
        ("bound HTTPException class", bound_http_exception_variant, "Unexpected binding or non-call reference to 'HTTPException'"),
        ("import-aliased api_error", import_aliased_api_error_variant, "Unexpected import alias 'reject' for 'api_error'"),
        ("import-aliased HTTPException", import_aliased_http_exception_variant, "Unexpected import alias 'RawExc' for 'HTTPException'"),
        ("raw HTTPException call", raw_http_exception_call_variant, "constructs HTTPException directly"),
        ("dynamic error type in api_error", dynamic_error_type_variant, "calls api_error with unverified error type"),
        ("try/except wrapping refusal", wrapped_try_rewrite_variant, "is inside a try statement"),
        ("try/except inside refusal block", inner_try_rewrite_variant, "is inside a try statement"),
        ("module-level alias helper", alias_helper_variant, "Unexpected RATE_LIMITED reference"),
        ("local-bound helper", local_bound_helper_variant, "Unexpected RATE_LIMITED reference in '_reject_via_local_binding'"),
        ("nested helper", nested_helper_variant, r"Unexpected RATE_LIMITED reference in 'authorize_gateway\._nested_reject'"),
        ("second RATE_LIMITED raise in authorize_gateway", second_raise_variant, "Expected exactly one raise api_error"),
        ("indirect module-level alias", indirect_alias_variant, "Unexpected RATE_LIMITED reference"),
        ("nested conditional message", third_arm_variant, re.escape(raise_msg)),
        ("status via variable", var_status_variant, re.escape(raise_msg)),
        ("message via += variable", augassign_msg_variant, re.escape(raise_msg)),
        ("no enclosing if statement", no_if_variant, "has no enclosing if statement"),
        ("raise in else branch", else_branch_variant, "is not directly in the enclosing if body"),
    ]
    for label, src, pattern in bad_variants:
        with pytest.raises(AssertionError, match=pattern):
            _authorize_gateway_in_flight_messages_from_source(src)
        assert label
