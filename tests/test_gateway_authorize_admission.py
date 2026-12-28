from __future__ import annotations

import ast
import asyncio
import os
import re
import textwrap
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from tests.patience import HANG, HOLD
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
        assert release.wait(timeout=HOLD)
        return {"data": {"authorization_id": "gwa-admitted"}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync", blocking_authorize)
    settings = Settings(
        environment="test",
        gateway_authorize_max_in_flight_per_key=1,
    )

    async def scenario() -> None:
        first = asyncio.create_task(gateway.authorize_gateway(_request(), _body(subject), settings))
        assert await asyncio.to_thread(started.wait, HANG)

        with pytest.raises(HTTPException) as raised:
            await gateway.authorize_gateway(_request(), _body(subject), settings)
        assert raised.value.status_code == 429
        assert raised.value.headers == {"Retry-After": "1"}
        assert raised.value.detail["error"]["type"] == "rate_limited"
        assert raised.value.detail["error"]["message"] == (
            "Too many concurrent requests for this API key"
        )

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
                    assert finish.wait(HOLD)
        return {"data": {"authorization_id": "ok"}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync", worker)

    async def call(key: str) -> dict:
        return await gateway.authorize_gateway(_request(), _body(key), settings)

    async def scenario() -> None:
        pending = [asyncio.create_task(call(subject)) for _ in range(2)]
        try:
            assert await asyncio.to_thread(both_started.wait, HANG)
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


_IN_FLIGHT_GATE_CHANGED_MESSAGE = (
    "the in-flight gate changed; check every refusal it can now send against "
    "inFlightMessages in fastpath/internal/edge/shadow_full.go, then update "
    "the canonical snippet in this test"
)

_AUTHORIZE_ADMISSION_USE_CHANGED_MESSAGE = (
    "a new use of the per-key in-flight counter in gateway.py; any refusal "
    "based on it must be checked against inFlightMessages in "
    "fastpath/internal/edge/shadow_full.go, then this list updated"
)

_EXPECTED_AUTHORIZE_ADMISSION_USES = sorted([
    ("<module>", "assign"),
    ("authorize_gateway", "try_acquire"),
    ("authorize_gateway", "release"),
])

_CANONICAL_IN_FLIGHT_GATE = """
if not _AUTHORIZE_ADMISSION.try_acquire(subject, limit=limit):
    raise api_error(
        429,
        "Too many concurrent reserves for this API key"
        if narrowed else "Too many concurrent requests for this API key",
        ErrorType.RATE_LIMITED,
        headers={"Retry-After": "1"},
    )
"""


def _calls_authorize_admission_try_acquire(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Call)
        and isinstance(child.func, ast.Attribute)
        and isinstance(child.func.value, ast.Name)
        and child.func.value.id == "_AUTHORIZE_ADMISSION"
        and child.func.attr == "try_acquire"
        for child in ast.walk(node)
    )


def _is_logger_call_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute)
        and isinstance(stmt.value.func.value, ast.Name)
        and stmt.value.func.value.id == "logger"
    )


def _authorize_admission_uses(tree: ast.Module) -> list[tuple[str, str]]:
    uses: list[tuple[str, str]] = []

    def walk(node: ast.AST, parent: ast.AST | None, grandparent: ast.AST | None, scope: str) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            module_parts = (
                node.module.split(".") if isinstance(node, ast.ImportFrom) and node.module else []
            )
            if "_AUTHORIZE_ADMISSION" in module_parts or any(
                "_AUTHORIZE_ADMISSION" in alias.name.split(".") or alias.asname == "_AUTHORIZE_ADMISSION"
                for alias in node.names
            ):
                uses.append((scope, "import"))
            return
        if isinstance(node, ast.Attribute) and node.attr == "_AUTHORIZE_ADMISSION":
            uses.append((scope, "attribute"))
        elif isinstance(node, ast.Name) and node.id == "_AUTHORIZE_ADMISSION":
            if (
                isinstance(parent, ast.Attribute) and parent.value is node
                and isinstance(parent.ctx, ast.Load)
                and isinstance(grandparent, ast.Call) and grandparent.func is parent
            ):
                kind = parent.attr
            elif (
                grandparent is tree
                and isinstance(node.ctx, ast.Store)
                and (
                    (isinstance(parent, ast.Assign) and len(parent.targets) == 1 and parent.targets[0] is node)
                    or (isinstance(parent, ast.AnnAssign) and parent.target is node)
                )
                and isinstance(parent.value, ast.Call)
                and isinstance(parent.value.func, ast.Name)
                and parent.value.func.id == "KeyedConcurrencyAdmission"
            ):
                kind = "assign"
            else:
                kind = "other"
            uses.append((scope, kind))
            return
        next_scope = (
            node.name
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            else scope
        )
        for child in ast.iter_child_nodes(node):
            walk(child, node, parent, next_scope)

    walk(tree, None, None, "<module>")
    return sorted(uses)


