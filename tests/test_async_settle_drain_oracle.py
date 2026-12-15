"""Frozen main vs dormant PR D.

Fixture provenance (each pinned by AST SHA-256 in PINS below):
- async_drain_async_settle_main.txt, async_drain_settle_outbox_drain_main.txt,
  async_drain_storage_gcp_settle_outbox_main.txt: main at
  ecb794597f32b0775594f8944f40f935b7f07278.
- async_drain_settle_outbox_apply_main.txt: main at 75408a8ae (the merge base;
  refreshed from 0890d16fa when main added LeaseRecordedOutcome).

Execute frozen drain + entire frozen outbox and apply helpers on the real fake,
including actual applies. Compare response bytes, durable state, SQL
bytes/params/types, transaction grouping, mutations and RPC counts. No
replacement expected billing algorithm.

Two intentional SQL differences from frozen main are permitted on flag-off rows:
1. Review round 8 must-fix 1 (REVIEW_R8.md) showed that a corrected delivery
   refreshing a still-pending outbox row (ENQ_REFRESHED,
   docs/design/durable-settle-outbox.md section 5.2) after a drain lease
   expires, between validation and resolution, must not be dead-lettered or
   charged an attempt for the superseded candidate's failure. Because
   ENQ_REFRESHED exists on main for flag-off rows as well,
   services/settle_outbox_drain.py::_resolve_row passes expected_intent_inputs
   on every done=False mark() path and SpannerSettleOutbox.mark() reads the
   full outbox row via read_settle_outbox_row() inside the mark transaction
   instead of frozen main's three-column pending read.
2. When apply_frozen_settle() rejects a claimed candidate on parsing or
   frozen-input validation (malformed JSON, missing usage type),
   services/settle_outbox_apply.py::_invalid_or_superseded issues one
   primary-key snapshot read of tr_settle_outbox via SpannerSettleOutbox.get()
   before returning INVALID_ROW so a superseded delivery is released rather
   than dead-lettered.

The oracle derives the expected current trace from the frozen trace by applying
only those exact substitutions at their exact positions and transaction
boundaries for the scenarios that take those paths, and requires exact equality
for everything else.
"""
# ruff: noqa: S102, F811, F401 - pinned source execution and shared fixtures
from __future__ import annotations

import ast
import copy
import datetime as dt
import json
from collections.abc import Callable
from itertools import chain, repeat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fakes.spanner import _FakeSnapshot, _FakeTransaction
from tests.settle_drain_trace import normalize_legacy_drain_trace
from tests.test_async_settle_handler import env, prepare, row_for
from tests.test_authorize_hold_time import _ast_sha256
from trusted_router import storage_gcp_settle_outbox as storage
from trusted_router.config import Settings
from trusted_router.services import async_settle, settle_outbox_apply
from trusted_router.services import settle_outbox_drain as drain
from trusted_router.services.settle_outbox_apply import ApplyOutcome

FROZEN = Path(__file__).parent/'fakes'
PINS = {
    # main at ecb794597f32b0775594f8944f40f935b7f07278
    'async_drain_async_settle_main.txt': 'b8a500732af75dde9b61b4086eb7d980f9852be59d67063237bf136f7d3a311d',
    # main at 75408a8ae (identical at merge base 75408a8ae)
    'async_drain_settle_outbox_apply_main.txt': '26f43307b009c61ff6ad114460e6109bc8d4da6a5e23831b0c9d6834ca8bd8b7',
    # main at ecb794597f32b0775594f8944f40f935b7f07278
    'async_drain_settle_outbox_drain_main.txt': 'bf9fefe601706f67dbf8bc5187efa1fd1e26198f33b19bf055ca03ccf952a43d',
    # main at ecb794597f32b0775594f8944f40f935b7f07278
    'async_drain_storage_gcp_settle_outbox_main.txt': '16bbdc5919662fd3a38fe1159200848e2faed542ac2e4ad83cb76aef26cce529',
}

