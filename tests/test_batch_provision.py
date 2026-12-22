"""Synthetic unit and integration tests for trusted_router.services.batch_provision."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

import pytest

from tests.test_batch_origin import _expected_payload_dict, _sign_jws
from tests.test_batch_prepare import (
    _BATCH_ID,
    _BOOT_ID,
    _CREATE_EXPIRES,
    _CREATE_NOW,
    _NONCE,
    _OTHER_BATCH_ID,
    _OTHER_BOOT_ID,
    _OWNER,
    _PERMIT_END,
    _PIN_VALID_UNTIL,
    _STARTS_AT,
    _SUBMIT_DEADLINE,
    _WORK_DEADLINE,
    _WORKSPACE,
    _FakeStore,
    _FakeTx,
    _make_env,
    _RetryAbort,
    _utc,
)
from trusted_router.detached_jws import canonical
from trusted_router.services import batch_origin
from trusted_router.services.batch_classification import Pin, Query
from trusted_router.services.batch_manifest import MANIFEST_KIND, manifest_digest
from trusted_router.services.batch_origin import ORIGIN_KIND, OriginalApproval
from trusted_router.services.batch_provision import provision_original
from trusted_router.services.batch_reply import PURPOSE
from trusted_router.services.batch_runs import Binding, Limits, Reservation, RunRefused
from trusted_router.storage_batch_runs import (
    _KINDS,
    BatchRuns,
    Permission,
    PinnedAdmission,
    Policy,
    RunState,
    Slot,
    WorkspaceHistory,
    WorkspaceRole,
    _scope,
    _workspace_run,
)
from trusted_router.storage_gcp_counter_dml import entity_insert_statement

_PROOF = "synthetic-classification-proof"
_OTHER_OWNER = "9" * 64


class _FakeParamTypes:
    def __getattr__(self, name: str) -> str:
        return name


class _DuplicateEntityError(RuntimeError):
    pass


class _IntSub(int):
    pass


def _mutated(base: Any, **changes: Any) -> Any:
    clone = copy.copy(base)
    for field_name, value in changes.items():
        object.__setattr__(clone, field_name, value)
    return clone


def _assert_refused(action: Callable[[], Any], *secrets: str) -> None:
    with pytest.raises(RunRefused) as exc_info:
        action()
    exc = exc_info.value
    assert exc.args == ("batch provision unavailable",)
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    rendered = f"{exc} {exc!r}"
    for secret in (_OWNER, _BATCH_ID, _NONCE, _BOOT_ID, _PROOF, *secrets):
        assert secret not in rendered


def _probe_insert_spec(pt: Any) -> tuple[str, dict[str, Any], str, str, str]:
    sql, params, param_types = entity_insert_statement(pt, "probe_kind", "probe_id", '{"v":1}')
    upper = sql.upper()
    assert re.search(r"\bINSERT\b", upper) is not None
    assert re.search(r"\bUPDATE\b", upper) is None
    assert re.search(r"\bMERGE\b", upper) is None
    kind_key = next(k for k, v in params.items() if v == "probe_kind")
    id_key = next(k for k, v in params.items() if v == "probe_id")
    body_key = next(k for k, v in params.items() if v == '{"v":1}')
    return sql, param_types, kind_key, id_key, body_key


class _RecordingTx(_FakeTx):
    def __init__(
        self,
        store: _RecordingStore,
        tx_id: int,
        snapshot: dict[tuple[str, str], Any],
    ) -> None:
        super().__init__(tx_id, snapshot)
        self._store = store
        self.inserted = False
        self.tx_inserts: list[tuple[str, str, dict[str, Any]]] = []

    def execute_update(
        self,
        sql: str,
        *,
        params: dict[str, Any],
        param_types: dict[str, Any],
    ) -> Any:
        return self._store._execute_update_tx(self, sql, params=params, param_types=param_types)


class _RecordingStore(_FakeStore):
    def __init__(self, pt: Any) -> None:
        super().__init__()
        (
            self._expected_sql,
            self._expected_param_types,
            self._kind_key,
            self._id_key,
            self._body_key,
        ) = _probe_insert_spec(pt)
        self.allow_entity_writes = True
        self.events: list[tuple[Any, ...]] = []
        self.update_calls: list[tuple[int, str, str, dict[str, Any]]] = []
        self.committed_inserts: list[tuple[int, str, str, dict[str, Any]]] = []
        self.fail_on_update: dict[int, Exception] = {}
        self.rowcount_on_update: dict[int, Any] = {}
        self._update_index = 0

    def _run_in_transaction(self, func: Callable[[_RecordingTx], Any]) -> Any:
        while True:
            self._next_tx += 1
            tx = _RecordingTx(self, self._next_tx, copy.deepcopy(self.entities))
            try:
                result = func(tx)
                if self.abort_remaining > 0:
                    self.abort_remaining -= 1
                    if self.on_retry_abort is not None:
                        self.on_retry_abort(tx.tx_id)
                    raise _RetryAbort()
            except _RetryAbort:
                continue
            for key, val in tx.pending.items():
                self.entities[key] = copy.deepcopy(val)
                self.writes.append((tx.tx_id, key[0], key[1]))
            for kind, entity_id, row in tx.tx_inserts:
                self.committed_inserts.append((tx.tx_id, kind, entity_id, copy.deepcopy(row)))
            return result

    def _read_entity_tx(self, tx: _FakeTx, kind: str, entity_id: str, cls: type[Any]) -> Any:
        if isinstance(tx, _RecordingTx) and tx.inserted:
            raise RuntimeError("read after pending commit timestamp insert")
        self.events.append(("read", tx.tx_id, kind, entity_id))
        return super()._read_entity_tx(tx, kind, entity_id, cls)

    def _write_entity_tx(self, tx: _FakeTx, kind: str, entity_id: str, value: Any) -> None:
        if not self.allow_entity_writes:
            raise AssertionError("unexpected upsert write during provision")
        super()._write_entity_tx(tx, kind, entity_id, value)

    def _execute_update_tx(
        self,
        tx: _RecordingTx,
        sql: str,
        *,
        params: dict[str, Any],
        param_types: dict[str, Any],
    ) -> Any:
        assert sql == self._expected_sql
        assert param_types == self._expected_param_types
        kind = params[self._kind_key]
        entity_id = params[self._id_key]
        body = params[self._body_key]
        assert type(kind) is str and type(entity_id) is str and type(body) is str
        row = json.loads(body)
        assert type(row) is dict

        self._update_index += 1
        idx = self._update_index
        self.update_calls.append((tx.tx_id, kind, entity_id, copy.deepcopy(row)))
        self.events.append(("insert", tx.tx_id, kind, entity_id))

        if idx in self.fail_on_update:
            raise self.fail_on_update[idx]
        if (kind, entity_id) in tx.snapshot or (kind, entity_id) in tx.pending:
            raise _DuplicateEntityError(f"duplicate row {kind}:{entity_id}")

        tx.inserted = True
        tx.pending[(kind, entity_id)] = copy.deepcopy(row)
        tx.tx_inserts.append((kind, entity_id, copy.deepcopy(row)))

        if idx in self.rowcount_on_update:
            return self.rowcount_on_update[idx]
        return 1


def _make_provision_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    classified_at: int = _CREATE_NOW,
    **kwargs: Any,
) -> dict[str, Any]:
    env = _make_env(monkeypatch, **kwargs)
    pt = _FakeParamTypes()
    store = _RecordingStore(pt)
    store.entities = copy.deepcopy(env["store"].entities)
    manifest_id = f"{_OWNER}:{_BATCH_ID}"
    expected_manifest = store.entities.pop((MANIFEST_KIND, manifest_id))
    store.allow_entity_writes = False

    state = env["state"]
    state.update(
        {
            "authorize_result": True,
            "authorize_calls": [],
            "origin_calls": [],
            "origin_ok": True,
            "origin_row_override": None,
        }
    )

    def clock(tx: Any) -> int:
        val = state["tx_now"]
        store.events.append(("clock", tx.tx_id, val))
        return val

    runs = BatchRuns(store, _WORKSPACE, _OWNER, clock)
    approval = OriginalApproval(
        scope=env["scope"],
        create=env["create"],
        pin=env["pin"],
        plan=env["plan"],
        route_digest=env["route_digest"],
        issuer=env["issuer"],
        classified_at=classified_at,
        expected_digest=env["manifest_digest"],
    )
    origin_id = f"{_OWNER}:{_NONCE}"
    assert approval.entity_id == origin_id

    proof = _sign_jws(
        env["issuer_key"],
        {"alg": "EdDSA", "kid": env["issuer"].kid, "typ": PURPOSE + "+jws"},
        canonical(_expected_payload_dict(env)),
    )
    expected_origin = batch_origin.origin_value(approval, proof)
    verify_pair = batch_origin._verified_rows

    def checked_rows(app: OriginalApproval, signature: str) -> tuple[dict[str, Any], dict[str, Any]]:
        state["origin_calls"].append((app, signature))
        if not state["origin_ok"]:
            raise RunRefused("withdrawn origin")
        evidence, manifest = verify_pair(app, signature)
        if state["origin_row_override"] is not None:
            evidence = state["origin_row_override"]
        if "manifest_override" in state:
            manifest = state["manifest_override"]
        return evidence, manifest

    monkeypatch.setattr(batch_origin, "_verified_rows", checked_rows)

    def authorize(tx: Any, app: OriginalApproval) -> Any:
        state["authorize_calls"].append((tx.tx_id, app))
        return state["authorize_result"]

    return {
        **env,
        "pt": pt,
        "store": store,
        "runs": runs,
        "clock": clock,
        "approval": approval,
        "proof": proof,
        "authorize": authorize,
        "origin_id": origin_id,
        "manifest_id": manifest_id,
        "expected_origin": expected_origin,
        "expected_manifest": expected_manifest,
    }


def test_provision_original_success_order_and_read_before_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_provision_env(monkeypatch)
    store: _RecordingStore = env["store"]
    before_entities = copy.deepcopy(store.entities)

    result = provision_original(
        runs=env["runs"],
        approval=env["approval"],
        proof=env["proof"],
        pt=env["pt"],
        authorize=env["authorize"],
    )
    assert result is None

    assert len(store.committed_inserts) == 2
    assert [(kind, eid) for _, kind, eid, _ in store.committed_inserts] == [
        (ORIGIN_KIND, env["origin_id"]),
        (MANIFEST_KIND, env["manifest_id"]),
    ]
    assert store.entities[(ORIGIN_KIND, env["origin_id"])] == env["expected_origin"]
    assert store.entities[(MANIFEST_KIND, env["manifest_id"])] == env["expected_manifest"]

    # Existing run, slot, policy, permission, and absence of admission are untouched.
    for key, value in before_entities.items():
        assert store.entities[key] == value
    assert (_KINDS[PinnedAdmission], env["manifest_id"]) not in store.entities

    # All reads occur before the first insert; only a clock sample follows inserts.
    first_insert_idx = next(i for i, ev in enumerate(store.events) if ev[0] == "insert")
    last_insert_idx = max(i for i, ev in enumerate(store.events) if ev[0] == "insert")
    assert all(ev[0] != "read" for ev in store.events[first_insert_idx:])
    assert [ev[0] for ev in store.events[last_insert_idx + 1 :]] == ["clock"]

    assert len(env["state"]["authorize_calls"]) == 1
    assert env["state"]["authorize_calls"][0][1] is env["approval"]
    assert env["state"]["origin_calls"] == [(env["approval"], env["proof"])]


@pytest.mark.parametrize(
    "case",
    [
        "existing_origin_only",
        "existing_manifest_only",
        "duplicate_after_success",
        "dml_duplicate_on_first_insert",
        "dml_duplicate_on_second_insert",
    ],
)
def test_provision_original_no_overwrite_partial_rows_and_duplicate_refusal(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_provision_env(monkeypatch)
    store: _RecordingStore = env["store"]

    if case == "existing_origin_only":
        store.put(ORIGIN_KIND, env["origin_id"], {"v": 1, "marker": "existing-origin"})
    elif case == "existing_manifest_only":
        store.put(MANIFEST_KIND, env["manifest_id"], {"v": 1, "marker": "existing-manifest"})
    elif case == "duplicate_after_success":
        provision_original(
            runs=env["runs"],
            approval=env["approval"],
            proof=env["proof"],
            pt=env["pt"],
            authorize=env["authorize"],
        )
    elif case == "dml_duplicate_on_first_insert":
        store.fail_on_update[1] = _DuplicateEntityError(f"dup {env['origin_id']}")
    elif case == "dml_duplicate_on_second_insert":
        store.fail_on_update[2] = _DuplicateEntityError(f"dup {env['manifest_id']}")

    before_entities = copy.deepcopy(store.entities)
    committed_before = len(store.committed_inserts)

    _assert_refused(
        lambda: provision_original(
            runs=env["runs"],
            approval=env["approval"],
            proof=env["proof"],
            pt=env["pt"],
            authorize=env["authorize"],
        )
    )
    assert store.entities == before_entities
    assert len(store.committed_inserts) == committed_before


def test_provision_original_rollback_on_second_write_failure_and_no_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_provision_env(monkeypatch)
    store: _RecordingStore = env["store"]
    before_entities = copy.deepcopy(store.entities)
    store.fail_on_update[2] = RuntimeError(
        f"manifest insert aborted for {_OWNER}:{_BATCH_ID} nonce={_NONCE} proof={env['proof']}"
    )

    _assert_refused(
        lambda: provision_original(
            runs=env["runs"],
            approval=env["approval"],
            proof=env["proof"],
            pt=env["pt"],
            authorize=env["authorize"],
        ),
        "manifest insert aborted",
        env["proof"],
    )
    assert len(store.update_calls) == 2
    assert store.committed_inserts == []
    assert store.entities == before_entities
    assert (ORIGIN_KIND, env["origin_id"]) not in store.entities
    assert (MANIFEST_KIND, env["manifest_id"]) not in store.entities


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "authorize_revoked",
        "authorize_non_bool",
        "account_changed",
        "boot_withdrawn",
        "permission_removed",
        "permission_sequence_changed",
        "permission_expired",
        "origin_value_refused",
        "run_halted",
        "slot_claimed",
        "admission_appeared",
    ],
)
def test_provision_original_retry_rechecks_and_aborts_on_change(
    change: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kwargs: dict[str, Any] = {}
    if change == "permission_expired":
        kwargs["permit_valid_until"] = _CREATE_NOW + 5
    env = _make_provision_env(monkeypatch, **kwargs)
    store: _RecordingStore = env["store"]
    store.abort_remaining = 1

    scope_key = _scope(env["binding"])
    perm_key = f"{scope_key}:{_BOOT_ID}"
    slot_key = f"{scope_key}:{env['shape'].job}"

    def on_abort(_tx_id: int) -> None:
        if change == "authorize_revoked":
            env["state"]["authorize_result"] = False
        elif change == "authorize_non_bool":
            env["state"]["authorize_result"] = 1
        elif change == "account_changed":
            store.put("api_key_lookup", _OWNER, {"key_id": "changed-account"})
        elif change == "boot_withdrawn":
            from trusted_router.gateway_boot import GATEWAY_BOOT_KIND
            store.entities.pop((GATEWAY_BOOT_KIND, env["pin"].kid))
        elif change == "permission_removed":
            store.entities.pop((_KINDS[Permission], perm_key))
        elif change == "permission_sequence_changed":
            updated_perm = Permission(env["binding"], _BOOT_ID, 2, _CREATE_NOW, _PERMIT_END)
            store.put(_KINDS[Permission], perm_key, {"v": 1, "value": asdict(updated_perm)})
        elif change == "permission_expired":
            env["state"]["tx_now"] = _CREATE_NOW + 5
        elif change == "origin_value_refused":
            env["state"]["origin_ok"] = False
        elif change == "run_halted":
            raw_run = copy.deepcopy(store.entities[(_KINDS[RunState], scope_key)])
            raw_run["value"]["halted"] = True
            store.put(_KINDS[RunState], scope_key, raw_run)
        elif change == "slot_claimed":
            claimed = Slot(env["binding"], "managed", env["job"].quantity, env["shape"], _BATCH_ID)
            store.put(_KINDS[Slot], slot_key, {"v": 1, "value": asdict(claimed)})
        elif change == "admission_appeared":
            admission = PinnedAdmission(
                Reservation(env["job"]), env["shape"], env["record_digest"]
            )
            store.put(
                _KINDS[PinnedAdmission],
                env["manifest_id"],
                {"v": 2, "value": asdict(admission)},
            )

    store.on_retry_abort = on_abort

    if change == "none":
        provision_original(
            runs=env["runs"],
            approval=env["approval"],
            proof=env["proof"],
            pt=env["pt"],
            authorize=env["authorize"],
        )
        assert store.abort_remaining == 0
        assert len({tx_id for tx_id, _ in env["state"]["authorize_calls"]}) == 2
        assert len(env["state"]["origin_calls"]) == 2
        assert len(store.committed_inserts) == 2
        assert store.entities[(ORIGIN_KIND, env["origin_id"])] == env["expected_origin"]
        assert store.entities[(MANIFEST_KIND, env["manifest_id"])] == env["expected_manifest"]
        return

    _assert_refused(
        lambda: provision_original(
            runs=env["runs"],
            approval=env["approval"],
            proof=env["proof"],
            pt=env["pt"],
            authorize=env["authorize"],
        )
    )
    assert store.abort_remaining == 0
    assert len({tx_id for tx_id, _ in env["state"]["authorize_calls"]}) == 2
    assert store.committed_inserts == []
    assert (ORIGIN_KIND, env["origin_id"]) not in store.entities
    assert (MANIFEST_KIND, env["manifest_id"]) not in store.entities


@pytest.mark.parametrize(
    "case",
    [
        "create_expired",
        "permit_expired",
        "allow_window_ended",
        "issuer_expired",
        "clock_regressed",
        "clock_reads_written_table",
    ],
)
def test_provision_original_late_clock_on_final_sample_aborts_and_rolls_back(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kwargs: dict[str, Any] = {}
    final_time = _CREATE_EXPIRES
    if case == "permit_expired":
        kwargs["permit_valid_until"] = _CREATE_NOW + 5
        final_time = _CREATE_NOW + 5
    elif case == "allow_window_ended":
        kwargs["allow_until"] = _CREATE_NOW + 5
        final_time = _CREATE_NOW + 5
    elif case == "issuer_expired":
        kwargs["issuer_valid_until"] = _CREATE_EXPIRES
        final_time = _CREATE_EXPIRES
    elif case == "clock_regressed":
        final_time = _CREATE_NOW - 1
    elif case == "clock_reads_written_table":
        final_time = _CREATE_NOW

    env = _make_provision_env(monkeypatch, **kwargs)
    store: _RecordingStore = env["store"]
    before_entities = copy.deepcopy(store.entities)
    samples = iter((_CREATE_NOW, final_time))
    call_count = 0

    def stepping_clock(tx: Any) -> int:
        nonlocal call_count
        call_count += 1
        if case == "clock_reads_written_table" and call_count == 2:
            store._read_entity_tx(tx, MANIFEST_KIND, env["manifest_id"], dict)
        return next(samples)

    runs = BatchRuns(store, _WORKSPACE, _OWNER, stepping_clock)

    _assert_refused(
        lambda: provision_original(
            runs=runs,
            approval=env["approval"],
            proof=env["proof"],
            pt=env["pt"],
            authorize=env["authorize"],
        )
    )
    assert call_count == 2
    assert len(store.update_calls) == 2
    assert store.committed_inserts == []
    assert store.entities == before_entities


@pytest.mark.parametrize("update_idx", [1, 2])
@pytest.mark.parametrize("bad_count", [0, 2, -1, True, False, 1.0, None, "1", _IntSub(1)])
def test_provision_original_malformed_rowcount_aborts_and_rolls_back(
    update_idx: int,
    bad_count: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_provision_env(monkeypatch)
    store: _RecordingStore = env["store"]
    before_entities = copy.deepcopy(store.entities)
    store.rowcount_on_update[update_idx] = bad_count

    _assert_refused(
        lambda: provision_original(
            runs=env["runs"],
            approval=env["approval"],
            proof=env["proof"],
            pt=env["pt"],
            authorize=env["authorize"],
        )
    )
    assert len(store.update_calls) == update_idx
    assert store.committed_inserts == []
    assert store.entities == before_entities


@pytest.mark.parametrize(
    "bad_case",
    [
        "runs_subclass",
        "approval_not_instance",
        "approval_subclass",
        "proof_for_other_request",
        "empty_proof",
        "non_str_proof",
        "none_pt",
        "non_callable_authorize",
        "wrong_runs_owner",
        "wrong_runs_workspace",
        "different_run_starts_at",
        "different_binding_in_store",
        "wrong_expected_digest",
        "wrong_create_operation",
        "wrong_create_boot_id",
        "wrong_pin_boot_id",
        "wrong_plan_workspace",
        "wrong_plan_budget",
        "issuer_kid_equals_pin_kid",
        "bad_origin_row_empty",
        "bad_origin_row_list",
        "bad_manifest_row_empty",
        "bad_manifest_row_list",
        "nested_transaction",
    ],
)
def test_provision_original_scope_type_and_dependency_refusals(
    bad_case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_provision_env(monkeypatch)
    store: _RecordingStore = env["store"]
    runs: Any = env["runs"]
    approval: Any = env["approval"]
    proof: Any = env["proof"]
    pt: Any = env["pt"]
    authorize: Any = env["authorize"]

    if bad_case == "runs_subclass":
        class _RunsSub(BatchRuns):
            pass

        runs = _RunsSub(store, _WORKSPACE, _OWNER, env["clock"])
    elif bad_case == "approval_not_instance":
        approval = object()
    elif bad_case == "approval_subclass":
        class _ApprovalSub(OriginalApproval):
            def __post_init__(self) -> None:
                # Construct a subtype despite the base class exact-type check.
                pass

        approval = _ApprovalSub(
            scope=env["scope"],
            create=env["create"],
            pin=env["pin"],
            plan=env["plan"],
            route_digest=env["route_digest"],
            issuer=env["issuer"],
            classified_at=_CREATE_NOW,
            expected_digest=env["manifest_digest"],
        )
    elif bad_case == "proof_for_other_request":
        other = dict(_expected_payload_dict(env), request_sha256="2" * 64)
        proof = _sign_jws(
            env["issuer_key"],
            {"alg": "EdDSA", "kid": env["issuer"].kid, "typ": PURPOSE + "+jws"},
            canonical(other),
        )
    elif bad_case == "empty_proof":
        proof = ""
    elif bad_case == "non_str_proof":
        proof = b"bytes-proof"
    elif bad_case == "none_pt":
        pt = None
    elif bad_case == "non_callable_authorize":
        authorize = True
    elif bad_case == "wrong_runs_owner":
        runs = BatchRuns(store, _WORKSPACE, _OTHER_OWNER, env["clock"])
    elif bad_case == "wrong_runs_workspace":
        runs = BatchRuns(store, "ws_other_02", _OWNER, env["clock"])
    elif bad_case == "different_run_starts_at":
        approval = _mutated(approval, scope=replace(env["scope"], run_starts_at=_STARTS_AT + 1))
    elif bad_case == "different_binding_in_store":
        other_binding = replace(env["binding"], generation=2)
        limits = Limits(max_accepted_items=100, max_outstanding_jobs=10, max_outstanding_bytes=1 << 20)
        other_policy = Policy(other_binding, _STARTS_AT, _SUBMIT_DEADLINE, limits, 30)
        other_run = RunState(
            other_binding, _STARTS_AT, _SUBMIT_DEADLINE, limits, permission_seconds=30
        )
        store.put(_KINDS[Policy], _OWNER, {"v": 1, "value": asdict(other_policy)})
        store.put(_KINDS[Binding], _OWNER, {"v": 1, "value": asdict(other_binding)})
        store.put(
            _KINDS[WorkspaceHistory],
            _workspace_run(other_binding),
            {"v": 1, "value": asdict(WorkspaceHistory(other_binding))},
        )
        store.put(_KINDS[RunState], _scope(other_binding), {"v": 1, "value": asdict(other_run)})
        store.put(
            _KINDS[WorkspaceRole],
            _WORKSPACE,
            {"v": 1, "value": asdict(WorkspaceRole(other_binding, active=True))},
        )
    elif bad_case == "wrong_expected_digest":
        approval = _mutated(approval, expected_digest="f" * 64)
    elif bad_case == "wrong_create_operation":
        bad_create = Query(_OWNER, _BOOT_ID, _CREATE_EXPIRES, _NONCE, "resume", 1)
        approval = _mutated(approval, create=bad_create)
    elif bad_case == "wrong_create_boot_id":
        bad_create = Query(_OWNER, _OTHER_BOOT_ID, _CREATE_EXPIRES, _NONCE, "create", 1)
        approval = _mutated(approval, create=bad_create)
    elif bad_case == "wrong_pin_boot_id":
        bad_pin = Pin(_OTHER_BOOT_ID, env["pin"].kid, env["pin"].image_digest, _PIN_VALID_UNTIL)
        approval = _mutated(approval, pin=bad_pin)
    elif bad_case == "wrong_plan_workspace":
        bad_plan = replace(env["plan"], workspace="ws_other_02")
        approval = _mutated(approval, plan=bad_plan)
    elif bad_case == "wrong_plan_budget":
        bad_budget = replace(env["plan"].budget, batch=_OTHER_BATCH_ID)
        bad_plan = replace(env["plan"], budget=bad_budget)
        approval = _mutated(approval, plan=bad_plan)
    elif bad_case == "issuer_kid_equals_pin_kid":
        bad_issuer = _mutated(env["issuer"], kid=env["pin"].kid)
        approval = _mutated(approval, issuer=bad_issuer)
    elif bad_case == "bad_manifest_row_list":
        env["state"]["manifest_override"] = ["not-a-dict"]
    elif bad_case == "bad_manifest_row_empty":
        env["state"]["manifest_override"] = {}
    elif bad_case == "bad_origin_row_empty":
        env["state"]["origin_row_override"] = {}
    elif bad_case == "bad_origin_row_list":
        env["state"]["origin_row_override"] = ["not-a-dict"]

    before_entities = copy.deepcopy(store.entities)

    if bad_case == "nested_transaction":
        def nested() -> None:
            runs._transact(
                lambda _tx, _sample: provision_original(
                    runs=runs,
                    approval=approval,
                    proof=proof,
                    pt=pt,
                    authorize=authorize,
                )
            )

        _assert_refused(nested)
    else:
        _assert_refused(
            lambda: provision_original(
                runs=runs,
                approval=approval,
                proof=proof,
                pt=pt,
                authorize=authorize,
            )
        )

    if bad_case.startswith(("bad_origin_row_", "bad_manifest_row_")):
        assert store.update_calls == []
    assert store.committed_inserts == []
    assert store.entities == before_entities


@pytest.mark.parametrize(
    "case",
    [
        "run_halted",
        "now_before_run_start",
        "now_at_submit_deadline",
        "now_at_work_deadline",
        "create_expires_after_submit_deadline",
        "create_not_fresh_too_far",
        "create_already_expired",
        "classified_before_run_start",
        "classified_in_future",
        "missing_permission",
        "wrong_permission_sequence",
        "now_before_permit_issued",
        "now_at_permit_valid_until",
        "permit_exceeds_pin_expiry",
        "now_before_plan_allow_from",
        "now_at_plan_allow_until",
        "plan_allow_from_before_run_start",
        "now_before_issuer_valid_from",
        "now_at_issuer_valid_until",
        "slot_claimed",
        "slot_missing",
        "admission_already_present",
    ],
)
def test_provision_original_schedule_and_window_refusals(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kwargs: dict[str, Any] = {}
    classified_at = _CREATE_NOW

    if case == "create_expires_after_submit_deadline":
        kwargs["submit_deadline"] = _CREATE_EXPIRES - 1
    elif case == "classified_in_future":
        classified_at = _CREATE_NOW + 1
    elif case == "missing_permission":
        kwargs["issue_permit"] = False
    elif case == "now_before_permit_issued":
        kwargs["now"] = _CREATE_NOW + 2
        kwargs["permit_valid_until"] = _PERMIT_END
    elif case == "now_at_permit_valid_until":
        kwargs["permit_valid_until"] = _CREATE_NOW + 5
    elif case == "permit_exceeds_pin_expiry":
        kwargs["pin_valid_until"] = _PERMIT_END - 1
        kwargs["permit_valid_until"] = _PERMIT_END
    elif case == "now_at_plan_allow_until":
        kwargs["allow_until"] = _CREATE_NOW + 5
    elif case == "now_at_issuer_valid_until":
        kwargs["issuer_valid_until"] = _CREATE_EXPIRES

    env = _make_provision_env(monkeypatch, classified_at=classified_at, **kwargs)
    store: _RecordingStore = env["store"]
    approval = env["approval"]
    scope_key = _scope(env["binding"])
    perm_key = f"{scope_key}:{_BOOT_ID}"
    slot_key = f"{scope_key}:{env['shape'].job}"

    if case == "run_halted":
        raw_run = copy.deepcopy(store.entities[(_KINDS[RunState], scope_key)])
        raw_run["value"]["halted"] = True
        store.put(_KINDS[RunState], scope_key, raw_run)
    elif case == "now_before_run_start":
        env["state"]["tx_now"] = _STARTS_AT - 1
    elif case == "now_at_submit_deadline":
        env["state"]["tx_now"] = _SUBMIT_DEADLINE
    elif case == "now_at_work_deadline":
        env["state"]["tx_now"] = _WORK_DEADLINE
    elif case == "create_not_fresh_too_far":
        far_create = Query(_OWNER, _BOOT_ID, _CREATE_NOW + 31, _NONCE, "create", 1)
        far_digest = manifest_digest(
            job=env["job"],
            shape=env["shape"],
            create=far_create,
            pin=env["pin"],
            plan=env["plan"],
            sequence=1,
            route_digest=env["route_digest"],
        )
        approval = _mutated(approval, create=far_create, expected_digest=far_digest)
    elif case == "create_already_expired":
        env["state"]["tx_now"] = _CREATE_EXPIRES
    elif case == "classified_before_run_start":
        approval = _mutated(approval, classified_at=_STARTS_AT - 1)
    elif case == "wrong_permission_sequence":
        other_perm = Permission(env["binding"], _BOOT_ID, 2, _CREATE_NOW, _PERMIT_END)
        store.put(_KINDS[Permission], perm_key, {"v": 1, "value": asdict(other_perm)})
    elif case == "now_before_permit_issued":
        env["state"]["tx_now"] = _CREATE_NOW
    elif case == "now_at_permit_valid_until":
        env["state"]["tx_now"] = _CREATE_NOW + 5
    elif case == "now_before_plan_allow_from":
        late_plan = replace(env["plan"], allow_from=_utc(_CREATE_NOW + 1))
        late_digest = manifest_digest(
            job=env["job"],
            shape=env["shape"],
            create=env["create"],
            pin=env["pin"],
            plan=late_plan,
            sequence=1,
            route_digest=env["route_digest"],
        )
        approval = _mutated(approval, plan=late_plan, expected_digest=late_digest)
    elif case == "now_at_plan_allow_until":
        env["state"]["tx_now"] = _CREATE_NOW + 5
    elif case == "plan_allow_from_before_run_start":
        early_plan = replace(env["plan"], allow_from=_utc(_STARTS_AT - 1))
        early_digest = manifest_digest(
            job=env["job"],
            shape=env["shape"],
            create=env["create"],
            pin=env["pin"],
            plan=early_plan,
            sequence=1,
            route_digest=env["route_digest"],
        )
        approval = _mutated(approval, plan=early_plan, expected_digest=early_digest)
    elif case == "now_before_issuer_valid_from":
        late_issuer = _mutated(env["issuer"], valid_from=_CREATE_NOW + 1)
        approval = _mutated(approval, issuer=late_issuer)
    elif case == "now_at_issuer_valid_until":
        env["state"]["tx_now"] = _CREATE_EXPIRES
    elif case == "slot_claimed":
        claimed = Slot(env["binding"], "managed", env["job"].quantity, env["shape"], _BATCH_ID)
        store.put(_KINDS[Slot], slot_key, {"v": 1, "value": asdict(claimed)})
    elif case == "slot_missing":
        store.entities.pop((_KINDS[Slot], slot_key))
    elif case == "admission_already_present":
        admission = PinnedAdmission(
            Reservation(env["job"]), env["shape"], env["record_digest"]
        )
        store.put(
            _KINDS[PinnedAdmission],
            env["manifest_id"],
            {"v": 2, "value": asdict(admission)},
        )

    before_entities = copy.deepcopy(store.entities)

    _assert_refused(
        lambda: provision_original(
            runs=env["runs"],
            approval=approval,
            proof=env["proof"],
            pt=env["pt"],
            authorize=env["authorize"],
        )
    )
    assert store.committed_inserts == []
    assert store.entities == before_entities
