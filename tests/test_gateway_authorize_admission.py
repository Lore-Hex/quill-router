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


def _extract_str_literals(
    node: ast.AST,
    assignments: dict[str, list[ast.AST]],
    seen: frozenset[str] = frozenset(),
) -> set[str]:
    """Return every exact string literal an expression can evaluate to."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _extract_str_literals(node.body, assignments, seen) | _extract_str_literals(
            node.orelse, assignments, seen
        )
    if isinstance(node, ast.Name) and node.id not in seen:
        values = assignments.get(node.id)
        if values:
            out: set[str] = set()
            next_seen = seen | {node.id}
            for value in values:
                out |= _extract_str_literals(value, assignments, next_seen)
            return out
    raise AssertionError(f"Cannot resolve gate 429 message expression to string literals: {ast.dump(node)}")


def _authorize_gateway_429_messages(gateway_path: Path) -> set[str]:
    """Return every 429 api_error message literal reachable in authorize_gateway."""
    tree = ast.parse(gateway_path.read_text(encoding="utf-8"))
    func = next(
        (n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "authorize_gateway"),
        None,
    )
    assert func is not None, "authorize_gateway not found in gateway.py"

    assignments: dict[str, list[ast.AST]] = {}
    for scope in (tree.body, ast.walk(func)):
        for stmt in scope:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        assignments.setdefault(target.id, []).append(stmt.value)
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                assignments.setdefault(stmt.target.id, []).append(stmt.value)

    messages: set[str] = set()
    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        is_api_error = (isinstance(node.func, ast.Name) and node.func.id == "api_error") or (
            isinstance(node.func, ast.Attribute) and node.func.attr == "api_error"
        )
        if not is_api_error:
            continue
        status_arg = node.args[0] if node.args else next(
            (kw.value for kw in node.keywords if kw.arg == "status_code"), None
        )
        if not (isinstance(status_arg, ast.Constant) and status_arg.value == 429):
            continue
        msg_arg = node.args[1] if len(node.args) > 1 else next(
            (kw.value for kw in node.keywords if kw.arg == "message"), None
        )
        assert msg_arg is not None, f"429 api_error call without message: {ast.dump(node)}"
        messages |= _extract_str_literals(msg_arg, assignments)
    assert messages, "No 429 api_error messages found in authorize_gateway"
    return messages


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

    gate_messages = _authorize_gateway_429_messages(root / "src/trusted_router/routes/internal/gateway.py")
    go_refusal, go_messages = _go_in_flight_pin(root / "fastpath/internal/edge/shadow_full.go")

    assert go_refusal == normal_error["type"]
    assert produced_messages == gate_messages
    assert go_messages == gate_messages
    assert "Rate limit exceeded" not in go_messages