# Scenarios whose drain path resolves through SpannerSettleOutbox.mark() with
# expected_intent_inputs, from services/settle_outbox_drain.py::_resolve_row:
# - 'error': ApplyOutcome.ERROR (apply_error=None) -> mark(done=False, expected_intent_inputs=...)
# - 'dead': stubbed ApplyOutcome.INVALID_ROW -> mark(done=False, force_dead=True, expected_intent_inputs=...)
# - 'malformed_json', 'missing_usage_type': real apply_frozen_settle -> _invalid_or_superseded ->
#   InvalidRowOutcome -> mark(done=False, force_dead=True, expected_intent_inputs=...)
# Other scenarios do not: 'empty' and 'budget' never reach _resolve_row; 'apply'
# and 'clamp' resolve ApplyOutcome.SETTLED_NOW via mark(done=True) without
# expected_intent_inputs; 'park' resolves ApplyOutcome.PARK_TYPED_UNAVAILABLE
# via outbox.park().
_MARK_EXPECTED_INPUTS_SCENARIOS = frozenset({'error', 'dead', 'malformed_json', 'missing_usage_type'})
_APPLY_INVALID_READ_SCENARIOS = frozenset({'malformed_json', 'missing_usage_type'})
_FROZEN_CLAIM_UPDATE_SQL = (
    'UPDATE tr_settle_outbox SET lease_owner=@owner, leased_until=@lease, '
    'updated_at=@now WHERE authorization_id=@aid AND intent_kind=@kind '
    "AND status='pending' AND (leased_until IS NULL OR leased_until < @now)"
)
_FROZEN_MARK_READ_SQL = (
    'SELECT attempts, lease_owner, reservation_id FROM tr_settle_outbox '
    "WHERE authorization_id=@aid AND intent_kind=@kind AND status='pending'"
)
_EXPECTED_MARK_FULL_ROW_READ_SQL = (
    'SELECT authorization_id, intent_kind, settle_origin, reservation_id, '
    'actual_cost_micro, selected_endpoint_id, model_id, selected_usage_type, '
    'settle_body, status, attempts, last_error, next_attempt_at, lease_owner, '
    'leased_until, created_at, updated_at, terminal_at, async_version, '
    'workspace_id, snapshot_hash, payload_hash FROM tr_settle_outbox '
    'WHERE authorization_id=@aid AND intent_kind=@kind'
)
_FROZEN_MARK_UPDATE_SQL = (
    'UPDATE tr_settle_outbox SET status=@status, attempts=@attempts, '
    'last_error=@err, next_attempt_at=@next_at, lease_owner=NULL, '
    'leased_until=NULL, updated_at=@now, terminal_at=@terminal_at, '
    'settle_body=IF(@done, CAST(NULL AS STRING), settle_body) '
    'WHERE authorization_id=@aid '
    "AND intent_kind=@kind AND status='pending' "
    'AND ((@lease_owner IS NULL AND lease_owner IS NULL) OR '
    '(@lease_owner IS NOT NULL AND lease_owner=@lease_owner))'
)