def _authorize_gateway_in_flight_messages_from_source(source: str) -> set[str]:
    """Pin the top-level per-key in-flight gate and every _AUTHORIZE_ADMISSION use."""
    tree = ast.parse(source)
    func = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
            and node.name == "authorize_gateway"
        ),
        None,
    )
    assert func is not None, "authorize_gateway not found in gateway.py"

    gates = [
        stmt
        for stmt in func.body
        if isinstance(stmt, ast.If) and _calls_authorize_admission_try_acquire(stmt.test)
    ]
    if len(gates) != 1:
        raise AssertionError(
            f"{_IN_FLIGHT_GATE_CHANGED_MESSAGE} "
            f"(expected 1 top-level in-flight gate in authorize_gateway, found {len(gates)})"
        )
    gate_if = gates[0]
    normalized_gate = ast.If(
        test=gate_if.test,
        body=[stmt for stmt in gate_if.body if not _is_logger_call_stmt(stmt)],
        orelse=gate_if.orelse,
    )

    canonical_tree = ast.parse(_CANONICAL_IN_FLIGHT_GATE)
    assert len(canonical_tree.body) == 1 and isinstance(canonical_tree.body[0], ast.If)
    expected_gate = ast.dump(canonical_tree.body[0], include_attributes=False)
    actual_gate = ast.dump(normalized_gate, include_attributes=False)
    if actual_gate != expected_gate:
        raise AssertionError(
            f"{_IN_FLIGHT_GATE_CHANGED_MESSAGE}\n"
            f"expected gate: {expected_gate}\n"
            f"got gate:      {actual_gate}"
        )

    uses = _authorize_admission_uses(tree)
    if uses != _EXPECTED_AUTHORIZE_ADMISSION_USES:
        raise AssertionError(
            f"{_AUTHORIZE_ADMISSION_USE_CHANGED_MESSAGE}\n"
            f"expected uses: {_EXPECTED_AUTHORIZE_ADMISSION_USES}\n"
            f"got uses:      {uses}"
        )

    assert len(normalized_gate.body) == 1
    raise_stmt = normalized_gate.body[0]
    assert isinstance(raise_stmt, ast.Raise)
    refusal_call = raise_stmt.exc
    assert isinstance(refusal_call, ast.Call)
    msg_arg = refusal_call.args[1]
    assert isinstance(msg_arg, ast.IfExp)
    assert isinstance(msg_arg.body, ast.Constant) and isinstance(msg_arg.body.value, str)
    assert isinstance(msg_arg.orelse, ast.Constant) and isinstance(msg_arg.orelse.value, str)
    return {msg_arg.body.value, msg_arg.orelse.value}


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
    messages must stay exact and distinct.

    The source pin here covers the top-level in-flight gate statement in
    authorize_gateway and every reference to _AUTHORIZE_ADMISSION in
    gateway.py, not unrelated refusals elsewhere, which other comparisons cover.
    Dynamic lookups (globals()) and logic inside other modules are out of scope."""
    root = Path(__file__).resolve().parents[1]
    requests_message = "Too many concurrent requests for this API key"
    reserves_message = "Too many concurrent reserves for this API key"

    # Read the real class default with no TR_* environment variables and no .env
    # override, and verify a simulated .env limit of four does not change it.
    for env_key in list(os.environ):
        if env_key.upper().startswith("TR_"):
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
    ) -> list[dict[str, Any]]:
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
                assert release.wait(timeout=HOLD)
            return {"data": {"authorization_id": f"gwa-admitted-{ordinal}"}}

        monkeypatch.setattr(gateway, "_authorize_gateway_sync", blocking_authorize)

        async def run() -> list[dict[str, Any]]:
            pending = [
                asyncio.create_task(gateway.authorize_gateway(_request(), _body(subject), settings))
                for _ in range(limit)
            ]
            try:
                assert await asyncio.to_thread(all_started.wait, HANG)
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == limit
                with pytest.raises(HTTPException) as raised:
                    await gateway.authorize_gateway(_request(), _body(subject), settings)
                with pytest.raises(HTTPException) as stream_raised:
                    await gateway.authorize_gateway(
                        _request(), _body(subject).model_copy(update={"stream": True}), settings
                    )
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == limit
            finally:
                release.set()
                await asyncio.gather(*pending)
            assert gateway._AUTHORIZE_ADMISSION.count(subject) == 0
            return [
                _assert_refusal(raised.value, expected_message),
                _assert_refusal(stream_raised.value, expected_message),
            ]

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
                    assert finish.wait(HOLD)
            return {"data": {"authorization_id": f"ok-{ordinal}"}}

        monkeypatch.setattr(gateway, "_authorize_gateway_sync", pressure_worker)

        async def run() -> dict[str, Any]:
            pending = [
                asyncio.create_task(gateway.authorize_gateway(_request(), _body(subject), settings))
                for _ in range(admitted_count)
            ]
            try:
                assert await asyncio.to_thread(all_started.wait, HANG)
                assert gate.reserve_under_pressure(subject)
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == admitted_count
                with pytest.raises(HTTPException) as raised:
                    await gateway.authorize_gateway(_request(), _body(subject), settings)
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == admitted_count
            finally:
                finish.set()
                await asyncio.gather(*pending)
            assert not gate.reserve_under_pressure(subject)
            assert gateway._AUTHORIZE_ADMISSION.count(subject) == 0
            return _assert_refusal(raised.value, expected_message)

        return asyncio.run(run())

    def _late_pressure_refusal(
        subject: str,
        settings: Settings,
        expected_message: str,
    ) -> dict[str, Any]:
        all_four_admitted = threading.Event()
        start_pressure = threading.Event()
        pressure_active = threading.Event()
        finish_above = threading.Event()
        above_lock = threading.Lock()
        above_calls = 0
        monkeypatch.setattr(gate.WORKSPACE_GATE, "acquire", lambda *a, **kw: (
            None, gate.GatePass(gate.WAITERS_FULL, False, queued=8),
        ))

        def late_pressure_worker(
            _req: Request, _body_arg: GatewayAuthorizeRequest, *_args: Any
        ) -> dict[str, object]:
            nonlocal above_calls
            with above_lock:
                above_calls += 1
                ordinal = above_calls
                if ordinal == 4:
                    all_four_admitted.set()
            if ordinal > 4:
                return {"data": {"authorization_id": f"unexpected-{ordinal}"}}
            assert start_pressure.wait(HOLD)
            if ordinal == 1:
                with gate.workspace_billing_gate(
                    "ws", width=1, max_waiters=8, wait_seconds=5, budget_seconds=20, kind="authorize",
                ):
                    pressure_active.set()
                    assert finish_above.wait(HOLD)
            else:
                assert finish_above.wait(HOLD)
            return {"data": {"authorization_id": f"ok-{ordinal}"}}

        monkeypatch.setattr(gateway, "_authorize_gateway_sync", late_pressure_worker)

        async def run() -> dict[str, Any]:
            pending = [
                asyncio.create_task(gateway.authorize_gateway(_request(), _body(subject), settings))
                for _ in range(4)
            ]
            try:
                assert await asyncio.to_thread(all_four_admitted.wait, HANG)
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == 4
                assert not gate.reserve_under_pressure(subject)
                start_pressure.set()
                assert await asyncio.to_thread(pressure_active.wait, HANG)
                assert gate.reserve_under_pressure(subject)
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == 4
                with pytest.raises(HTTPException) as raised:
                    await gateway.authorize_gateway(_request(), _body(subject), settings)
                assert gateway._AUTHORIZE_ADMISSION.count(subject) == 4
            finally:
                start_pressure.set()
                finish_above.set()
                results = await asyncio.gather(*pending)
            assert {r["data"]["authorization_id"] for r in results} == {"ok-1", "ok-2", "ok-3", "ok-4"}
            assert not gate.reserve_under_pressure(subject)
            assert gateway._AUTHORIZE_ADMISSION.count(subject) == 0
            return _assert_refusal(raised.value, expected_message)

        return asyncio.run(run())

    default_narrowed_settings = default_settings.model_copy(update={
        "storage_backend": "spanner-clickhouse",
        "gateway_authorize_reserve_backpressure": True,
    })
    limit_four_settings = default_narrowed_settings.model_copy(update={"gateway_authorize_max_in_flight_per_key": 4})
    limit_one_settings = default_narrowed_settings.model_copy(update={"gateway_authorize_max_in_flight_per_key": 1})

    refusals = [
        # 1. Unnarrowed refusals at the real default limit (default and streaming).
        *_saturate_refusal("lookup-admission-edge-pin-default", default_settings, default_limit, requests_message),
        # 2. Narrowed refusal at the real default limit under reserve pressure.
        _under_pressure_refusal("lookup-admission-edge-pin-default-narrowed", default_narrowed_settings, 2, reserves_message),
        # 3. Narrowed refusal at a configured limit of four under reserve pressure.
        _under_pressure_refusal("lookup-admission-edge-pin-limit-four-narrowed", limit_four_settings, 2, reserves_message),
        # 4. Configured limit of one under active reserve pressure: narrowing applies
        # only above two, so limit one still emits the requests message, never reserves.
        _under_pressure_refusal("lookup-admission-edge-pin-limit-one", limit_one_settings, 1, requests_message),
        # 5. Pressure begins while four of the key are already admitted: the fifth gets
        # the reserves message while all four remain admitted and complete normally,
        # both below and at the configured limit.
        _late_pressure_refusal("lookup-admission-edge-pin-above-narrowed", default_narrowed_settings, reserves_message),
        _late_pressure_refusal("lookup-admission-edge-pin-limit-four-late-pressure", limit_four_settings, reserves_message),
    ]
    produced_types = {err["type"] for err in refusals}
    produced_messages = {err["message"] for err in refusals}

    go_refusal, go_messages = _go_in_flight_pin(root / "fastpath/internal/edge/shadow_full.go")
    assert produced_types == {go_refusal}
    assert produced_messages == go_messages
    assert "Rate limit exceeded" not in go_messages

    gateway_src = (root / "src/trusted_router/routes/internal/gateway.py").read_text(encoding="utf-8")
    assert _authorize_gateway_in_flight_messages_from_source(gateway_src) == go_messages


def test_authorize_gateway_in_flight_source_pin_accepts_and_rejects_constructions() -> None:
    """Pin the top-level per-key in-flight gate statement in authorize_gateway
    against its canonical AST after removing logger.<method> calls, and pin
    every use of _AUTHORIZE_ADMISSION in gateway.py, so an edit that changes
    what the gate can send or adds a new use of the counter fails until
    inFlightMessages in fastpath/internal/edge/shadow_full.go is checked."""
    expected_messages = {
        "Too many concurrent requests for this API key",
        "Too many concurrent reserves for this API key",
    }

    gate_lines = _CANONICAL_IN_FLIGHT_GATE.strip().splitlines()
    gate_header = gate_lines[0]
    canonical_raise = textwrap.dedent("\n".join(gate_lines[1:]))
    gate_log = (
        "logger.warning(\n"
        '    "billing.authorize_reserve_backpressure" if narrowed else "billing.authorize_admission_limited",\n'
        "    extra={\n"
        '        "request_id": getattr(request.state, "request_id", None),\n'
        '        "key_subject_fingerprint": hashlib.sha256(subject.encode("utf-8")).hexdigest()[:16],\n'
        '        "limit": limit,\n'
        "    },\n"
        ")"
    )
    indented_raise = textwrap.indent(canonical_raise, "        ")
    refusal_block = f"    {gate_header}\n{textwrap.indent(gate_log, '        ')}\n{indented_raise}"

    canonical_src = (
        "_AUTHORIZE_ADMISSION = KeyedConcurrencyAdmission()\n\n"
        "async def authorize_gateway(request, body, settings):\n"
        "    limit = settings.gateway_authorize_max_in_flight_per_key\n"
        f"{refusal_block}\n"
        "    try:\n"
        "        return {}\n"
        "    finally:\n"
        "        _AUTHORIZE_ADMISSION.release(subject)\n"
    )
    assert _authorize_gateway_in_flight_messages_from_source(canonical_src) == expected_messages
    assert _authorize_gateway_in_flight_messages_from_source(
        canonical_src.replace(
            "_AUTHORIZE_ADMISSION = KeyedConcurrencyAdmission()",
            "_AUTHORIZE_ADMISSION: KeyedConcurrencyAdmission = KeyedConcurrencyAdmission(max_subjects=4096)",
            1,
        )
    ) == expected_messages

    # Reformatting, comments, and extra logger fields or logger calls inside the gate pass.
    reformatted_block = (
        refusal_block.replace("(subject, limit=limit)", "(\n        subject,\n        limit=limit,\n    )", 1)
        .replace('"limit": limit,\n', '"limit": limit,\n            "narrowed": narrowed,\n', 1)
        .replace(
            indented_raise,
            "        # Comment inside the gate does not alter the normalized AST.\n"
            '        logger.info("billing.authorize_admission_refused")\n'
            + indented_raise.replace('"\n            if narrowed else "', '" if narrowed else "', 1).replace(
                'headers={"Retry-After": "1"},',
                'headers={"Retry-After": "1"},  # Retry-After stays pinned',
                1,
            ),
            1,
        )
    )
    assert (
        _authorize_gateway_in_flight_messages_from_source(
            canonical_src.replace(refusal_block, reformatted_block, 1)
        )
        == expected_messages
    )

    # Ordinary edits elsewhere in gateway.py must pass.
    ordinary_edits_src = (
        "from fastapi import HTTPException\n"
        + canonical_src
        + "\n\ndef _heartbeat_rejection(reason: str) -> HTTPException:\n"
        + '    logger.info("gateway.heartbeat_rejected", extra={"reason": reason, "tag": "rate_limited"})\n'
        + "    error_type = ErrorType.HEARTBEAT_REJECTED\n"
        + '    return api_error(409, "Gateway heartbeat rejected", error_type, extra={"reason": reason})\n'
        + "\n\nasync def refund_gateway():\n"
        + "    try:\n"
        + "        return {}\n"
        + "    except HTTPException as exc:\n"
        + '        logger.warning("refund.rejected status=%s", exc.status_code)\n'
        + "        raise\n"
    )
    assert _authorize_gateway_in_flight_messages_from_source(ordinary_edits_src) == expected_messages

    additional_refusal_variant = canonical_src.replace(
        indented_raise,
        "        if _AUTHORIZE_ADMISSION.count(subject) == 0:\n"
        "            raise api_error(\n"
        '                429, "Too many active API keys",\n'
        '                "concurrency_limit_exceeded",\n'
        '                headers={"Retry-After": "1"},\n'
        "            )\n"
        + indented_raise,
        1,
    )

    context_manager_wrap_variant = canonical_src.replace(
        refusal_block,
        "    with _rewrite_stream_refusal():\n" + textwrap.indent(refusal_block, "    "),
        1,
    )

    try_wrap_variant = canonical_src.replace(
        refusal_block,
        "    try:\n"
        + textwrap.indent(refusal_block, "    ")
        + "\n    except Exception as exc:\n"
        + '        exc.detail["error"]["message"] = "Rewritten message"\n'
        + "        raise",
        1,
    )

    inner_try_variant = canonical_src.replace(
        indented_raise,
        "        try:\n"
        + textwrap.indent(canonical_raise, "            ")
        + "\n        except Exception as exc:\n"
        + '            exc.detail["error"]["message"] = "Rewritten message"\n'
        + "            raise",
        1,
    )

    extra_override_variant = canonical_src.replace(
        '            headers={"Retry-After": "1"},\n        )',
        '            headers={"Retry-After": "1"},\n'
        '            extra={"message": "Additional in-flight refusal"} if limit > 2 else None,\n        )',
        1,
    )

    aliased_constructor_variant = canonical_src.replace(
        indented_raise,
        "        reject = api_error\n"
        + indented_raise.replace("raise api_error(", "raise reject(", 1).replace(
            "ErrorType.RATE_LIMITED,", '"rate_limited",', 1
        ),
        1,
    )

    condition_changed_variant = canonical_src.replace(
        f"    {gate_header}",
        f"    {gate_header[:-1]} or extra_flag:",
        1,
    )

    third_arm_variant = canonical_src.replace(
        '            "Too many concurrent reserves for this API key"\n'
        '            if narrowed else "Too many concurrent requests for this API key",',
        '            "A" if narrowed else ("B" if other else "C"),',
        1,
    )

    else_branch_variant = canonical_src.replace(
        refusal_block,
        f"{refusal_block}\n    else:\n        pass",
        1,
    )

    duplicate_gate_variant = canonical_src.replace(
        refusal_block,
        f"{refusal_block}\n{refusal_block}",
        1,
    )

    missing_gate_variant = "async def authorize_gateway(request, body, settings):\n    return {}\n"

    bad_variants = [
        ("additional refusal inside gate", additional_refusal_variant),
        ("context manager wrapping gate", context_manager_wrap_variant),
        ("try/except wrapping gate", try_wrap_variant),
        ("try/except inside gate", inner_try_variant),
        ("extra= override in gate", extra_override_variant),
        ("aliased constructor with literal type inside gate", aliased_constructor_variant),
        ("changed gate condition", condition_changed_variant),
        ("third conditional message arm", third_arm_variant),
        ("else branch on gate", else_branch_variant),
        ("duplicate top-level gate", duplicate_gate_variant),
        ("missing gate", missing_gate_variant),
    ]
    for label, src in bad_variants:
        with pytest.raises(AssertionError) as raised:
            _authorize_gateway_in_flight_messages_from_source(src)
        assert _IN_FLIGHT_GATE_CHANGED_MESSAGE in str(raised.value), label

    counter_use_variants = [
        ("flex refusal before gate", canonical_src.replace(
            f"    {gate_header}",
            '    if _AUTHORIZE_ADMISSION.count(subject) >= limit and body.service_tier == "flex":\n'
            '        raise api_error(429, "Too many flex requests for this API key", ErrorType.RATE_LIMITED, headers={"Retry-After": "1"})\n'
            f"    {gate_header}", 1,
        )),
        ("logging-only count read in authorize_gateway", canonical_src.replace(
            f"    {gate_header}",
            '    logger.info("billing.authorize_in_flight", extra={"count": _AUTHORIZE_ADMISSION.count(subject)})\n'
            f"    {gate_header}", 1,
        )),
        ("logging-only count read inside gate", canonical_src.replace(
            '"limit": limit,\n', '"limit": limit,\n            "count": _AUTHORIZE_ADMISSION.count(subject),\n', 1,
        )),
        ("module-level counter alias", canonical_src + "\n_COUNTER = _AUTHORIZE_ADMISSION\n"),
        ("chained initialization alias", canonical_src.replace(
            "_AUTHORIZE_ADMISSION = KeyedConcurrencyAdmission()",
            "_COUNTER = _AUTHORIZE_ADMISSION = KeyedConcurrencyAdmission()", 1,
        )),
        ("reverse initialization alias", canonical_src.replace(
            "_AUTHORIZE_ADMISSION = KeyedConcurrencyAdmission()",
            "_COUNTER = KeyedConcurrencyAdmission()\n_AUTHORIZE_ADMISSION = _COUNTER", 1,
        )),
        ("qualified attribute reference", canonical_src + "\n_COUNTER = gateway._AUTHORIZE_ADMISSION\n"),
        ("import naming counter", canonical_src + "\nfrom trusted_router.routes.internal.gateway import _AUTHORIZE_ADMISSION as _COUNTER\n"),
    ]
    for label, src in counter_use_variants:
        with pytest.raises(AssertionError) as raised:
            _authorize_gateway_in_flight_messages_from_source(src)
        assert _AUTHORIZE_ADMISSION_USE_CHANGED_MESSAGE in str(raised.value), label