def _expected_current_mark_trace(
    frozen_trace: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]],
    frozen_txn_trace: list[tuple[int, str, str, tuple[Any, ...], dict[str, Any]]],
    *,
    scenario: str,
    parameter_types: Any,
) -> tuple[
    list[tuple[str, str, tuple[Any, ...], dict[str, Any]]],
    list[tuple[int, str, str, tuple[Any, ...], dict[str, Any]]],
]:
    """Derive the expected current trace from the frozen trace for mark() paths.

    For scenarios that take that path ('error', 'dead', 'malformed_json',
    'missing_usage_type'), replace only the single three-column SELECT inside
    the mark transaction with the full-row SELECT, preserving identical
    parameter names, values, types, trace position, and transaction identity.
    Return all other scenarios unchanged.
    """
    if scenario not in _MARK_EXPECTED_INPUTS_SCENARIOS:
        return frozen_trace, frozen_txn_trace

    expected_param_types = {'aid': parameter_types.STRING, 'kind': parameter_types.STRING}
    mark_update_positions = [
        pos for pos, (_txn_id, cls, method, args, _kwargs) in enumerate(frozen_txn_trace)
        if cls == '_FakeTransaction' and method == 'execute_update' and args == (_FROZEN_MARK_UPDATE_SQL,)
    ]
    assert len(mark_update_positions) == 1, f'expected one mark UPDATE in {scenario}: {mark_update_positions}'
    mark_update_pos = mark_update_positions[0]
    mark_txn_id, _, _, _, mark_update_kwargs = frozen_txn_trace[mark_update_pos]

    expected_trace = copy.deepcopy(frozen_trace)
    expected_txn_trace = copy.deepcopy(frozen_txn_trace)
    substituted = 0
    txn_pos = 0
    for trace_pos, (cls, method, args, kwargs) in enumerate(expected_trace):
        if cls != '_FakeTransaction':
            continue
        txn_id = expected_txn_trace[txn_pos][0]
        assert expected_txn_trace[txn_pos][1:] == (cls, method, args, kwargs)
        if (
            txn_id == mark_txn_id
            and method == 'execute_sql'
            and args == (_FROZEN_MARK_READ_SQL,)
        ):
            assert txn_pos + 1 == mark_update_pos
            assert trace_pos + 1 < len(expected_trace)
            assert expected_trace[trace_pos + 1][:3] == (
                '_FakeTransaction', 'execute_update', (_FROZEN_MARK_UPDATE_SQL,),
            )
            assert set(kwargs) == {'params', 'param_types'}, kwargs
            assert set(kwargs['params']) == {'aid', 'kind'}, kwargs['params']
            assert kwargs['param_types'] == expected_param_types, kwargs['param_types']
            assert kwargs['params']['aid'] == mark_update_kwargs['params']['aid']
            assert kwargs['params']['kind'] == mark_update_kwargs['params']['kind']
            expected_trace[trace_pos] = (cls, method, (_EXPECTED_MARK_FULL_ROW_READ_SQL,), kwargs)
            expected_txn_trace[txn_pos] = (txn_id, cls, method, (_EXPECTED_MARK_FULL_ROW_READ_SQL,), kwargs)
            substituted += 1
        txn_pos += 1
    assert txn_pos == len(expected_txn_trace)
    assert substituted == 1, f'expected one mark read substitution in {scenario}, got {substituted}'
    return expected_trace, expected_txn_trace


def _expected_current_invalid_apply_read(
    expected_trace: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]],
    rpc_counts: list[int],
    *,
    scenario: str,
    parameter_types: Any,
) -> tuple[list[tuple[str, str, tuple[Any, ...], dict[str, Any]]], list[int]]:
    """Insert the single snapshot PK read from _invalid_or_superseded for
    malformed-input scenarios, between the claim UPDATE and the mark SELECT.

    Frozen main's apply_frozen_settle returns INVALID_ROW immediately with zero
    DB calls; current apply_frozen_settle performs one primary-key snapshot read
    on tr_settle_outbox before returning INVALID_ROW. No transaction entry or
    other RPC count may change.
    """
    if scenario not in _APPLY_INVALID_READ_SCENARIOS:
        return expected_trace, rpc_counts

    claim_positions = [
        pos for pos, (cls, method, args, _kwargs) in enumerate(expected_trace)
        if cls == '_FakeTransaction' and method == 'execute_update' and args == (_FROZEN_CLAIM_UPDATE_SQL,)
    ]
    mark_read_positions = [
        pos for pos, (cls, method, args, _kwargs) in enumerate(expected_trace)
        if cls == '_FakeTransaction' and method == 'execute_sql' and args == (_EXPECTED_MARK_FULL_ROW_READ_SQL,)
    ]
    assert len(claim_positions) == 1, f'expected one claim UPDATE in {scenario}: {claim_positions}'
    assert len(mark_read_positions) == 1, f'expected one mark SELECT in {scenario}: {mark_read_positions}'
    claim_pos = claim_positions[0]
    mark_read_pos = mark_read_positions[0]
    assert claim_pos + 1 == mark_read_pos, (
        f'expected frozen apply to make zero DB calls between claim ({claim_pos}) and mark ({mark_read_pos})'
    )
    claim_params = expected_trace[claim_pos][3]['params']
    mark_params = expected_trace[mark_read_pos][3]['params']
    assert claim_params['aid'] == mark_params['aid']
    assert claim_params['kind'] == mark_params['kind']

    inserted = (
        '_FakeSnapshot',
        'execute_sql',
        (_EXPECTED_MARK_FULL_ROW_READ_SQL,),
        {
            'params': {'aid': mark_params['aid'], 'kind': mark_params['kind']},
            'param_types': {'aid': parameter_types.STRING, 'kind': parameter_types.STRING},
        },
    )
    updated_trace = copy.deepcopy(expected_trace)
    updated_trace.insert(mark_read_pos, inserted)
    updated_counts = list(rpc_counts)
    updated_counts[0] += 1  # one additional snapshot_execute_sql_calls
    return updated_trace, updated_counts


def test_frozen_drain_ast_pins():
    for file, pin in PINS.items():
        assert _ast_sha256(ast.parse((FROZEN/file).read_text())) == pin


def namespace(name, module):
    result = dict(vars(module))
    path = FROZEN/f'async_drain_{name}_main.txt'
    exec(compile(path.read_text(), str(path), 'exec'), result)
    return result


def _run_flag_off_differential(
    env: Any,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    *,
    current_hook: Callable[[pytest.MonkeyPatch, Any], None] | None = None,
) -> tuple[Any, Any, Any]:
    store, db, _, cfg = env
    body, auth, _ = prepare(env)
    cfg.async_settle_enabled = cfg.async_settle_protection = False
    store.settle_outbox._async_fence = False
    clock = dt.datetime(2026, 10, 6, tzinfo=dt.UTC)
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock
    monkeypatch.setattr(dt, 'datetime', Clock)
    monkeypatch.setattr(storage, '_iso_now', lambda: clock.isoformat().replace('+00:00', 'Z'))
    monkeypatch.setattr(storage.uuid, 'uuid4', lambda: SimpleNamespace(hex='fixed-oracle-owner'))
    from trusted_router import storage_gcp_authorize, storage_models
    monkeypatch.setattr(storage_models, 'utcnow', lambda: clock)
    monkeypatch.setattr(storage_gcp_authorize, 'utcnow', lambda: clock)
    if scenario != 'empty':
        row = row_for(env, body)
        row.async_version = None
        if scenario == 'malformed_json':
            row.settle_body = '{not json'
        elif scenario == 'missing_usage_type':
            row.selected_usage_type = None
        storage.SpannerSettleOutbox(db, store._param_types).enqueue(row)
    old_storage = namespace('storage_gcp_settle_outbox', storage)
    old_apply = namespace('settle_outbox_apply', settle_outbox_apply)
    old_drain = namespace('settle_outbox_drain', drain)
    old_drain['SpannerSettleOutbox'] = old_storage['SpannerSettleOutbox']
    old_drain['apply_frozen_settle'] = old_apply['apply_frozen_settle']
    names = ('typed', 'rows', 'reservations', 'gateway_authorizations', 'settle_outbox',
             'generation_records', 'operational_analytics_outbox', 'analytics_outbox', 'reservation_idemp')
    saved = {n: copy.deepcopy(getattr(db, n)) for n in names}
    outputs = []
    for frozen in (True, False):
        for n, value in saved.items():
            setattr(db, n, copy.deepcopy(value))
        with monkeypatch.context() as patch:
            trace = []
            txn_trace = []
            txn_refs = []
            txn_ids: dict[int, int] = {}
            def record(cls, method, trace=trace, txn_trace=txn_trace, txn_refs=txn_refs, txn_ids=txn_ids):
                original = getattr(cls, method)
                def invoke(self, *args, **kwargs):
                    entry = (cls.__name__, method, copy.deepcopy(args), copy.deepcopy(kwargs))
                    trace.append(entry)
                    if cls is _FakeTransaction:
                        if id(self) not in txn_ids:
                            txn_ids[id(self)] = len(txn_refs)
                            txn_refs.append(self)
                        txn_trace.append((txn_ids[id(self)], *entry))
                    return original(self, *args, **kwargs)
                patch.setattr(cls, method, invoke)
            for method in ('execute_sql', 'execute_update', 'batch_update', 'insert_or_update'):
                record(_FakeTransaction, method)
            record(_FakeSnapshot, 'execute_sql')
            ticks = chain([0.], repeat(241.)) if scenario == 'budget' else repeat(0.)
            monotonic = lambda ticks=ticks: next(ticks)  # noqa: E731
            patch.setattr(drain, '_monotonic', monotonic)
            old_drain['_monotonic'] = monotonic
            if scenario in ('error', 'park', 'dead'):
                outcome = dict(error=ApplyOutcome.ERROR, park=ApplyOutcome.PARK_TYPED_UNAVAILABLE,
                               dead=ApplyOutcome.INVALID_ROW)[scenario]
                apply = lambda row, outcome=outcome: outcome  # noqa: E731
                patch.setattr(drain, 'apply_frozen_settle', apply)
                old_drain['apply_frozen_settle'] = apply
            if not frozen and current_hook is not None:
                current_hook(patch, db)
            rpc = ('snapshot_execute_sql_calls', 'transaction_execute_sql_calls',
                   'transaction_execute_update_calls', 'transaction_batch_update_calls', 'commits')
            before = [getattr(db, n) for n in rpc]
            function = old_drain['drain_settle_outbox'] if frozen else drain.drain_settle_outbox
            result = function(999 if scenario == 'clamp' else 100,
                              **({} if frozen else {'settings': Settings(environment='test')}))
            rpc_counts = [getattr(db, n)-v for n, v in zip(rpc, before, strict=True)]
            if frozen:
                trace, txn_trace = _expected_current_mark_trace(
                    trace, txn_trace, scenario=scenario, parameter_types=store._param_types,
                )
                trace, rpc_counts = _expected_current_invalid_apply_read(
                    trace, rpc_counts, scenario=scenario, parameter_types=store._param_types,
                )
            else:
                trace, rpc_counts = normalize_legacy_drain_trace(
                    trace, rpc_counts, expected_recovery_reads=0 if scenario == 'budget' else 16,
                    parameter_types=store._param_types,
                )
            outputs.append((json.dumps(result, separators=(',', ':')),
                {n: copy.deepcopy(getattr(db, n)) for n in names}, trace, rpc_counts, txn_trace))
    return outputs[0], outputs[1], auth


@pytest.mark.parametrize(
    'scenario',
    ['empty', 'apply', 'error', 'park', 'dead', 'budget', 'clamp', 'malformed_json', 'missing_usage_type'],
)
def test_flag_off_frozen_drain_sql_state_response(env, monkeypatch, scenario):
    _, db, _, _ = env
    expected, actual, auth = _run_flag_off_differential(env, monkeypatch, scenario)
    assert expected == actual
    assert not any('settle_drain_control' in str(call) for call in actual[2])
    if scenario == 'apply':
        assert actual[0].find('settled_now') >= 0
        assert db.settle_outbox[(auth.id, 'settle')]['status'] == 'done'
    if scenario in _APPLY_INVALID_READ_SCENARIOS:
        assert json.loads(actual[0])['outcomes'] == {ApplyOutcome.INVALID_ROW: 1}
        assert db.settle_outbox[(auth.id, 'settle')]['status'] == 'dead'
        assert actual[3][0] == 4  # 20 raw snapshot reads minus 16 normalized recovery reads


@pytest.mark.parametrize('scenario', ['malformed_json', 'missing_usage_type'])
@pytest.mark.parametrize(
    'control',
    [
        'second_extra_read',
        'changed_where_apply_read',
        'changed_where_mark_read',
        'mark_read_moved_out_of_transaction',
        'apply_read_moved_into_transaction',
    ],
)
def test_flag_off_apply_invalid_oracle_controls_reject_deviations(env, monkeypatch, scenario, control):
    """Negative controls: a second extra read, a changed WHERE predicate, or a
    read moved across transaction/snapshot boundaries must each fail the
    differential."""
    store = env[0]

    def hook(patch: pytest.MonkeyPatch, db: Any) -> None:
        if control == 'second_extra_read':
            orig_get = storage.SpannerSettleOutbox.get

            def double_get(self: storage.SpannerSettleOutbox, aid: str, kind: str) -> Any:
                orig_get(self, aid, kind)
                return orig_get(self, aid, kind)

            patch.setattr(storage.SpannerSettleOutbox, 'get', double_get)
        elif control == 'changed_where_apply_read':
            def altered_get(self: storage.SpannerSettleOutbox, aid: str, kind: str) -> Any:
                with self._database.snapshot() as snap:
                    rows = list(
                        snap.execute_sql(
                            _EXPECTED_MARK_FULL_ROW_READ_SQL + " AND status='pending'",
                            params={'aid': aid, 'kind': kind},
                            param_types={'aid': self._pt.STRING, 'kind': self._pt.STRING},
                        )
                    )
                return storage._row_from_tuple(rows[0]) if rows else None

            patch.setattr(storage.SpannerSettleOutbox, 'get', altered_get)
        elif control == 'changed_where_mark_read':
            orig_read = storage.read_settle_outbox_row

            def altered_read(reader: Any, pt: Any, *, authorization_id: str, intent_kind: str) -> Any:
                if isinstance(reader, _FakeTransaction):
                    rows = list(
                        reader.execute_sql(
                            _EXPECTED_MARK_FULL_ROW_READ_SQL + " AND status='pending'",
                            params={'aid': authorization_id, 'kind': intent_kind},
                            param_types={'aid': pt.STRING, 'kind': pt.STRING},
                        )
                    )
                    return storage._row_from_tuple(rows[0]) if rows else None
                return orig_read(reader, pt, authorization_id=authorization_id, intent_kind=intent_kind)

            patch.setattr(storage, 'read_settle_outbox_row', altered_read)
        elif control == 'mark_read_moved_out_of_transaction':
            orig_read = storage.read_settle_outbox_row

            def snapshot_instead_of_txn(reader: Any, pt: Any, *, authorization_id: str, intent_kind: str) -> Any:
                if isinstance(reader, _FakeTransaction):
                    with db.snapshot() as snap:
                        return orig_read(snap, pt, authorization_id=authorization_id, intent_kind=intent_kind)
                return orig_read(reader, pt, authorization_id=authorization_id, intent_kind=intent_kind)

            patch.setattr(storage, 'read_settle_outbox_row', snapshot_instead_of_txn)
        elif control == 'apply_read_moved_into_transaction':
            def txn_instead_of_snapshot(self: storage.SpannerSettleOutbox, aid: str, kind: str) -> Any:
                return db.run_in_transaction(
                    lambda tx: storage.read_settle_outbox_row(
                        tx, self._pt, authorization_id=aid, intent_kind=kind,
                    )
                )

            patch.setattr(storage.SpannerSettleOutbox, 'get', txn_instead_of_snapshot)
        else:
            raise AssertionError(control)

    expected, actual, _auth = _run_flag_off_differential(env, monkeypatch, scenario, current_hook=hook)
    assert expected != actual, f'control {control} unexpectedly matched for {scenario} ({store})'


def test_flag_off_valid_apply_oracle_rejects_extra_snapshot_read(env, monkeypatch):
    """Negative control matching the reviewer's probe: an extra snapshot read
    on valid settlement must fail the differential now that the frozen side
    uses its independently pinned apply implementation."""
    orig_apply = settle_outbox_apply.apply_frozen_settle

    def hook(patch: pytest.MonkeyPatch, db: Any) -> None:
        def apply_with_extra_read(row: Any) -> str:
            storage.SpannerSettleOutbox(db, env[0]._param_types).get(row.authorization_id, row.intent_kind)
            return orig_apply(row)

        patch.setattr(drain, 'apply_frozen_settle', apply_with_extra_read)

    expected, actual, _auth = _run_flag_off_differential(env, monkeypatch, 'apply', current_hook=hook)
    assert expected != actual


def test_flag_off_runtime_frozen_no_health_rpc(env, monkeypatch):
    store, db, _, _ = env
    frozen = namespace('async_settle', async_settle)
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(1)
        raise AssertionError('flag off issued a health read')
    from trusted_router import storage_gcp_async_admission as adapter
    monkeypatch.setattr(adapter, 'read_health', forbidden)
    monkeypatch.setattr(adapter, 'read_admission', lambda *args: async_settle.Admission(0, 2))
    for function in (frozen['load_runtime'], async_settle.load_runtime):
        rt = function(Settings(environment='test'), store)
        assert rt.signer is None
        assert rt.admission is not None and not rt.admission.eligible('ws', 0)
    assert calls == [] and db.snapshot_execute_sql_calls == 0
