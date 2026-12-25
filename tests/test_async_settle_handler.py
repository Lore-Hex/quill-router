from __future__ import annotations

import copy
import dataclasses
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from tests.drain_pass_clock import (
    PassClock,
    injected_claim_time,
    injected_pass_time,
    is_real_monotonic,
)
from tests.fakes.spanner import _FakeTransaction, make_fake_store
from tests.test_async_settle_ticket import runtime, settings
from tests.test_billing_snapshot import CASES
from tests.test_settle_outbox_drain import (
    _client,
    _make_key,
    _seed_credit,
    _typed_credit,
    _typed_key,
)
from tests.test_settle_outbox_drain import (
    _outbox as _legacy_outbox,
)
from trusted_router import billing_snapshot as billing
from trusted_router.async_settle_ticket import verify_lookup_ticket, verify_ticket
from trusted_router.errors import ExpectedHTTPException
from trusted_router.routes import settlements
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import async_settle_memory as memory
from trusted_router.services import settle_outbox_worker
from trusted_router.services.async_settle import snapshot_projection
from trusted_router.services.settle_outbox_worker import drain_pass
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_gcp_async_settle import ReservationNotOpen, enqueue

ROOT = Path(__file__).parent / 'fixtures/async_settlement'
WIRE = json.loads((ROOT / 'request_v1.json').read_text())
NOW = 1791244801


def _drain_async(*, limit=10, start_shard=0, concurrency=4, budget=2):
    # Accepted async rows now belong to the dedicated warm worker; the legacy
    # watchdog deliberately cannot put them under its 300-second batch lease.
    cfg = settings(settle_outbox_fast_drain_enabled=True,
        settle_outbox_poll_interval_seconds=1, settle_outbox_pass_budget_seconds=budget,
        settle_outbox_lease_seconds=30, settle_outbox_worker_concurrency=concurrency,
        settle_outbox_claim_batch=4, settle_outbox_health_publish_interval_seconds=1)
    # Callers assert on this one pass, so only injected time may spend its
    # budget: on main's CI run 47524385283 a stalled shard worker spent the 2 s
    # before the pass reached the due row. Nothing inside the block patches the
    # worker clock, so a MonkeyPatch of its own can hold the pin's record. Nor
    # may a stall spend the claim's 30 s lease.
    with injected_pass_time(pytest.MonkeyPatch()), injected_claim_time():
        return drain_pass(limit, start_shard=start_shard, settings=cfg)


def status(settlement_id, principal):
    return settlements.status(settlement_id, principal, settings())


def _outbox(store):
    outbox = _legacy_outbox(store)
    outbox._async_fence = store.trust_settings.async_settle_protection
    return outbox


@contextmanager
def _env_context(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, Any, Any, Any]]:
    store, db = make_fake_store(request_record_write_mode="typed",
                                operational_analytics_outbox_enabled=True,
                                generation_records_enabled=True)
    configure_store(store)
    rt = runtime()
    cfg = settings(settle_outbox_enabled=True)
    store.trust_settings = cfg
    store.settle_outbox._async_fence = True
    store._test_monkeypatch = monkeypatch
    # The process-wide wall clock: ticket expiry reads it through every module.
    monkeypatch.setattr(time, 'time', lambda: NOW)
    try:
        yield store, db, rt, cfg
    finally:
        store._test_monkeypatch = None
        configure_store(InMemoryStore())


def _env_monkeypatch(env: Any) -> pytest.MonkeyPatch | None:
    found = getattr(env[0], '_test_monkeypatch', None)
    return found if isinstance(found, pytest.MonkeyPatch) else None


@pytest.fixture
def env(monkeypatch):
    with _env_context(monkeypatch) as built:
        yield built


def prepare(env, case=None, kind='settle', authorize=None, context=None):
    # authorize: more authorize_gateway_typed arguments (a leased one's id
    # and fast-path envelope), or others than these. context: what the ticket
    # says the request is, other than a chat completion that is not streamed.
    store, db, rt, cfg = env
    snapshot = billing.parse_snapshot(json.dumps(case['snapshot'] if case else WIRE['billing_snapshot']))
    first = snapshot.candidates[0]
    _seed_credit(store, 'ws-v1', 10**15)
    key = _make_key(store, 'ws-v1', limit=10**15)
    _, auth = store.authorize_gateway_typed(
        workspace_id='ws-v1', key_hash=key.hash, estimate=case.get('reservation_estimate_micro', 1) if case else 3,
        has_credit_candidate=True, reservation_usage_type='Credits', model_id=first.model_id,
        provider=first.provider, requested_model_id=first.model_id,
        candidate_model_ids=[c.model_id for c in snapshot.candidates], region='us-central1',
        endpoint_id=first.endpoint_id, candidate_endpoint_ids=[c.endpoint_id for c in snapshot.candidates],
        expires_at='2099-01-01T00:00:00Z',
        **{'idempotency_key': None, 'idempotency_fingerprint': None, **(authorize or {})},
    )
    assert auth is not None
    # Authorize primitive does not create an invocation nonce itself.
    auth.invocation_nonce = 'nonce-v1'
    context = billing.Eligibility(**(case['context'] if case else context or {}))
    projection = snapshot_projection(authorization=auth, snapshot=snapshot, requested=context,
                                    runtime=rt, settings=cfg, now=NOW)
    body = copy.deepcopy(WIRE)
    body.update(billing_snapshot=snapshot.model_dump(mode='json'), settlement_ticket=projection['settlement_ticket'],
                raw_usage=copy.deepcopy(case['raw_usage'] if case else WIRE['raw_usage']), observed=context.model_dump())
    body['terminal'].update(authorization_id=auth.id, generation_id=projection.get('generation_id',
        __import__('trusted_router.storage_models', fromlist=['generation_id_for_authorization']).generation_id_for_authorization(auth.id)),
        key_id=key.hash, snapshot_hash=projection['billing_snapshot_hash'],
        selected_endpoint=case['selected_endpoint'] if case else first.endpoint_id,
        route_type=context.route_type, streamed=context.streamed, terminal_kind=kind,
        usage=copy.deepcopy(case['expected_normalized_usage'] if case else WIRE['terminal']['usage']),
        charge_micro=(case['expected_charge_micro'] if case else 2) if kind == 'settle' else 0)
    return body, auth, key


class _PinnedClockProxy:
    """Follow an already-pinned settle module's clock live for unpinned peers."""

    def __init__(self, source: Any) -> None:
        self._source = source

    def monotonic(self) -> float:
        return float(self._source.time.monotonic())

    def __getattr__(self, name: str) -> Any:
        source_time = self._source.time
        if hasattr(source_time, name):
            return getattr(source_time, name)
        return getattr(time, name)


@contextmanager
def _injected_handler_time(monkeypatch: pytest.MonkeyPatch | None = None):
    """Spend call()'s handler and RPC budgets only on injected time, never runner load.

    conftest pins these modules for files in _SETTLE_HANDLER_BUDGET_FILES;
    guarding call() here covers callers imported from outside that list too.
    A module whose time attribute was already replaced keeps its clock, and any
    unpinned peer reads that pinned module's clock live for the call. When none
    of the three is pinned, a test that patches time.monotonic still drives
    every check through PassClock.

    Temporary pins are recorded in the test's function-scoped monkeypatch
    (passed explicitly or taken from env[0]) ahead of anything patched inside
    the call, so teardown restores the original module attributes instead of
    the temporary clock.
    """
    from trusted_router import async_settle_timing as timing
    from trusted_router import storage_gcp_async_settle, storage_gcp_io

    modules = (handler, storage_gcp_async_settle, storage_gcp_io)
    pinned = [module for module in modules if module.time is not time]
    unpinned = [module for module in modules if module.time is time]
    if not unpinned:
        yield
        return
    clock: Any
    if pinned:
        clock = _PinnedClockProxy(pinned[0])
    else:
        pass_clock = PassClock()
        if is_real_monotonic(time.monotonic):
            pass_clock.instant = time.monotonic()
        clock = pass_clock
    original_timing_monotonic = timing.monotonic
    pin_timing = handler in unpinned and is_real_monotonic(original_timing_monotonic)
    clock_monotonic = clock.monotonic
    mp = monkeypatch
    for module in unpinned:
        if mp is not None:
            mp.setattr(module, 'time', clock)
        else:
            module.time = clock
    if pin_timing:
        if mp is not None:
            mp.setattr(timing, 'monotonic', clock_monotonic)
        else:
            timing.monotonic = clock_monotonic
    try:
        yield clock
    finally:
        replaced: list[str] = []
        if pin_timing:
            if timing.monotonic is clock_monotonic:
                timing.monotonic = original_timing_monotonic
            elif mp is None:
                replaced.append('async_settle_timing.monotonic')
        for module in unpinned:
            if module.time is clock:
                module.time = time
            elif mp is None:
                replaced.append(f'{module.__name__}.time')
        if replaced:
            names = ', '.join(replaced)
            raise RuntimeError(
                f'{names} replaced inside _injected_handler_time() without a monkeypatch; '
                'pass monkeypatch=... so teardown cannot restore the temporary clock'
            )


def call(env, body, *, monkeypatch: pytest.MonkeyPatch | None = None, **kwargs):
    """Invoke the settle handler on one deterministic clock domain.

    Temporary clock pins are recorded in ``monkeypatch`` when given, or in the
    ``env`` fixture's monkeypatch attached to ``env[0]``. If a separate
    ``monkeypatch.context()`` replaces a settle clock inside ``call()``, pass
    that context as ``monkeypatch=...`` so its exit cannot revive the
    temporary clock until the outer fixture tears down.
    """
    active = monkeypatch if monkeypatch is not None else _env_monkeypatch(env)
    with _injected_handler_time(active):
        return handler.handle(json.dumps(body).encode(), kind=body['terminal']['terminal_kind'],
                              runtime=env[2], settings=env[3], started=handler.time.monotonic(), **kwargs)


def row_for(env, body):
    value = handler.parse(json.dumps(body).encode())
    claims = handler.verify(value, env[2], body['terminal']['terminal_kind'], NOW)
    return handler.intent(value, claims, handler.price(value))


def test_literal_wires():
    value = handler.parse(json.dumps(WIRE).encode())
    row = handler.intent(value, handler.verify(value, runtime(), 'settle', NOW), handler.price(value))
    assert json.loads(handler.response(row).body) == json.loads((ROOT/'pending_v1.json').read_text())
    for reason, response in json.loads((ROOT/'sync_required_v1.json').read_text()).items():
        assert json.loads(handler.sync_required(reason).body) == response


@pytest.mark.parametrize('bad', [b'\xef\xbb\xbf{}', b'{"x":1,"x":2}', b'[]', b'{}',
                                json.dumps(WIRE).replace('"input_tokens": 1', '"input_tokens": true').encode(),
                                json.dumps(WIRE).replace('"input_tokens": 1', '"input_tokens": 1.0').encode(),
                                json.dumps(WIRE).replace('"input_tokens": 1', '"input_tokens": 9223372036854775808').encode(),
                                json.dumps(WIRE).replace('"input_tokens": 1', '"input_tokens": 1,"input_tokens": 1').encode()])
def test_strict_parse(bad):
    with pytest.raises(HTTPException) as exc:
        handler.parse(bad)
    assert exc.value.status_code == 400


@pytest.mark.parametrize('wrong_journal', [False, True])
def test_secondary_serving_region_keeps_primary_journal_authority(env, wrong_journal):
    rt = env[2]
    rt.region, rt.journal_region = 'europe-west4', 'us-central1'
    body, _, _ = prepare(env)
    claims = verify_lookup_ticket(body['settlement_ticket'], [rt.signer.trusted], NOW).model_dump()
    assert claims['journal_region'] == 'us-central1'
    if wrong_journal:
        claims['journal_region'] = rt.region
        body['settlement_ticket'] = rt.signer.sign(claims, NOW)
        body['terminal']['journal_region'] = rt.region
        with pytest.raises(HTTPException) as exc:
            call(env, body)
        assert exc.value.status_code == 401
        assert not env[1].settle_outbox
    else:
        assert call(env, body).status_code == 202


def test_enqueue_batch_no_money(env, monkeypatch):
    body, auth, _ = prepare(env)
    db = env[1]
    before = copy.deepcopy(db.typed)
    batches = []
    original = _FakeTransaction.batch_update

    def record(self, statements, *args, **kwargs):
        result = original(self, statements, *args, **kwargs)
        batches.append((statements, result[1]))
        return result

    monkeypatch.setattr(_FakeTransaction, 'batch_update', record)
    response = call(env, body)
    assert response.status_code == 202
    assert db.typed == before
    assert len(batches) == 1
    statements, counts = batches[0]
    assert counts == [1, 0, 0, 1]
    assert [s[0].split()[2 if s[0].startswith('INSERT') else 1] for s in statements] == [
        'tr_settle_outbox', 'tr_gateway_authorization', 'tr_reservation', 'tr_reservation']
    row = db.settle_outbox[(auth.id, 'settle')]
    assert row['next_attempt_at'] == row['created_at']
    assert row['workspace_id'] == 'ws-v1' and row['async_version'] == 1
    assert row['attempts'] == 0 and row['terminal_at'] is None and row['lease_owner'] is None
    assert not db.reservations[auth.credit_reservation_id]['settled']
    assert db.last_timeout_secs <= .5
    assert db.transaction_tags[-1] == 'tr_async_settle_enqueue'


@pytest.mark.parametrize('change,code,reason', [
    ('valid', 202, None), ('signature', 401, None), ('hash', 400, None),
    ('charge', 409, None), ('identity', 401, None), ('route', 401, None),
    ('expired', 200, 'ticket_expired'), ('cohort', 200, 'unsupported_cohort'),
    ('health', 200, 'drain_unhealthy'), ('settled', 200, 'reservation_not_open'),
    ('missing', 200, 'reservation_not_open'), ('ineligible', 200, 'not_eligible'),
])
def test_handler_matrix(env, change, code, reason):
    body, auth, _ = prepare(env)
    if change == 'signature':
        body['settlement_ticket'] = 'invalid'
    if change == 'hash':
        body['billing_snapshot']['candidates'][0]['rates']['input_micro_per_million'] += 1
    if change == 'charge':
        body['terminal']['charge_micro'] += 1
    if change == 'identity':
        body['terminal']['workspace_id'] = 'other'
    if change == 'route':
        body['terminal']['streamed'] = True
    if change == 'cohort':
        body['observed']['tool_cost'] = True
    if change == 'health':
        env[2].admission.health = None
    if change == 'settled':
        env[1].reservations[auth.credit_reservation_id]['settled'] = True
    if change == 'missing':
        del env[1].reservations[auth.credit_reservation_id]
    if change in {'expired', 'ineligible'}:
        claims = verify_lookup_ticket(body['settlement_ticket'], [env[2].signer.trusted], NOW).model_dump()
        if change == 'expired':
            claims.update(iat=NOW-400, exp=NOW-100)  # 300 s lifetime, expired 100 s before NOW
        else:
            claims['async_eligible'] = False
        body['settlement_ticket'] = env[2].signer.sign(claims, claims['iat'])
    if code >= 400:
        with pytest.raises(HTTPException) as exc:
            call(env, body)
        assert exc.value.status_code == code
        if change == 'charge':
            assert exc.value.detail == json.loads((ROOT/'amount_conflict_v1.json').read_text())
    else:
        result = call(env, body)
        assert result.status_code == code
        if reason:
            assert json.loads(result.body)['data']['reason'] == reason
    if code != 202:
        assert not env[1].settle_outbox


def test_duplicate_conflict_expired_and_immutable(env):
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    original = copy.deepcopy(env[1].settle_outbox)
    assert json.loads(call(env, body).body)['data']['acceptance']['status'] == 'duplicate'
    changed = copy.deepcopy(body)
    changed['raw_usage']['input_tokens'] = 3
    changed['terminal']['usage'].update(uncached_input_tokens=3, total_prompt_tokens=3)
    changed['terminal']['charge_micro'] = 3
    with pytest.raises(HTTPException) as exc:
        call(env, changed)
    assert exc.value.status_code == 409 and env[1].settle_outbox == original
    claims = verify_lookup_ticket(body['settlement_ticket'], [env[2].signer.trusted], NOW).model_dump()
    claims.update(iat=NOW-400, exp=NOW-100)  # 300 s lifetime, expired 100 s before NOW
    body['settlement_ticket'] = env[2].signer.sign(claims, claims['iat'])
    with pytest.raises(ValueError):
        verify_ticket(body['settlement_ticket'], [env[2].signer.trusted], claims, NOW)
    assert call(env, body).status_code == 202
    row = row_for(env, body)
    row.actual_cost_micro = 999
    _outbox(env[0]).enqueue(row)
    assert env[1].settle_outbox[(auth.id, 'settle')]['actual_cost_micro'] == 2



@pytest.mark.parametrize('stored', ['payload', 'legacy'])
def test_finish_refuses_a_row_its_stored_intent_no_longer_matches(env, stored):
    """finish() reads the stored intent again before it applies. One whose
    payload, or whose async version, no longer matches the row it was handed
    (a write between its caller's read and its own) is refused with a 409,
    and nothing is applied."""
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    row = row_for(env, body)
    if stored == 'payload':
        row = dataclasses.replace(row, payload_hash='different')
    else:
        env[1].settle_outbox[(auth.id, 'settle')]['async_version'] = None
    original = copy.deepcopy(env[1].settle_outbox)
    with pytest.raises(HTTPException) as exc:
        handler.finish(row, _outbox(env[0]), surface='combined')
    assert exc.value.status_code == 409 and env[1].settle_outbox == original
    assert not env[0].get_gateway_authorization(auth.id).settled

@pytest.mark.parametrize('kind', ['settle', 'refund'])
def test_drain_and_status_ownership(env, kind):
    body, auth, key = prepare(env, kind=kind)
    assert call(env, body).status_code == 202
    principal = SimpleNamespace(workspace=SimpleNamespace(id='ws-v1'), api_key=key)
    sid = auth.id + '.' + kind
    assert status(sid, principal)['data']['trusted_router_settlement']['settlement_status'] == 'pending'
    for ws, owner in [('other', key), ('ws-v1', SimpleNamespace(hash='other'))]:
        with pytest.raises(HTTPException) as exc:
            status(sid, SimpleNamespace(workspace=SimpleNamespace(id=ws), api_key=owner))
        assert exc.value.status_code == 404
    result = _drain_async()
    assert result['outcomes'] == {'settled_now': 1}
    view = status(sid, principal)['data']['trusted_router_settlement']
    assert view['settlement_status'] == ('settled' if kind == 'settle' else 'refunded')
    assert view['cost_microdollars'] == (2 if kind == 'settle' else 0)
    assert view['poll_after_ms'] is None
    assert call(env, body).status_code == 200
    row = _outbox(env[0]).get(auth.id, kind)
    assert row.payload_hash and row.snapshot_hash and row.settle_body is None


@pytest.mark.parametrize('header', [None, 'async-v1', 'sync'])
@pytest.mark.parametrize('enabled', [False, True])
def test_dispatch_before_legacy_parser(env, header, enabled, monkeypatch, shadow_deadline_clock):
    from trusted_router import storage_gcp_async_settle
    from trusted_router.routes import settlements

    # This checks dispatch, not runner scheduling latency. Keep the fake store
    # in one clock domain without freezing the event loop or its timeout tests.
    for module in (handler, settlements, storage_gcp_async_settle):
        monkeypatch.setattr(module, 'time', shadow_deadline_clock)
    body, _, _ = prepare(env)
    cfg = settings(settle_outbox_enabled=True)
    env[0].trust_settings = cfg
    cfg.async_settle_enabled = enabled
    cfg.async_settle_protection = enabled
    client = _client(cfg)
    client.app.state.async_settle = env[2]
    result = client.post('/v1/internal/gateway/settle', content=json.dumps(body),
                         headers={'X-TR-Settlement-Mode': header} if header else {})
    expected = (202 if header == 'async-v1' else 200) if header and enabled else 400
    assert result.status_code == expected, result.text


@pytest.mark.parametrize('admission', [False, True], ids=['rollback', 'both-on'])
@pytest.mark.parametrize('mode,accepted', [('sync', True), ('sync', False), ('async-v1', False)],
                         ids=['sync-accepted', 'sync-fresh', 'async-fresh'])
def test_snapshot_dispatch_after_admission_rollback(env, monkeypatch, admission, mode, accepted):
    from trusted_router.services import settle_outbox_apply

    body, auth, key = prepare(env)  # Issue the ticket while both flags are on.
    store, db, rt, cfg = env
    client = _client(cfg)
    client.app.state.async_settle = rt
    if accepted:
        result = client.post('/v1/internal/gateway/settle', json=body,
                             headers={'X-TR-Settlement-Mode': 'async-v1'})
        assert result.status_code == 202, result.text
    cfg.async_settle_enabled = admission
    assert cfg.async_settle_protection
    # Recovery must retain the signed price even after catalog removal.
    monkeypatch.setattr(settle_outbox_apply, 'endpoint_for_id', lambda _: None)
    before = copy.deepcopy((db.typed, db.gateway_authorizations, db.reservations, db.settle_outbox))
    result = client.post('/v1/internal/gateway/settle', json=body,
                         headers={'X-TR-Settlement-Mode': mode})
    if mode == 'async-v1':
        if admission:
            assert result.status_code == 202, result.text
            assert result.json()['data']['acceptance']['status'] == 'accepted'
            assert db.settle_outbox[(auth.id, 'settle')]['actual_cost_micro'] == 2
            assert (db.typed, db.gateway_authorizations, db.reservations) == before[:3]
        else:
            assert result.status_code == 200, result.text
            assert result.json() == json.loads((ROOT/'sync_required_v1.json').read_text())['disabled']
            assert (db.typed, db.gateway_authorizations, db.reservations, db.settle_outbox) == before
        return
    assert result.status_code == 200, result.text
    view = result.json()['data']['trusted_router_settlement']
    assert view['settlement_status'] == 'settled' and view['cost_microdollars'] == 2
    assert _typed_credit(db, 'ws-v1')['total_usage'] == 2
    assert _typed_key(db, key.hash)['usage'] == 2
    assert db.reservations[auth.credit_reservation_id]['actual_micro'] == 2
    settled = store.get_gateway_authorization(auth.id)
    assert store.get_generation(settled.finalized_generation_id).total_cost_microdollars == 2
    if accepted:
        assert db.settle_outbox[(auth.id, 'settle')]['status'] == 'done'
    else:
        assert not db.settle_outbox


SUPPORTED = [c for c in CASES if c['expected_exclusion'] is None]


@pytest.mark.parametrize('case', SUPPORTED, ids=lambda c: c['name'])
@pytest.mark.parametrize('finalizer', ['drain', 'sync'])
def test_billing_matrix_enqueue_drain_and_sync_fallback(env, case, monkeypatch, finalizer):
    body, auth, key = prepare(env, case)
    assert call(env, body).status_code == 202
    # Frozen apply must survive catalog removal or arbitrary new prices.
    from trusted_router.services import settle_outbox_apply
    monkeypatch.setattr(settle_outbox_apply, 'endpoint_for_id', lambda _: None)
    assert call(env, body).status_code == 202
    if finalizer == 'drain':
        assert _drain_async()['outcomes'] == {'settled_now': 1}
    assert call(env, body, synchronous=True).status_code == 200
    assert _drain_async()['outcomes'] == {}
    expected = case['expected_charge_micro']
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == expected
    assert _typed_key(env[1], key.hash)['usage'] == expected
    assert env[1].reservations[auth.credit_reservation_id]['actual_micro'] == expected
    settled = env[0].get_gateway_authorization(auth.id)
    generation = env[0].get_generation(settled.finalized_generation_id)
    assert generation.total_cost_microdollars == expected
    assert generation.tokens_prompt == case['expected_normalized_usage']['total_prompt_tokens']
    # The request states no timing, so its record states none either.
    assert generation.elapsed_milliseconds is None and generation.speed_tokens_per_second == 0
    assert call(env, body).status_code == 200


def test_drain_queues_a_benchmark_with_no_timing(env):
    from clickhouse.benchmark_rows import normalise
    from trusted_router.storage_gcp_analytics_outbox import SpannerAnalyticsOutbox

    env[0].generation_store._analytics_outbox = SpannerAnalyticsOutbox(env[1], env[0]._param_types)
    body, _, _ = prepare(env, SUPPORTED[0])
    assert call(env, body).status_code == 202
    assert _drain_async()['outcomes'] == {'settled_now': 1}
    [row] = env[1].analytics_outbox
    sample = normalise(json.loads(row['payload']))
    assert sample is not None and sample['output_tokens'] > 0
    assert sample['elapsed_milliseconds'] is None and sample['speed_tokens_per_second'] is None


@pytest.mark.parametrize('elapsed', ['runner', 'injected'])
def test_one_drain_pass_budget_is_spent_only_by_injected_time(env, monkeypatch, elapsed):
    """Runner load cannot end a helper pass before it claims; injected time can.

    On main's CI run 47524385283 a stalled shard worker outlasted the 2 s pass
    budget inside _drain_async, and the billing matrix's drain found no outcome.
    """
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    original = settle_outbox_worker._observed_slot
    injected = [0.0]

    def stall(*args):
        if elapsed == 'runner':
            time.sleep(.05)  # Real time, ten times the pass budget below.
        else:
            injected[0] += 1
        return original(*args)

    with monkeypatch.context() as patch:
        patch.setattr(settle_outbox_worker, '_observed_slot', stall)
        if elapsed == 'injected':
            patch.setattr(time, 'monotonic', lambda: injected[0])
        outcomes = _drain_async(budget=.005)['outcomes']
    if elapsed == 'runner':
        assert outcomes == {'settled_now': 1}
    else:
        # As in production, the exhausted pass leaves the row to the next one.
        assert outcomes == {}
        assert env[1].settle_outbox[(auth.id, 'settle')]['status'] == 'pending'
        assert _drain_async()['outcomes'] == {'settled_now': 1}


def test_admission_miss_rolls_back(env):
    body, auth, _ = prepare(env)
    row = row_for(env, body)
    env[1].reservations[auth.credit_reservation_id]['settled'] = True
    before = copy.deepcopy(env[1].gateway_authorizations)
    with pytest.raises(ReservationNotOpen):
        enqueue(_outbox(env[0]), row, handler.time.monotonic()+.5)
    assert not env[1].settle_outbox
    assert before == env[1].gateway_authorizations


@pytest.mark.parametrize('winner', ['reaper', 'sync'])
@pytest.mark.parametrize('boundary', range(6))
def test_interleaving_sweep(env, monkeypatch, winner, boundary):
    """Competing commit before callback, after each statement, and before commit.

    The fake validates reservation versions at commit. A loser retries its
    complete batch, then the atomic still-open count rolls the INSERT back.
    """
    from trusted_router.storage_gcp_authorize import settle_atomic
    body, auth, _ = prepare(env)
    row = row_for(env, body)
    db = env[1]
    original_update = _FakeTransaction.execute_update
    original_commit = db._try_commit
    fired = False
    count = 0

    def compete():
        nonlocal fired
        if fired:
            return
        fired = True
        result = settle_atomic(db, env[0]._param_types, reservation_id=auth.credit_reservation_id,
                               actual_micro=7 if winner == 'sync' else 0,
                               settled_usage_type='Credits', success=winner == 'sync',
                               guard_outbox=winner == 'reaper', outbox_available=True)
        assert result['outcome'] == 'settled'

    def update(self, sql, *args, **kwargs):
        nonlocal count
        result = original_update(self, sql, *args, **kwargs)
        if not fired:
            count += 1
            if count == boundary:
                compete()
        return result

    def commit(tx):
        if boundary == 5:
            compete()
        return original_commit(tx)

    monkeypatch.setattr(_FakeTransaction, 'execute_update', update)
    monkeypatch.setattr(db, '_try_commit', commit)
    if boundary == 0:
        compete()
    with pytest.raises(ReservationNotOpen):
        enqueue(_outbox(env[0]), row, handler.time.monotonic()+.5)
    assert fired and not db.settle_outbox
    assert db.reservations[auth.credit_reservation_id]['actual_micro'] == (7 if winner == 'sync' else 0)
    assert _typed_credit(db, 'ws-v1')['total_usage'] == (7 if winner == 'sync' else 0)


def test_enqueue_wins_reaper_and_legacy_fence(env):
    from trusted_router.storage_gcp_authorize import settle_atomic
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    for reaper in [False, True]:
        result = settle_atomic(env[1], env[0]._param_types, reservation_id=auth.credit_reservation_id,
                               actual_micro=900, settled_usage_type='Credits', success=not reaper,
                               guard_outbox=reaper, outbox_available=True, async_fence=True)
        assert result['outcome'] != 'settled'
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 0
    assert _drain_async()['outcomes'] == {'settled_now': 1}
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 2


def test_budget_includes_admission_and_retries(env, monkeypatch):
    body, _, _ = prepare(env)
    clock = [50.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    admission = env[2].admission.eligible

    def slow(*args):
        result = admission(*args)
        clock[0] += .51
        return result

    monkeypatch.setattr(env[2].admission, 'eligible', slow)
    with pytest.raises(HTTPException) as exc:
        handler.handle(json.dumps(body).encode(), kind='settle', runtime=env[2],
                       settings=env[3], started=50.0)
    assert exc.value.status_code == 503
    assert not env[1].settle_outbox


def test_unknown_commit_retry_same_identity(env, monkeypatch):
    from google.api_core.exceptions import DeadlineExceeded
    body, auth, _ = prepare(env)
    run = env[1].run_in_transaction
    calls = []

    def lost(fn, **kwargs):
        calls.append(kwargs)
        result = run(fn, **kwargs)
        if len(calls) == 1:
            raise DeadlineExceeded('lost commit reply')
        return result

    monkeypatch.setattr(env[1], 'run_in_transaction', lost)
    result = call(env, body)
    assert result.status_code == 202
    assert len(calls) == 2
    assert list(env[1].settle_outbox) == [(auth.id, 'settle')]
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 0


def test_expired_snapshot_sync_fallback_without_pending_acceptance(env):
    body, auth, _ = prepare(env)
    claims = verify_lookup_ticket(body['settlement_ticket'], [env[2].signer.trusted], NOW).model_dump()
    claims.update(iat=NOW-400, exp=NOW-100)  # 300 s lifetime, expired 100 s before NOW
    body['settlement_ticket'] = env[2].signer.sign(claims, claims['iat'])
    assert call(env, body, synchronous=True).status_code == 200
    assert not env[1].settle_outbox
    assert env[1].reservations[auth.credit_reservation_id]['actual_micro'] == 2


@pytest.mark.parametrize('finalizer', ['snapshot_settle', 'drain'])
def test_the_frozen_apply_carries_its_retention_stamps_ahead_of_the_counter_tail(
    env: tuple[Any, Any, Any, Any], monkeypatch: pytest.MonkeyPatch, finalizer: str,
) -> None:
    """Both callers of the frozen apply: the stamps ride in the batch with the
    counter tail, ahead of the credit lock, and nothing follows the tail in
    that transaction before its commit (tests/test_settle_fence_retention_fold.py)."""
    from tests.settle_release_lock_trace import LOCK
    from tests.settle_retention_fold_trace import AUTHORIZATION_STAMP, RESERVATION_STAMP

    body, auth, key = prepare(env)
    if finalizer == 'drain':
        assert call(env, body).status_code == 202
    batches: list[tuple[Any, list[str]]] = []
    original = _FakeTransaction.batch_update

    def batch(tx: Any, statements: Any, **kwargs: Any) -> Any:
        batches.append((tx, [statement[0] for statement in statements]))
        return original(tx, statements, **kwargs)

    monkeypatch.setattr(_FakeTransaction, 'batch_update', batch)
    if finalizer == 'drain':
        assert _drain_async()['outcomes'] == {'settled_now': 1}
    else:
        assert call(env, body, synchronous=True).status_code == 200
    folded = [(tx, sqls) for tx, sqls in batches if any(sql.startswith(LOCK) for sql in sqls)]
    assert len(folded) == 1
    tx, sqls = folded[0]
    lock = next(index for index, sql in enumerate(sqls) if sql.startswith(LOCK))
    assert sqls[lock - 2].startswith(AUTHORIZATION_STAMP) and sqls[lock - 1].startswith(RESERVATION_STAMP)
    assert [sqls for other, sqls in batches if other is tx] == [sqls]
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 2 and _typed_key(env[1], key.hash)['usage'] == 2
    # Retention is armed either way: by the stamps for the snapshot settle,
    # which has no intent, and by the drain's done-mark after its apply.
    assert env[1].reservations[auth.credit_reservation_id]['terminal_at'] is not None
    assert env[1].gateway_authorizations[auth.id]['terminal_at'] is not None


@pytest.mark.parametrize('winner', ['reaper', 'sync'])
@pytest.mark.parametrize('first_commit', ['enqueue', 'terminal'])
def test_concurrent_enqueue_vs_terminal(env, winner, first_commit, monkeypatch):
    monkeypatch.setattr(time, 'monotonic', lambda: 10.0)
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from trusted_router.storage_gcp_authorize import settle_atomic
    body, auth, _ = prepare(env)
    row = row_for(env, body)
    env[1]._ready_barrier = threading.Barrier(2)
    role = threading.local()
    committed = threading.Event()
    original_commit = env[1]._try_commit

    # Both transactions stage their writes before the barrier releases. Exercise
    # both serializations instead of letting thread scheduling choose coverage.
    def commit(tx):
        if role.name != first_commit:
            assert committed.wait(timeout=10), 'competing transaction did not commit'
        result = original_commit(tx)
        if role.name == first_commit:
            assert result, 'the first staged transaction must win its commit'
            committed.set()
        return result

    monkeypatch.setattr(env[1], '_try_commit', commit)

    def accept():
        role.name = 'enqueue'
        try:
            enqueue(_outbox(env[0]), row, handler.time.monotonic()+.5)
            return True
        except ReservationNotOpen:
            return False

    def compete():
        role.name = 'terminal'
        return settle_atomic(env[1], env[0]._param_types, reservation_id=auth.credit_reservation_id,
                             actual_micro=9, settled_usage_type='Credits', success=winner == 'sync',
                             guard_outbox=winner == 'reaper', outbox_available=True,
                             async_fence=env[3].async_settle_protection)

    with ThreadPoolExecutor(2) as pool:
        accepting, terminal = pool.submit(accept), pool.submit(compete)
        accepted, result = accepting.result(), terminal.result()
    assert accepted == (first_commit == 'enqueue')
    assert accepted == bool(env[1].settle_outbox)
    assert accepted == (result['outcome'] != 'settled')
    assert not accepted or not env[1].reservations[auth.credit_reservation_id]['settled']
    assert _typed_credit(env[1], 'ws-v1')['reserved'] == (3 if accepted else 0)
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == (9 if not accepted and winner == 'sync' else 0)
    env[1]._ready_barrier = None


def test_mark_park_never_rewrites_async_metadata(env):
    body, auth, _ = prepare(env)
    call(env, body)
    outbox = _outbox(env[0])
    frozen = outbox.get(auth.id, 'settle')
    claimed = outbox.claim_shard(shard=env[1].settle_outbox[(auth.id, 'settle')]['queue_shard'], lease_seconds=30)[0]
    keys = ('actual_cost_micro', 'payload_hash', 'snapshot_hash', 'workspace_id', 'settle_body')
    assert not outbox.park(auth.id, 'settle', lease_owner='stale', retry_after_seconds=1, note='test')
    assert outbox.mark(auth.id, 'settle', done=True, lease_owner='stale') is None
    assert outbox.park(auth.id, 'settle', lease_owner=claimed.lease_owner, retry_after_seconds=1, note='test')
    after = outbox.get(auth.id, 'settle')
    assert all(getattr(frozen, k) == getattr(after, k) for k in keys)
    assert outbox.mark(auth.id, 'settle', done=False, force_dead=True) == 'dead'
    assert handler.settlement(outbox.get(auth.id, 'settle'))['settlement_status'] == 'pending'


def test_header_authentication_unchanged(env):
    body, _, _ = prepare(env)
    cfg = settings(settle_outbox_enabled=True, internal_gateway_token='secret')  # noqa: S106 - test credential
    client = _client(cfg)
    client.app.state.async_settle = env[2]
    result = client.post('/v1/internal/gateway/settle', json=body,
                         headers={'X-TR-Settlement-Mode': 'async-v1'})
    assert result.status_code == 401
    assert not env[1].settle_outbox


def test_late_commit_does_not_silently_extend_handoff(env, monkeypatch):
    body, auth, _ = prepare(env)
    clock = [10.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    run = env[1].run_in_transaction

    def late(*args, **kwargs):
        result = run(*args, **kwargs)
        clock[0] += .51
        return result

    monkeypatch.setattr(env[1], 'run_in_transaction', late)
    with pytest.raises(HTTPException) as exc:
        handler.handle(json.dumps(body).encode(), kind='settle', runtime=env[2],
                       settings=env[3], started=10.0)
    assert exc.value.status_code == 503
    assert list(env[1].settle_outbox) == [(auth.id, 'settle')]


@pytest.mark.parametrize('admission', [True, False])
@pytest.mark.parametrize('outbox_enabled', [True, False])
@pytest.mark.parametrize('kind', ['settle', 'refund'])
def test_legacy_retry_preserves_accepted_amount(env, monkeypatch, outbox_enabled, kind, admission):
    from tests.test_billing_snapshot import endpoint_from_candidate
    from trusted_router.catalog_data import Model
    from trusted_router.routes.internal import gateway
    from trusted_router.schemas import GatewaySettleRequest

    body, auth, _ = prepare(env)
    call(env, body)
    endpoint = endpoint_from_candidate(body['billing_snapshot']['candidates'][0])
    monkeypatch.setattr(gateway, 'endpoint_for_id', lambda _: endpoint)
    monkeypatch.setitem(gateway.MODELS, endpoint.model_id, Model(
        id=endpoint.model_id, name='retry', provider=endpoint.provider,
        context_length=1_000_000, prepaid_available=True))
    cfg = settings(settle_outbox_enabled=outbox_enabled)
    cfg.async_settle_enabled = admission
    env[0].trust_settings = cfg
    # Refresh must remain immutable even before the legacy claim fence runs.
    changed = row_for(env, body)
    changed.actual_cost_micro = 100
    _outbox(env[0]).enqueue(changed)
    assert env[1].settle_outbox[(auth.id, 'settle')]['actual_cost_micro'] == 2
    result = gateway._settle_gateway_authorization(
        GatewaySettleRequest(authorization_id=auth.id, selected_endpoint=endpoint.id,
                             actual_input_tokens=100, actual_output_tokens=100),
        success=kind == 'settle', settings=cfg)
    assert result['data']['cost_microdollars'] == 2
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 2
    assert env[1].settle_outbox[(auth.id, 'settle')]['actual_cost_micro'] == 2


def test_literal_duplicate_and_conflict(env, monkeypatch):
    value = handler.parse(json.dumps(WIRE).encode())
    row = handler.intent(value, handler.verify(value, runtime(), 'settle', NOW), 2)
    monkeypatch.setattr(type(env[0]), 'get_gateway_authorization', lambda self, _: None)
    assert json.loads(handler.response(row, duplicate=True).body) == json.loads((ROOT/'duplicate_v1.json').read_text())
    body, _, _ = prepare(env)
    call(env, body)
    body['terminal']['charge_micro'] = 3
    body['raw_usage']['input_tokens'] = 3
    body['terminal']['usage'].update(uncached_input_tokens=3, total_prompt_tokens=3)
    with pytest.raises(HTTPException) as exc:
        call(env, body)
    assert exc.value.detail == json.loads((ROOT/'conflict_v1.json').read_text())


@pytest.mark.parametrize('kind', ['settle', 'refund'])
def test_literal_status_and_timestamps(env, monkeypatch, kind):
    from trusted_router import storage_gcp_async_settle, storage_gcp_settle_outbox
    stamp = '2026-10-06T00:00:00Z'
    monkeypatch.setattr(storage_gcp_async_settle, '_iso_now', lambda: stamp)
    monkeypatch.setattr(storage_gcp_settle_outbox, '_iso_now', lambda: stamp)
    import datetime as dt

    from trusted_router.services import settle_outbox_worker
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    # Warm apply checks lease expiry against UTC, so pin both clocks.
    monkeypatch.setattr(settle_outbox_worker, 'dt', SimpleNamespace(datetime=Clock, UTC=dt.UTC))
    body, auth, key = prepare(env, kind=kind)
    call(env, body)
    principal = SimpleNamespace(workspace=SimpleNamespace(id='ws-v1'), api_key=key)
    for completed in (False, True):
        if completed:
            _drain_async()
        view = status(auth.id+'.'+kind, principal)
        literal = json.loads(json.dumps(view).replace(auth.id, 'auth-v1'))
        state = ('settled' if kind == 'settle' else 'refunded') if completed else 'pending'
        if state == 'pending' and kind == 'refund':
            assert literal['data']['trusted_router_settlement']['cost_microdollars'] == 0
        else:
            assert literal == json.loads((ROOT/f'status_{state}_v1.json').read_text())


@pytest.mark.parametrize('denial,reason', [('cap', 'cap_exceeded'), ('tier', 'not_eligible'),
                                         ('tier1_cap', 'cap_exceeded'),
                                         ('read', 'admission_stale'), ('stale', 'admission_stale')])
def test_admission_reason_matrix(env, denial, reason):
    from trusted_router.services.async_settle import Admission, DrainHealth
    body, _, _ = prepare(env)
    cache = env[2].admission
    if denial == 'cap':
        cache.entries['ws-v1'] = (10, Admission(100_000_001, 2))
    elif denial == 'tier':
        cache.entries['ws-v1'] = (10, Admission(0, 0))
    elif denial == 'tier1_cap':
        cache.entries['ws-v1'] = (10, Admission(100_001, 1))
    elif denial == 'read':
        cache.entries['ws-v1'] = (10, None)
    else:
        cache.health = DrainHealth(0, 0)
    result = json.loads(call(env, body).body)
    assert result['data']['reason'] == reason
    assert not env[1].settle_outbox


def test_sibling_refund_reports_charge_winner(env):
    body, auth, key = prepare(env)
    call(env, body)
    refund = copy.deepcopy(body)
    refund['terminal'].update(terminal_kind='refund', charge_micro=0)
    call(env, refund)
    # Establish the charge winner explicitly: warm slots do not impose the
    # legacy batch's global insertion order across shards.
    shard = env[1].settle_outbox[(auth.id, 'settle')]['queue_shard']
    assert _drain_async(limit=1, start_shard=shard, concurrency=1)['outcomes'] == {'settled_now': 1}
    _drain_async()
    view = status(auth.id+'.refund', SimpleNamespace(
        workspace=SimpleNamespace(id='ws-v1'), api_key=key))['data']['trusted_router_settlement']
    assert view['settlement_status'] == 'settled'
    assert view['cost_microdollars'] == 2 and view['review_required'] is True
    assert env[1].settle_outbox[(auth.id, 'refund')]['actual_cost_micro'] == 0


def test_sync_fallback_does_not_impersonate_worker_lease(env):
    body, auth, _ = prepare(env)
    call(env, body)
    outbox = _outbox(env[0])
    claimed = outbox.claim_shard(shard=env[1].settle_outbox[(auth.id, 'settle')]['queue_shard'], lease_seconds=30)[0]
    assert call(env, body, synchronous=True).status_code == 200
    row = outbox.get(auth.id, 'settle')
    assert row.lease_owner == claimed.lease_owner and row.status == 'pending'
    assert outbox.mark(auth.id, 'settle', done=True, lease_owner=claimed.lease_owner) == 'done'


@pytest.mark.parametrize(
    ('outcome_kind', 'expected_reason', 'expected_frontdoor_failed'),
    [
        ('lease_recorded', 'lease_recorded', False),
        ('undecided', 'finish_unconfirmed', False),
        ('frontdoor_failed', 'finish_unconfirmed', True),
    ],
)
def test_sync_undecided_leased_intent_is_retryable_and_writes_no_row(
    env, monkeypatch, caplog, outcome_kind, expected_reason, expected_frontdoor_failed,
):
    # The shape of a sync settle whose fast-path terminal the front door has
    # not decided: the frozen apply is undecided and no router outbox row is
    # durable (the sync path enqueues no row, even when the fast path already
    # acknowledged `recorded` for the lease to decide), so the answer is the
    # retryable 503 and no log line may claim the intent was parked for the
    # drain. Only a `recorded` answer yields `lease_recorded`; every other
    # pending outcome stays `finish_unconfirmed`.
    from trusted_router.services import settle_outbox_apply as apply_mod

    outcomes = {
        'lease_recorded': apply_mod.LeaseRecordedOutcome(apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED),
        'undecided': apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED,
        'frontdoor_failed': apply_mod.FrontDoorFailedOutcome(apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED),
    }
    outcome = outcomes[outcome_kind]
    assert outcome == apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED
    assert isinstance(outcome, apply_mod.LeaseRecordedOutcome) is (outcome_kind == 'lease_recorded')
    assert isinstance(outcome, apply_mod.FrontDoorFailedOutcome) is expected_frontdoor_failed

    body, auth, _ = prepare(env)
    real_apply = apply_mod.apply_frozen_settle
    monkeypatch.setattr(apply_mod, 'apply_frozen_settle', lambda row: outcome)
    caplog.set_level('INFO', logger='trusted_router.services')
    with pytest.raises(HTTPException) as raised:
        call(env, body, synchronous=True)
    assert raised.value.status_code == 503
    assert raised.value.headers == {'Retry-After': '1'}
    assert isinstance(raised.value, ExpectedHTTPException)
    assert isinstance(raised.value, handler.SettleFrontDoorFailed) is expected_frontdoor_failed
    assert not env[1].settle_outbox
    messages = [r.getMessage() for r in caplog.records]
    assert f'async_settle.unavailable reason={expected_reason}' in messages
    assert f'metric=async_settle_unavailable reason={expected_reason} value=1' in messages
    assert not any('parked undecided leased intent' in m for m in messages)
    assert any(m.startswith('settle outbox did not park undecided leased intent: ')
               and f'authorization_id={auth.id} ' in m for m in messages)
    # The caller's retry of the same identity decides it, once.
    monkeypatch.setattr(apply_mod, 'apply_frozen_settle', real_apply)
    assert call(env, body, synchronous=True).status_code == 200
    assert env[1].reservations[auth.credit_reservation_id]['actual_micro'] == 2
    assert not env[1].settle_outbox


@pytest.mark.parametrize('outcome_name', ['PARK_TYPED_UNAVAILABLE', 'ACTIVITY_PENDING', 'ERROR'])
def test_sync_other_pending_outcomes_stay_finish_unconfirmed(env, monkeypatch, caplog, outcome_name):
    from trusted_router.services import settle_outbox_apply as apply_mod

    body, _, _ = prepare(env)
    monkeypatch.setattr(apply_mod, 'apply_frozen_settle', lambda row: getattr(apply_mod.ApplyOutcome, outcome_name))
    caplog.set_level('INFO', logger='trusted_router.services')
    with pytest.raises(HTTPException) as raised:
        call(env, body, synchronous=True)
    assert raised.value.status_code == 503
    assert raised.value.headers == {'Retry-After': '1'}
    assert not isinstance(raised.value, handler.SettleFrontDoorFailed)
    messages = [r.getMessage() for r in caplog.records]
    assert 'async_settle.unavailable reason=finish_unconfirmed' in messages
    assert 'metric=async_settle_unavailable reason=finish_unconfirmed value=1' in messages


def test_sync_aged_or_other_leased_undecided_stays_finish_unconfirmed(env, monkeypatch, caplog):
    from tests.test_fastpath_frontdoor import _Door, _transport
    from trusted_router.routes.internal import gateway
    from trusted_router.services import fastpath_frontdoor as fd
    from trusted_router.services import settle_outbox_apply as apply_mod

    _, db, _, cfg = env
    cfg.fastpath_pilot_workspaces = 'ws-v1'
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = 'ws-v1'
    cfg.parse_fastpath_overlap_workspaces()
    body, auth, _ = prepare(env, authorize=LEASED)
    door = _Door({'/v1/settle': {'Status': 'recorded', 'Kind': '', 'Charge': 0, 'Outcome': '',
                                 'Cost': 0, 'CostKnown': False}})
    client = fd.FrontDoorClient(lambda _budget: ('10.0.0.1:8080',), timeout_seconds=60.0,
                                clock=lambda: 0.0, transport=_transport({'10.0.0.1:8080': door}))
    monkeypatch.setattr(gateway, '_fastpath_front_door', lambda _s: client)

    # Fresh recorded answer -> lease_recorded.
    caplog.set_level('INFO', logger='trusted_router.services')
    with pytest.raises(HTTPException) as fresh:
        call(env, body, synchronous=True)
    assert fresh.value.status_code == 503
    assert 'async_settle.unavailable reason=lease_recorded' in [r.getMessage() for r in caplog.records]

    # Other undecided front-door answers (explicit pending, closed with pending
    # or empty outcome) stay finish_unconfirmed.
    for answer in (
        {'Status': 'pending', 'Kind': '', 'Charge': 0, 'Outcome': '', 'Cost': 0, 'CostKnown': False},
        {'Status': 'settled', 'Kind': '', 'Charge': 0, 'Outcome': 'pending', 'Cost': 0, 'CostKnown': False},
        {'Status': 'settled', 'Kind': '', 'Charge': 0, 'Outcome': '', 'Cost': 0, 'CostKnown': False},
    ):
        door.answers['/v1/settle'] = answer
        caplog.clear()
        with pytest.raises(HTTPException) as other:
            call(env, body, synchronous=True)
        assert other.value.status_code == 503
        assert 'async_settle.unavailable reason=finish_unconfirmed' in [r.getMessage() for r in caplog.records]

    # An aged existing outbox row (> 3h) returns LeasedUndecidedExpiredOutcome
    # (which equals ApplyOutcome.ERROR, not LeaseRecordedOutcome), so finish
    # keeps reporting finish_unconfirmed, keeps attempts unchanged, writes the
    # over-three-hours note, and alerts once.
    from trusted_router.services import settle_outbox_drain as drain_mod

    alerts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(drain_mod, 'ops_alert', lambda *a, **kw: alerts.append((a, kw)))
    assert call(env, body).status_code == 202
    db.settle_outbox[(auth.id, 'settle')]['created_at'] = '2020-01-01T00:00:00Z'
    door.answers['/v1/settle'] = {'Status': 'recorded', 'Kind': '', 'Charge': 0, 'Outcome': '',
                                  'Cost': 0, 'CostKnown': False}
    row = _outbox(env[0]).get(auth.id, 'settle')
    assert row is not None
    aged_outcome = apply_mod.apply_frozen_settle(row)
    assert aged_outcome == apply_mod.ApplyOutcome.ERROR
    assert isinstance(aged_outcome, apply_mod.LeasedUndecidedExpiredOutcome)
    assert not isinstance(aged_outcome, apply_mod.LeaseRecordedOutcome)
    caplog.clear()
    with pytest.raises(HTTPException) as aged:
        call(env, body, synchronous=True)
    assert aged.value.status_code == 503
    assert 'async_settle.unavailable reason=finish_unconfirmed' in [r.getMessage() for r in caplog.records]
    persisted = db.settle_outbox[(auth.id, 'settle')]
    assert persisted['status'] == 'pending'
    assert persisted['attempts'] == 0
    assert persisted['last_error'] == 'fast path undecided for over three hours'
    assert len(alerts) == 1
    assert alerts[0][1]['fingerprint'] == ['settle-outbox', 'undecided-lease']

    # A second sync retry keeps attempts unchanged and does not send a second alert.
    with pytest.raises(HTTPException) as aged_again:
        call(env, body, synchronous=True)
    assert aged_again.value.status_code == 503
    assert db.settle_outbox[(auth.id, 'settle')]['attempts'] == 0
    assert len(alerts) == 1


def test_sync_leased_settle_won_refund_records_and_answers_refund(env, monkeypatch):
    from tests.test_fastpath_frontdoor import _Door, _transport
    from trusted_router.routes.internal import gateway
    from trusted_router.services import fastpath_frontdoor as fd

    store, db, _, cfg = env
    cfg.fastpath_pilot_workspaces = 'ws-v1'
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = 'ws-v1'
    cfg.parse_fastpath_overlap_workspaces()
    body, auth, _ = prepare(env, authorize=LEASED)
    door = _Door({'/v1/settle': {'Status': 'won', 'Kind': 'refund', 'Charge': 0, 'Outcome': '',
                                 'Cost': 0, 'CostKnown': False}})
    client = fd.FrontDoorClient(lambda _budget: ('10.0.0.1:8080',), timeout_seconds=60.0,
                                clock=lambda: 0.0, transport=_transport({'10.0.0.1:8080': door}))
    monkeypatch.setattr(gateway, '_fastpath_front_door', lambda _s: client)

    resp = call(env, body, synchronous=True)
    assert resp.status_code == 200
    view = json.loads(resp.body)['data']['trusted_router_settlement']
    assert view['settlement_status'] == 'refunded' and view['cost_microdollars'] == 0
    stored = store.get_gateway_authorization(auth.id)
    assert stored is not None and stored.settled
    assert stored.finalization_outcome == 'refunded' and stored.finalized_cost_microdollars == 0
    assert stored.finalized_generation_id is None and stored.zero_reap_at is None
    assert not db.generation_records
    assert db.reservations[auth.credit_reservation_id]['settled'] is True


@pytest.mark.parametrize(
    ('scenario', 'route_kind', 'expected_marked'),
    [
        ('frontdoor_failed', 'settle', True),
        ('frontdoor_failed_no_trace', 'settle', False),
        ('frontdoor_invalid', 'settle', False),
        ('frontdoor_recorded', 'settle', False),
        ('frontdoor_recorded', 'refund', False),
        ('no_client', 'settle', False),
        ('unreachable', 'settle', False),
        ('frontdoor_failed', 'refund', False),
        ('reservation_missing', 'settle', False),
        ('invalid_row', 'settle', False),
        ('transient_store_error', 'settle', False),
        ('enqueue_type_error', 'settle', False),
        ('route_deadline', 'settle', False),
    ],
)
def test_frontdoor_outcomes_mark_only_failed_settle_503(
    env, matrix_client, monkeypatch, caplog, scenario, route_kind, expected_marked,
):
    """End-to-end through the HTTP route and real FrontDoorClient: only a
    leased snapshot settle whose front door answered `failed` writes one
    billing.settle_frontdoor_failed mark that the deploy gate pairs."""
    import httpx

    from scripts.deploy import billing_5xx_lease_headroom as pairing
    from tests.test_billing_5xx_lease_headroom import app_line, request_log
    from tests.test_fastpath_frontdoor import _Door, _transport
    from trusted_router.main import _ApplicationConsoleFormatter
    from trusted_router.routes.internal import gateway
    from trusted_router.services import fastpath_frontdoor as fd
    from trusted_router.storage_errors import StoreUnavailable
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    store, db, rt, cfg = env
    cfg.fastpath_pilot_workspaces = 'ws-v1'
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = 'ws-v1'
    cfg.parse_fastpath_overlap_workspaces()
    leased = scenario not in {
        'reservation_missing', 'invalid_row', 'transient_store_error', 'enqueue_type_error', 'route_deadline',
    }
    body, auth, _ = prepare(env, kind=route_kind, authorize=LEASED if leased else None)
    matrix_client.app.state.settings = cfg
    matrix_client.app.state.async_settle = rt

    if scenario.startswith('frontdoor_'):
        status_name = 'failed' if scenario == 'frontdoor_failed_no_trace' else scenario.removeprefix('frontdoor_')
        endpoint = '/v1/settle' if route_kind == 'settle' else '/v1/refund'
        door = _Door({endpoint: {'Status': status_name, 'Kind': '', 'Charge': 0, 'Outcome': '',
                                 'Cost': 0, 'CostKnown': False}})
        client = fd.FrontDoorClient(lambda _budget: ('10.0.0.1:8080',), timeout_seconds=60.0,
                                    clock=lambda: 0.0, transport=_transport({'10.0.0.1:8080': door}))
        monkeypatch.setattr(gateway, '_fastpath_front_door', lambda _s: client)
    elif scenario == 'no_client':
        monkeypatch.setattr(gateway, '_fastpath_front_door', lambda _s: None)
    elif scenario == 'unreachable':
        def _refuse(_req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError('front door unreachable')

        client = fd.FrontDoorClient(lambda _budget: ('10.0.0.1:8080',), timeout_seconds=60.0,
                                    clock=lambda: 0.0, transport=httpx.MockTransport(_refuse))
        monkeypatch.setattr(gateway, '_fastpath_front_door', lambda _s: client)
    elif scenario == 'reservation_missing':
        del db.reservations[auth.credit_reservation_id]
    elif scenario == 'invalid_row':
        assert call(env, body).status_code == 202
        db.settle_outbox[(auth.id, 'settle')]['settle_body'] = 'not json'
    elif scenario == 'transient_store_error':
        def _busy(*_args: Any, **_kwargs: Any) -> Any:
            raise StoreUnavailable('store busy')

        monkeypatch.setattr(SpannerSettleOutbox, 'get', _busy)
    elif scenario == 'enqueue_type_error':
        def _broken_enqueue(*_args: Any, **_kwargs: Any) -> None:
            raise TypeError('candidate regression')

        monkeypatch.setattr(handler, 'enqueue', _broken_enqueue)
    elif scenario == 'route_deadline':
        from trusted_router.routes import settlements as settlements_route

        def _timeout(*_args: Any, **_kwargs: Any) -> Any:
            raise TimeoutError('route timed out')

        monkeypatch.setattr(settlements_route, 'handle', _timeout)

    trace = '97947552453ac21dc57168fd64afffe7'
    mode = 'async-v1' if scenario == 'enqueue_type_error' else 'sync'
    headers = {'X-TR-Settlement-Mode': mode}
    if scenario != 'frontdoor_failed_no_trace':
        headers['X-Cloud-Trace-Context'] = f'{trace.upper()}/99;o=1'
    caplog.set_level('INFO')
    resp = matrix_client.post(f'/v1/internal/gateway/{route_kind}', json=body, headers=headers)
    assert resp.status_code == 503
    assert resp.headers.get('Retry-After') == '1'
    # async_settle.unavailable keeps its baseline form without a trace.
    expected_reason = {
        'frontdoor_recorded': 'lease_recorded',
        'enqueue_type_error': 'enqueue_unconfirmed',
        'transient_store_error': 'transient_store_error',
        'route_deadline': 'route_deadline',
    }.get(scenario, 'finish_unconfirmed')
    assert [
        r.getMessage() for r in caplog.records
        if r.name == 'trusted_router.services.async_settle_handler' and r.levelname == 'WARNING'
    ] == [f'async_settle.unavailable reason={expected_reason}']

    formatter = _ApplicationConsoleFormatter('%(levelname)s %(name)s %(message)s')
    emitted = [app_line(formatter.format(r)) for r in caplog.records]
    route_marks = [
        r.getMessage() for r in caplog.records
        if r.name == 'trusted_router.routes.settlements' and r.levelname == 'INFO'
    ]
    req_entry = request_log(503, f'/v1/internal/gateway/{route_kind}', trace=trace)
    if expected_marked:
        assert route_marks == [f'billing.settle_frontdoor_failed authorization_id={auth.id} trace={trace}']
        assert pairing.pair([req_entry], emitted) == ([], {'settle frontdoor failed': 1})
    else:
        if scenario == 'frontdoor_failed_no_trace':
            assert route_marks == [f'billing.settle_frontdoor_failed authorization_id={auth.id} trace=-']
        else:
            assert route_marks == []
        assert pairing.unpaired([req_entry], emitted) == [req_entry]


def test_recovered_legacy_second_finish_and_shared_trace_cannot_forgedly_excuse(
    env, matrix_client, monkeypatch, caplog,
):
    """Must-fix 2 behavioural cases:
    - A recovered legacy 200 after a caught finish() writes 0 gate marks.
    - A legacy request whose finish() runs twice (5298 caught, 5548 escapes)
      writes 0 gate marks.
    - Two responses sharing one trace (one frontdoor-failed 503 + one unmarked
      503) produce 1 mark for 2 503s, so the gate fails.
    """
    from scripts.deploy import billing_5xx_lease_headroom as pairing
    from tests.test_billing_5xx_lease_headroom import app_line, request_log
    from tests.test_billing_snapshot import endpoint_from_candidate
    from tests.test_fastpath_frontdoor import _Door, _transport
    from trusted_router.catalog_data import Model
    from trusted_router.main import _ApplicationConsoleFormatter
    from trusted_router.routes.internal import gateway
    from trusted_router.services import fastpath_frontdoor as fd
    from trusted_router.services import settle_outbox_apply as apply_mod

    store, db, rt, cfg = env
    cfg.fastpath_pilot_workspaces = 'ws-v1'
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = 'ws-v1'
    cfg.parse_fastpath_overlap_workspaces()
    matrix_client.app.state.settings = cfg
    matrix_client.app.state.async_settle = rt
    trace = '97947552453ac21dc57168fd64afffe7'
    formatter = _ApplicationConsoleFormatter('%(levelname)s %(name)s %(message)s')

    # Case 1: Legacy request hits finish() at gateway.py:5298 (fails with
    # SettleFrontDoorFailed, caught at 5320), then recovers on the second
    # finish() at 5548 and returns 200 -> 0 marks written.
    body1, auth1, _ = prepare(env)
    endpoint = endpoint_from_candidate(body1['billing_snapshot']['candidates'][0])
    monkeypatch.setattr(gateway, 'endpoint_for_id', lambda _: endpoint)
    monkeypatch.setitem(gateway.MODELS, endpoint.model_id, Model(
        id=endpoint.model_id, name='legacy-retry', provider=endpoint.provider,
        context_length=1_000_000, prepaid_available=True))
    assert call(env, body1).status_code == 202
    real_apply = apply_mod.apply_frozen_settle
    calls = 0

    def _fail_once_then_apply(row: Any) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return apply_mod.FrontDoorFailedOutcome(apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED)
        return real_apply(row)

    monkeypatch.setattr(apply_mod, 'apply_frozen_settle', _fail_once_then_apply)
    legacy_body1 = {
        'authorization_id': auth1.id,
        'selected_endpoint': body1['terminal']['selected_endpoint'],
        'actual_input_tokens': 1,
        'actual_output_tokens': 1,
        'route_type': 'chat.completions',
        'streamed': False,
    }
    caplog.set_level('INFO')
    recovered = matrix_client.post(
        '/v1/internal/gateway/settle',
        json=legacy_body1,
        headers={'X-Cloud-Trace-Context': f'{trace}/1;o=1'},
    )
    assert recovered.status_code == 200, recovered.text
    assert calls == 2
    assert not [r for r in caplog.records if r.name == 'trusted_router.routes.settlements']

    # Case 2: Legacy request hits finish() twice (5298 caught, 5548 escapes as
    # 503) -> 0 marks written (never 2 marks for 1 response).
    caplog.clear()
    body2, auth2, _ = prepare(env)
    assert call(env, body2).status_code == 202
    calls2 = 0

    def _always_frontdoor_failed(_row: Any) -> str:
        nonlocal calls2
        calls2 += 1
        return apply_mod.FrontDoorFailedOutcome(apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED)

    monkeypatch.setattr(apply_mod, 'apply_frozen_settle', _always_frontdoor_failed)
    legacy_body2 = {**legacy_body1, 'authorization_id': auth2.id}
    escaped = matrix_client.post(
        '/v1/internal/gateway/settle',
        json=legacy_body2,
        headers={'X-Cloud-Trace-Context': f'{trace}/2;o=1'},
    )
    assert escaped.status_code == 503
    assert calls2 == 2
    assert not [r for r in caplog.records if r.name == 'trusted_router.routes.settlements']

    # Case 3: Two snapshot settle responses sharing one trace: one real
    # frontdoor `failed` 503 and one frontdoor `invalid` 503 -> exactly 1 mark
    # for 2 503s, so pairing leaves 1 unpaired.
    caplog.clear()
    monkeypatch.setattr(apply_mod, 'apply_frozen_settle', real_apply)
    body3, auth3, _ = prepare(env, authorize={**LEASED, 'authorization_id': 'gwa-leased-shared-1'})
    door = _Door({'/v1/settle': {'Status': 'failed', 'Kind': '', 'Charge': 0, 'Outcome': '',
                                 'Cost': 0, 'CostKnown': False}})
    client = fd.FrontDoorClient(lambda _budget: ('10.0.0.1:8080',), timeout_seconds=60.0,
                                clock=lambda: 0.0, transport=_transport({'10.0.0.1:8080': door}))
    monkeypatch.setattr(gateway, '_fastpath_front_door', lambda _s: client)
    first = matrix_client.post(
        '/v1/internal/gateway/settle',
        json=body3,
        headers={'X-TR-Settlement-Mode': 'sync', 'X-Cloud-Trace-Context': f'{trace}/3;o=1'},
    )
    door.answers['/v1/settle'] = {'Status': 'invalid', 'Kind': '', 'Charge': 0, 'Outcome': '',
                                  'Cost': 0, 'CostKnown': False}
    second = matrix_client.post(
        '/v1/internal/gateway/settle',
        json=body3,
        headers={'X-TR-Settlement-Mode': 'sync', 'X-Cloud-Trace-Context': f'{trace}/4;o=1'},
    )
    assert first.status_code == 503 and second.status_code == 503
    emitted = [app_line(formatter.format(r)) for r in caplog.records]
    marks = [r for r in caplog.records if r.name == 'trusted_router.routes.settlements']
    assert len(marks) == 1
    req1 = request_log(503, '/v1/internal/gateway/settle', trace=trace)
    req2 = request_log(503, '/v1/internal/gateway/settle', trace=trace, timestamp='2026-11-13T13:04:16.208934Z')
    assert pairing.unpaired([req1, req2], emitted) == [req2]

    # Case 4: Snapshot settle whose apply returns frontdoor-failed undecided
    # while another worker settles the auth before response() -> 200, 0 marks.
    caplog.clear()
    body4, auth4, _ = prepare(env)

    def _undecided_but_settled(row: Any) -> str:
        real_apply(row)
        return apply_mod.FrontDoorFailedOutcome(apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED)

    outcome = apply_mod.FrontDoorFailedOutcome(apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED)
    assert isinstance(outcome, apply_mod.FrontDoorFailedOutcome)
    assert outcome == apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED
    assert not hasattr(outcome, 'frontdoor_failed')
    assert not isinstance(apply_mod.ApplyOutcome.PARK_LEASED_UNDECIDED, apply_mod.FrontDoorFailedOutcome)

    monkeypatch.setattr(apply_mod, 'apply_frozen_settle', _undecided_but_settled)
    raced = matrix_client.post(
        '/v1/internal/gateway/settle',
        json=body4,
        headers={'X-TR-Settlement-Mode': 'sync', 'X-Cloud-Trace-Context': f'{trace}/5;o=1'},
    )
    assert raced.status_code == 200
    assert not [r for r in caplog.records if r.name == 'trusted_router.routes.settlements']


@pytest.mark.parametrize('elapsed', [1.999, 2.0])
def test_settle_frontdoor_failed_mark_respects_route_deadline_boundary(
    env, matrix_client, monkeypatch, shadow_deadline_clock, caplog, elapsed,
):
    """Should-fix 3: a frontdoor `failed` answer that finishes past the route's
    2 s budget keeps its 503 and warning but writes no gate mark."""
    from scripts.deploy import billing_5xx_lease_headroom as pairing
    from tests.test_billing_5xx_lease_headroom import app_line, request_log
    from tests.test_fastpath_frontdoor import _Door, _transport
    from trusted_router import storage_gcp_async_settle
    from trusted_router.main import _ApplicationConsoleFormatter
    from trusted_router.routes import settlements as settlements_route
    from trusted_router.routes.internal import gateway
    from trusted_router.services import fastpath_frontdoor as fd

    for module in (handler, settlements_route, storage_gcp_async_settle):
        monkeypatch.setattr(module, 'time', shadow_deadline_clock)
    store, _db, rt, cfg = env
    cfg.fastpath_pilot_workspaces = 'ws-v1'
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = 'ws-v1'
    cfg.parse_fastpath_overlap_workspaces()
    body, auth, _ = prepare(env, kind='settle', authorize=LEASED)
    matrix_client.app.state.settings = cfg
    matrix_client.app.state.async_settle = rt

    door = _Door({'/v1/settle': {'Status': 'failed', 'Kind': '', 'Charge': 0, 'Outcome': '',
                                 'Cost': 0, 'CostKnown': False}})
    client = fd.FrontDoorClient(lambda _budget: ('10.0.0.1:8080',), timeout_seconds=60.0,
                                clock=lambda: 0.0, transport=_transport({'10.0.0.1:8080': door}))
    monkeypatch.setattr(gateway, '_fastpath_front_door', lambda _s: client)

    answer = handler.response
    started_at = shadow_deadline_clock.now

    def late(row: Any, **kwargs: Any) -> Any:
        result = answer(row, **kwargs)
        shadow_deadline_clock.now = started_at + elapsed
        return result

    monkeypatch.setattr(handler, 'response', late)

    trace = '97947552453ac21dc57168fd64afffe7'
    caplog.set_level('INFO')
    resp = matrix_client.post(
        '/v1/internal/gateway/settle',
        json=body,
        headers={'X-TR-Settlement-Mode': 'sync', 'X-Cloud-Trace-Context': f'{trace.upper()}/99;o=1'},
    )
    assert resp.status_code == 503
    assert resp.headers.get('Retry-After') == '1'
    assert [
        r.getMessage() for r in caplog.records
        if r.name == 'trusted_router.services.async_settle_handler' and r.levelname == 'WARNING'
    ] == ['async_settle.unavailable reason=finish_unconfirmed']

    formatter = _ApplicationConsoleFormatter('%(levelname)s %(name)s %(message)s')
    emitted = [app_line(formatter.format(r)) for r in caplog.records]
    route_marks = [
        r.getMessage() for r in caplog.records
        if r.name == 'trusted_router.routes.settlements' and r.levelname == 'INFO'
    ]
    req_entry = request_log(503, '/v1/internal/gateway/settle', trace=trace)
    if elapsed < 2:
        assert route_marks == [f'billing.settle_frontdoor_failed authorization_id={auth.id} trace={trace}']
        assert pairing.pair([req_entry], emitted) == ([], {'settle frontdoor failed': 1})
    else:
        assert route_marks == []
        assert pairing.unpaired([req_entry], emitted) == [req_entry]


@pytest.fixture(scope='module')
def matrix_client():
    return _client(settings(settle_outbox_enabled=True))


def matrix_cases():
    from itertools import product
    return list(product((False, True), repeat=6))


@pytest.mark.parametrize('header,flag,ticket,hash_ok,cohort,healthy', matrix_cases())
@pytest.mark.parametrize('reservation', ['open', 'settled', 'missing'])
def test_full_handler_matrix(env, matrix_client, header, flag, ticket, hash_ok, cohort, healthy, reservation):
    body, auth, _ = prepare(env)
    env[3].async_settle_enabled = flag
    matrix_client.app.state.settings = env[3]
    matrix_client.app.state.async_settle = env[2]
    if not ticket:
        body['settlement_ticket'] = 'invalid'
    if not hash_ok:
        body['billing_snapshot']['candidates'][0]['rates']['input_micro_per_million'] += 1
    if not cohort:
        body['observed']['tool_cost'] = True
    if not healthy:
        env[2].admission.health = None
    if reservation == 'settled':
        env[1].reservations[auth.credit_reservation_id]['settled'] = True
    if reservation == 'missing':
        del env[1].reservations[auth.credit_reservation_id]
    expected = (400 if not header else 401 if not ticket else 400 if not hash_ok
                else 200 if not (flag and cohort and healthy and reservation == 'open') else 202)
    result = matrix_client.post('/v1/internal/gateway/settle', json=body,
                                headers={'X-TR-Settlement-Mode': 'async-v1'} if header else {})
    assert result.status_code == expected, result.text
    if header and ticket and hash_ok and cohort and not flag:
        assert result.json() == json.loads((ROOT/'sync_required_v1.json').read_text())['disabled']
    assert bool(env[1].settle_outbox) == (expected == 202)


def test_retry_timeout_is_remaining_handoff_budget(env, monkeypatch):
    from google.api_core.exceptions import DeadlineExceeded
    body, _, _ = prepare(env)
    clock = [10.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    run = env[1].run_in_transaction
    timeouts = []

    def attempts(fn, **kwargs):
        timeouts.append(kwargs['timeout_secs'])
        clock[0] += .3
        if len(timeouts) == 1:
            raise DeadlineExceeded('lost transport before commit')
        return run(fn, **kwargs)

    monkeypatch.setattr(env[1], 'run_in_transaction', attempts)
    with pytest.raises(HTTPException) as exc:
        call(env, body)
    assert exc.value.status_code == 503
    assert len(timeouts) == 2 and timeouts[0] <= .5 and timeouts[1] < .21
    assert not env[1].settle_outbox


def test_accepted_amount_survives_evaluator_disagreement(env, monkeypatch):
    body, _, _ = prepare(env)
    call(env, body)

    def disagree(*args, **kwargs):
        raise ValueError('later evaluator disagreement')

    monkeypatch.setattr(billing, 'evaluate', disagree)
    result = call(env, body)
    assert result.status_code == 202
    assert json.loads(result.body)['data']['trusted_router_settlement']['cost_microdollars'] == 2
    assert _drain_async()['outcomes'] == {'settled_now': 1}
    assert call(env, body).status_code == 200


@pytest.mark.parametrize('changed_observed', [False, True])
def test_sync_reconciles_accepted_intent_before_evaluation(env, monkeypatch, changed_observed):
    body, _, _ = prepare(env)
    assert call(env, body).status_code == 202
    if changed_observed:
        body['observed']['tool_cost'] = True

    def forbidden(*args, **kwargs):
        raise AssertionError('Accepted synchronous fallback must not evaluate again')

    monkeypatch.setattr(billing, 'evaluate', forbidden)
    assert call(env, body, synchronous=True).status_code == 200
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 2


def test_accepted_retry_with_changed_cohort_returns_existing(env):
    body, _, _ = prepare(env)
    assert call(env, body).status_code == 202
    body['observed']['tool_cost'] = True
    result = call(env, body)
    assert result.status_code == 202
    data = json.loads(result.body)['data']
    assert data['acceptance']['status'] == 'duplicate'
    assert data['trusted_router_settlement']['cost_microdollars'] == 2


@pytest.mark.parametrize('enabled', [False, True])
def test_claim_sql_protection_pin(enabled):
    from google.cloud.spanner_v1 import param_types as pt

    from trusted_router.storage_gcp_counter_dml import claim_reservation_statement

    sql, params, types = claim_reservation_statement(
        pt, 'rid', actual_micro=2, settled_usage_type='Credits',
        defer_retention=True, async_fence=enabled,
    )
    expected = ('UPDATE tr_reservation SET settled=true, actual_micro=@actual, '
                'settled_usage_type=@sut, terminal_at=@terminal_at '
                'WHERE reservation_id=@rid AND settled=false')
    expected_params = dict(rid='rid', actual=2, sut='Credits', terminal_at=None)
    expected_types = dict(rid=pt.STRING, actual=pt.INT64, sut=pt.STRING, terminal_at=pt.TIMESTAMP)
    if enabled:
        expected += (
            ' AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox a '
            'WHERE a.authorization_id = tr_reservation.authorization_id '
            "AND a.status IN ('pending', 'dead') "
            'AND a.async_version=1 AND (@async_hash IS NULL OR '
            '(a.intent_kind=@async_kind AND '
            '(a.payload_hash!=@async_hash OR a.actual_cost_micro!=@actual))))'
        )
        expected_params.update(async_hash=None, async_kind=None)
        expected_types.update(async_hash=pt.STRING, async_kind=pt.STRING)
    assert (sql, params, types) == (expected, expected_params, expected_types)


@pytest.mark.parametrize('async_version', [None, 1])
def test_operator_approved_release(env, async_version):
    from datetime import UTC, datetime, timedelta

    body, auth, _ = prepare(env)
    call(env, body)
    now = datetime.now(UTC)
    env[1].reservations[auth.credit_reservation_id]['expires_at'] = now - timedelta(seconds=1)
    row = env[1].settle_outbox[(auth.id, 'settle')]
    row.update(status='release_approved', async_version=async_version)
    result = env[0].reap_expired_reservations_result(now=now, limit=10)
    assert result.count == 1
    assert _typed_credit(env[1], 'ws-v1')['reserved'] == 0
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 0


def test_expired_handoff_attempts_one_rollback(monkeypatch):
    from trusted_router import storage_gcp_io as io

    clock = [10.0]
    calls = []
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])

    def rollback():
        calls.append(io.remaining_rpc_budget(2))

    with io.spanner_rpc_deadline(10.5):
        clock[0] = 10.501
        io._rollback_discarded_transaction(SimpleNamespace(rollback=rollback))
    assert len(calls) == 1 and calls[0] == pytest.approx(.05)
    assert io._SPANNER_RPC_DEADLINE.get() is None
    assert not io._STRICT_RPC_DEADLINE.get()


@pytest.mark.parametrize('elapsed', [.499, .5, .501])
def test_commit_handoff_boundary(env, monkeypatch, elapsed):
    body, auth, _ = prepare(env)
    clock = [10.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    run = env[1].run_in_transaction
    real_enqueue = handler.enqueue
    enqueue_calls = 0

    def counted_enqueue(*args, **kwargs):
        nonlocal enqueue_calls
        enqueue_calls += 1
        return real_enqueue(*args, **kwargs)

    def commit(*args, **kwargs):
        result = run(*args, **kwargs)
        clock[0] = 10 + elapsed
        return result

    monkeypatch.setattr(handler, 'enqueue', counted_enqueue)
    monkeypatch.setattr(env[1], 'run_in_transaction', commit)
    if elapsed < .5:
        assert call(env, body).status_code == 202
    else:
        with pytest.raises(HTTPException) as exc:
            call(env, body)
        assert exc.value.status_code == 503
    assert enqueue_calls == 1
    assert list(env[1].settle_outbox) == [(auth.id, 'settle')]


@pytest.mark.parametrize('mode', ['outbox', 'memory'])
@pytest.mark.parametrize('elapsed', [1.999, 2.0])
def test_handle_post_check_boundary(env, monkeypatch, mode, elapsed):
    # handle() answers 503 once the request's 2 s budget, counted from the
    # route's `started`, is spent, even after _handle has its answer and the
    # intent is accepted. The handler enters 0.3 s after `started`. The clock
    # moves again in response(), which builds the accept answer in both
    # handoff modes, after every other budget check. So no other budget check
    # reads the moved clock (memory mode's timing.save_total also reads it,
    # for timing only).
    body, auth, _ = prepare(env)
    if mode == 'memory':
        env[3].async_settle_handoff_mode = 'memory'
        writer = memory.MemoryHandoff(clock=lambda: 10.0)
        writer.thread = SimpleNamespace(ident=None, is_alive=lambda: True)
        env[2].memory = writer
    clock = [10.3]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    answer = handler.response
    calls = []

    def late(row, **kwargs):
        calls.append((row.authorization_id, kwargs))
        clock[0] = 10 + elapsed
        return answer(row, **kwargs)

    monkeypatch.setattr(handler, 'response', late)
    raw = json.dumps(body).encode()

    def run():
        return handler.handle(raw, kind='settle', runtime=env[2], settings=env[3], started=10.0)

    if elapsed < 2:
        assert run().status_code == 202
    else:
        with pytest.raises(HTTPException) as exc:
            run()
        assert exc.value.status_code == 503
        assert exc.value.headers == {'Retry-After': '1'}
        # Raised by the post-check itself, not translated from a store error.
        assert exc.value.__cause__ is None and exc.value.__context__ is None
    assert calls == [(auth.id, {})]
    if mode == 'memory':
        assert list(writer.index) == [(auth.id, 'settle')]
        assert not env[1].settle_outbox
    else:
        assert list(env[1].settle_outbox) == [(auth.id, 'settle')]


def test_lookup_ticket_rejects_other_audience(env):
    from dataclasses import replace

    from trusted_router.async_settle_ticket import TYP
    from trusted_router.detached_jws import b64encode, canonical

    body, _, _ = prepare(env)
    signer = env[2].signer
    claims = verify_lookup_ticket(body['settlement_ticket'], [signer.trusted], NOW).model_dump()
    claims['aud'] = 'another-purpose'
    material = b64encode(canonical(dict(alg='EdDSA', kid=signer.trusted.kid, typ=TYP))) + '.' + b64encode(canonical(claims))
    token = material + '.' + b64encode(signer.private.sign(material.encode('ascii')))
    with pytest.raises(ValueError, match='ticket lookup validity'):
        verify_lookup_ticket(token, [replace(signer.trusted, aud='another-purpose')], NOW)


@pytest.mark.parametrize('synchronous', [False, True])
def test_a_ticket_of_a_retired_key_is_taken_while_the_key_is_listed(env, monkeypatch, synchronous):
    """The router signs by another key now, and the gateway still replays a settle
    whose ticket the last one signed, including an expired sync replay 55 hours later."""
    from dataclasses import replace

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from trusted_router.async_settle_ticket import TicketSigner
    from trusted_router.detached_jws import b64encode

    body, _, _ = prepare(env)
    store, database, rt, cfg = env
    retired = rt.signer.trusted
    private = Ed25519PrivateKey.from_private_bytes(bytes([7]) * 32)
    rt.signer = TicketSigner(private, replace(
        retired, kid='key-now', iss='issuer-now', public_key_b64url=b64encode(private.public_key().public_bytes_raw())))
    if synchronous:
        # Sync mode allows expiry, so a ticket signed by a retired key is still
        # verified across the 55-hour retention window while the key stays listed.
        monkeypatch.setattr(time, 'time', lambda: NOW + 55 * 3600)
    with pytest.raises(HTTPException) as refused:
        call(env, body, synchronous=synchronous)
    assert refused.value.status_code == 401 and not database.settle_outbox
    # Not by another key of that name, nor for another issuer.
    for other in (replace(retired, public_key_b64url=rt.signer.trusted.public_key_b64url),
                  replace(retired, iss='issuer-now')):
        rt.other_ticket_keys = (other,)
        with pytest.raises(HTTPException) as refused:
            call(env, body, synchronous=synchronous)
        assert refused.value.status_code == 401 and not database.settle_outbox
    rt.other_ticket_keys = (retired,)
    assert call(env, body, synchronous=synchronous).status_code == (200 if synchronous else 202)
    aid = body['terminal']['authorization_id']
    assert store.get_gateway_authorization(aid).settled is synchronous
    assert list(database.settle_outbox) == ([] if synchronous else [(aid, 'settle')])


@pytest.mark.parametrize('admission,protection', [(False, False), (False, True), (True, False)])
def test_runtime_admission_fails_closed(env, admission, protection):
    body, _, _ = prepare(env)
    env[3].async_settle_enabled = admission
    env[3].async_settle_protection = protection
    result = call(env, body)
    assert json.loads(result.body)['data']['reason'] == 'disabled'
    assert not env[1].settle_outbox
    client = _client(env[3])
    client.app.state.async_settle = env[2]
    response = client.post('/v1/internal/gateway/settle', json=body,
                           headers={'X-TR-Settlement-Mode': 'async-v1'})
    assert response.status_code == (200 if protection else 400)
    if protection:
        assert response.json() == json.loads((ROOT/'sync_required_v1.json').read_text())['disabled']
    assert not env[1].settle_outbox


@pytest.mark.parametrize('reply_lost', [False, True])
def test_late_batch_cleanup_chain_has_one_budget(env, monkeypatch, reply_lost):
    """Real retry wrapper -> bounded rollback -> enqueue's outer disposer.

    The runner models SDK GoogleAPICallError handling: it discards the handle
    without its generic-exception rollback. A lost reply leaves rolled_back false.
    """
    from google.api_core.exceptions import DeadlineExceeded
    from google.rpc.status_pb2 import Status

    from trusted_router import storage_gcp_io as io

    body, _, _ = prepare(env)
    row = row_for(env, body)
    clock = [10.0]
    calls = []
    commits = []
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])

    def batch_update(statements):
        clock[0] = 10.501
        return Status(code=0), [1, 0, 0, 1]

    def rollback():
        start = clock[0]
        budget = io.remaining_rpc_budget(2)
        clock[0] += budget
        calls.append((start, clock[0]))
        if reply_lost:
            raise DeadlineExceeded('rollback reply lost')
        tx.rolled_back = True

    tx = SimpleNamespace(batch_update=batch_update, rollback=rollback,
                         committed=None, rolled_back=False)

    def sdk_runner(callback, **kwargs):
        callback(tx)
        commits.append(clock[0])

    monkeypatch.setattr(env[1], 'run_in_transaction', sdk_runner)
    with pytest.raises(DeadlineExceeded, match='before commit'):
        enqueue(_outbox(env[0]), row, 10.5)
    assert not commits
    assert len(calls) == 1, calls
    assert not env[1].settle_outbox
    assert calls[0] == pytest.approx((10.501, 10.551))
    assert clock[0] - 10.501 <= .055
    assert tx.rolled_back is (not reply_lost)
    assert io._SPANNER_RPC_DEADLINE.get() is None
    assert not io._STRICT_RPC_DEADLINE.get()


@pytest.mark.parametrize('allowlist,expected', [('', 202), ('ws-v1', 202), ('ws-v2', 200)])
def test_pilot_workspace_settle(env, allowlist, expected):
    body, _, _ = prepare(env)  # Ticket precedes pilot policy change.
    cfg = env[3]
    cfg.async_settle_pilot_workspaces = allowlist
    cfg.parse_pilot_workspaces()
    result = call(env, body)
    assert result.status_code == expected
    assert bool(env[1].settle_outbox) is (expected == 202)
    if expected == 200:
        assert json.loads(result.body)['data']['reason'] == 'not_eligible'


@pytest.mark.parametrize('allowlist', ['', 'ws-v1'])
@pytest.mark.parametrize('overlap,expected', [('', 200), ('ws-v1', 202)])
def test_fastpath_workspace_settle(env, allowlist, overlap, expected):
    """A ticket issued before the workspace joined the fast-path pilot set
    (G15 section 4.5): the settler answers sync_required not_eligible and
    writes nothing, as for a workspace leaving the pilot set, unless the
    overlap list names it; with the pilot set empty (every workspace) too."""
    body, _, _ = prepare(env)
    cfg = env[3]
    cfg.async_settle_pilot_workspaces = allowlist
    cfg.parse_pilot_workspaces()
    cfg.fastpath_pilot_workspaces = 'ws-v1'
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = overlap
    cfg.parse_fastpath_overlap_workspaces()
    result = call(env, body)
    assert result.status_code == expected
    assert bool(env[1].settle_outbox) is (expected == 202)
    if expected == 200:
        assert json.loads(result.body)['data']['reason'] == 'not_eligible'


LEASED = {'authorization_id': 'gwa-leased-overlap', 'fastpath_envelope': 'sealed-overlap',
          'fastpath_end_of_life': '2099-01-01T00:00:00Z'}


def test_a_leased_authorization_in_both_pilots_settles_through_the_async_path(env, monkeypatch):
    """The overlap workspace (G15 section 4.5) is in the fast-path pilot set
    and admitted to async settle, so a request Python's pilot leased (the
    authorization's fastpath_envelope set, its scope reservation holding
    nothing) is still ticketed: shape C, async_eligible true. Its async
    settle is accepted (202), and the drain finishes it through the lease
    (settle_outbox_apply._apply_leased): the frozen charge goes to the front
    door once, the authorization is settled at that charge with the key's
    usage booked, the credit row untouched (the lease booked the usage), the
    scope row claimed, and the status URL says settled. Without the overlap
    list the same authorization gets the admission-off answer: no ticket."""
    from tests.test_fastpath_frontdoor import _Door, _transport
    from trusted_router.routes.internal import gateway
    from trusted_router.services import fastpath_frontdoor as fd

    store, db, rt, cfg = env
    cfg.fastpath_pilot_workspaces = 'ws-v1'
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = 'ws-v1'
    cfg.parse_fastpath_overlap_workspaces()
    body, auth, key = prepare(env, authorize=LEASED)
    assert auth.fastpath_envelope == 'sealed-overlap' and auth.credit_reservation_id is not None
    assert body['settlement_ticket']
    assert db.reservations[auth.credit_reservation_id]['credit_reserved_micro'] == 0
    charge = body['terminal']['charge_micro']
    assert charge > 0
    door = _Door({'/v1/settle': {'Status': 'won', 'Kind': 'settle', 'Charge': charge, 'Outcome': '',
                                 'Cost': 0, 'CostKnown': False}})
    client = fd.FrontDoorClient(lambda _budget: ('10.0.0.1:8080',), timeout_seconds=60.0, clock=lambda: 0.0,
                                transport=_transport({'10.0.0.1:8080': door}))
    monkeypatch.setattr(gateway, '_fastpath_client', client)
    credit_before = dict(_typed_credit(db, 'ws-v1'))

    accepted = call(env, body)
    assert accepted.status_code == 202
    assert door.seen == []  # Nothing asked of the lease before the drain.
    principal = SimpleNamespace(workspace=SimpleNamespace(id='ws-v1'), api_key=key)
    sid = auth.id + '.settle'
    assert status(sid, principal)['data']['trusted_router_settlement']['settlement_status'] == 'pending'
    assert _drain_async()['outcomes'] == {'settled_now': 1}

    settled = store.get_gateway_authorization(auth.id)
    assert settled.settled and settled.finalization_outcome == 'settled'
    assert settled.finalized_cost_microdollars == charge
    ((path, sent),) = door.seen
    assert path == '/v1/settle' and sent['Envelope'] == 'sealed-overlap' and sent['Charge'] == charge
    assert _typed_credit(db, 'ws-v1') == credit_before
    key_row = _typed_key(db, key.hash)
    assert key_row['usage'] == charge and key_row['reserved'] == 0
    assert db.reservations[auth.credit_reservation_id]['settled']
    terminal = status(sid, principal)['data']['trusted_router_settlement']
    assert terminal['settlement_status'] == 'settled' and terminal['cost_microdollars'] == charge
    # A replay of the accepted settle answers the settled outcome and asks
    # the front door nothing more.
    assert call(env, body).status_code == 200
    assert len(door.seen) == 1

    # The control: without the overlap list the fast-path workspace is
    # outside async admission, and the same leased authorization gets the
    # admission-off answer (shape B, no ticket).
    cfg.async_settle_fastpath_overlap_workspaces = ''
    cfg.parse_fastpath_overlap_workspaces()
    snapshot = billing.parse_snapshot(json.dumps(WIRE['billing_snapshot']))
    shape_b = snapshot_projection(authorization=auth, snapshot=snapshot, requested=billing.Eligibility(),
                                  runtime=rt, settings=cfg, now=NOW)
    assert list(shape_b) == ['async_eligible', 'billing_snapshot', 'billing_snapshot_hash']
    assert shape_b['async_eligible'] is False


def _fastpath_all_mode(cfg, *, pilots, overlap, exclude, reserved=''):
    """The fast path's all mode (docs/design/fast-admission-widening.md
    sections 9 and 9.1) on the env's settings, checked by the settings' own
    validators: the explicit list empty, the exclude list and the async
    lists given."""
    cfg.async_settle_pilot_workspaces = pilots
    cfg.parse_pilot_workspaces()
    cfg.async_settle_fastpath_overlap_workspaces = overlap
    cfg.parse_fastpath_overlap_workspaces()
    cfg.fastpath_pilot_workspaces = ''
    cfg.fastpath_pilot_all = True
    cfg.fastpath_pilot_exclude = exclude
    cfg.parse_fastpath_pilot()
    cfg.storage_backend = 'spanner-clickhouse'
    cfg.async_settle_fastpath_reserved_workspaces = reserved
    cfg.parse_fastpath_reserved_workspaces()
    cfg.validate_fastpath_pilot_all()


@pytest.mark.parametrize('pilots,overlap,exclude,admitted', [
    # The overlap workspace, in both pilots: still ticketed and settled async.
    ('ws-v1', 'ws-v1', '', True),
    # An async pilot workspace on the exclude list keeps async settle.
    ('ws-v1', '', 'ws-v1', True),
    # A workspace the enabler turns on (all mode covers it, it is on no
    # list): outside async admission, so no ticket and its settle is refused.
    ('ws-other', '', 'ws-other', False),
], ids=['overlap', 'excluded', 'enabled'])
def test_the_async_admission_table_in_all_mode(env, pilots, overlap, exclude, admitted):
    """Async admission follows the fast path's coverage in all mode, not its
    switch: the authorize's projection carries a ticket (shape C) exactly
    when admitted, and a settle carrying a ticket issued before is accepted
    (202) or answered not_eligible (200) the same way."""
    store, db, rt, cfg = env
    body, auth, _key = prepare(env)  # Ticket issued before all mode turned on.
    _fastpath_all_mode(cfg, pilots=pilots, overlap=overlap, exclude=exclude)
    snapshot = billing.parse_snapshot(json.dumps(WIRE['billing_snapshot']))
    projection = snapshot_projection(authorization=auth, snapshot=snapshot, requested=billing.Eligibility(),
                                     runtime=rt, settings=cfg, now=NOW)
    assert projection['async_eligible'] is admitted
    assert ('settlement_ticket' in projection) is admitted
    result = call(env, body)
    assert result.status_code == (202 if admitted else 200)
    assert bool(db.settle_outbox) is admitted
    if not admitted:
        assert json.loads(result.body)['data']['reason'] == 'not_eligible'


@pytest.mark.parametrize('overlap,exclude,reserved,admitted', [
    # Every workspace: one the fast path covers, on no list.
    ('', '', '', True),
    # One the fast path's exclude list names (a probe).
    ('', 'ws-v1', '', True),
    # The overlap workspace, with another workspace reserved.
    ('ws-v1', '', 'ws-other', True),
    # A reserved workspace stays outside: no ticket, its settle refused.
    ('', '', 'ws-v1', False),
], ids=['covered', 'excluded', 'overlap', 'reserved'])
def test_the_async_admission_table_in_all_mode_with_no_pilot_set(env, overlap, exclude, reserved, admitted):
    """Section 9.1: all mode with the async pilot set empty admits every
    workspace but the reserved list's. The authorize's projection carries a
    ticket (shape C) exactly when admitted, and a settle carrying a ticket
    issued before is accepted (202) or answered not_eligible (200) alike."""
    store, db, rt, cfg = env
    body, auth, _key = prepare(env)  # Ticket issued before all mode turned on.
    _fastpath_all_mode(cfg, pilots='', overlap=overlap, exclude=exclude, reserved=reserved)
    snapshot = billing.parse_snapshot(json.dumps(WIRE['billing_snapshot']))
    projection = snapshot_projection(authorization=auth, snapshot=snapshot, requested=billing.Eligibility(),
                                     runtime=rt, settings=cfg, now=NOW)
    assert projection['async_eligible'] is admitted
    assert ('settlement_ticket' in projection) is admitted
    result = call(env, body)
    assert result.status_code == (202 if admitted else 200)
    assert bool(db.settle_outbox) is admitted
    if not admitted:
        assert json.loads(result.body)['data']['reason'] == 'not_eligible'


def test_a_leased_authorization_takes_no_ticket_with_every_workspace_admitted(env, monkeypatch):
    """Section 9.1's rule of the request: with every workspace admitted, an
    authorization the pilot leased outside the overlap list gets the
    admission-off answer (shape B, no ticket), so the enclave settles it
    synchronously through the lease, while an authorization of the same
    workspace the pilot did not lease is ticketed. A ticket a leased
    authorization does hold (issued while its workspace was on the overlap
    list) is still honoured: the settle is accepted on the ticket's claims
    and the drain finishes it through the lease, once."""
    from tests.test_fastpath_frontdoor import _Door, _transport
    from trusted_router.routes.internal import gateway
    from trusted_router.services import fastpath_frontdoor as fd

    store, db, rt, cfg = env
    _fastpath_all_mode(cfg, pilots='', overlap='ws-v1', exclude='')
    body, auth, _key = prepare(env, authorize=LEASED)
    assert auth.fastpath_envelope == 'sealed-overlap' and body['settlement_ticket']
    _fastpath_all_mode(cfg, pilots='', overlap='', exclude='')
    snapshot = billing.parse_snapshot(json.dumps(WIRE['billing_snapshot']))

    def answer(authorization):
        return snapshot_projection(authorization=authorization, snapshot=snapshot,
                                   requested=billing.Eligibility(), runtime=rt, settings=cfg, now=NOW)

    leased = answer(auth)
    assert list(leased) == ['async_eligible', 'billing_snapshot', 'billing_snapshot_hash']
    assert leased['async_eligible'] is False
    cfg.async_settle_enabled = False
    assert json.dumps(answer(auth)) == json.dumps(leased)
    cfg.async_settle_enabled = True
    unleased = answer(dataclasses.replace(auth, fastpath_envelope=None))
    assert unleased['async_eligible'] is True and unleased['settlement_ticket']

    charge = body['terminal']['charge_micro']
    door = _Door({'/v1/settle': {'Status': 'won', 'Kind': 'settle', 'Charge': charge, 'Outcome': '',
                                 'Cost': 0, 'CostKnown': False}})
    client = fd.FrontDoorClient(lambda _budget: ('10.0.0.1:8080',), timeout_seconds=60.0, clock=lambda: 0.0,
                                transport=_transport({'10.0.0.1:8080': door}))
    monkeypatch.setattr(gateway, '_fastpath_client', client)
    assert call(env, body).status_code == 202
    assert door.seen == []
    assert _drain_async()['outcomes'] == {'settled_now': 1}
    ((path, sent),) = door.seen
    assert path == '/v1/settle' and sent['Envelope'] == 'sealed-overlap' and sent['Charge'] == charge
    assert store.get_gateway_authorization(auth.id).finalization_outcome == 'settled'


def test_a_leased_authorization_of_the_overlap_workspace_is_ticketed_in_all_mode(env):
    """#2309's leased authorization in both pilots, in all mode: still
    ticketed (shape C) through the overlap list."""
    cfg = env[3]
    _fastpath_all_mode(cfg, pilots='ws-v1', overlap='ws-v1', exclude='')
    body, auth, _key = prepare(env, authorize=LEASED)
    assert auth.fastpath_envelope == 'sealed-overlap'
    assert body['settlement_ticket']


@pytest.mark.parametrize('tier', [2, 3])
@pytest.mark.parametrize('amount', [5000000, 5000001])
def test_pilot_settle_cap_override(env, tier, amount):
    from trusted_router.services.async_settle import Admission
    body, _, _ = prepare(env)
    env[3].async_settle_pilot_cap_micro = 5000000
    env[2].admission.entries.clear()
    env[2].admission.read = lambda _: Admission(amount, tier)
    response = call(env, body)
    assert response.status_code == (202 if amount <= 5000000 else 200)
    assert bool(env[1].settle_outbox) is (amount <= 5000000)


@pytest.mark.parametrize('flip', ['admission', 'allowlist', 'fleet_health'])
def test_pilot_rollback_drains_truthfully(env, flip):
    body, auth, key = prepare(env)
    assert call(env, body).status_code == 202
    principal = SimpleNamespace(workspace=SimpleNamespace(id='ws-v1'), api_key=key)
    sid = auth.id + '.settle'
    assert status(sid, principal)['data']['trusted_router_settlement']['settlement_status'] == 'pending'
    if flip == 'admission':
        env[3].async_settle_enabled = False
    elif flip == 'allowlist':
        env[3].async_settle_pilot_workspaces = 'ws-v2'
        env[3].parse_pilot_workspaces()
    else:
        env[2].admission.health = None
    assert call(env, body).status_code == 202
    assert status(sid, principal)['data']['trusted_router_settlement']['settlement_status'] == 'pending'
    assert env[3].async_settle_protection
    assert _drain_async()['outcomes'] == {'settled_now': 1}
    terminal = status(sid, principal)['data']['trusted_router_settlement']
    assert terminal['settlement_status'] == 'settled' and terminal['cost_microdollars'] == 2
    assert call(env, body).status_code == 200
    env[3].async_settle_enabled = False
    env[3].async_settle_protection = False
    assert status(sid, principal)['data']['trusted_router_settlement']['settlement_status'] == 'settled'


def test_pilot_durable_fleet_health_flip(env):
    from tests.test_async_settle_drain import healthy
    from trusted_router.services.async_settle import Admission, AdmissionCache
    from trusted_router.storage_gcp_async_admission import (
        HEALTH_ID,
        HEALTH_KIND,
        publish_health,
        read_health,
    )
    body, auth, key = prepare(env)
    publish_health(env[1])
    env[1].rows[(HEALTH_KIND, HEALTH_ID)].body = json.dumps(healthy())
    clock = [40.]
    cache = AdmissionCache(lambda _: Admission(0, 2), clock=lambda: clock[0],
                           wall_clock=lambda: 100., health_read=lambda: read_health(env[1]))
    env[2].admission = cache
    assert call(env, body).status_code == 202
    env[1].rows[(HEALTH_KIND, HEALTH_ID)].body = json.dumps(healthy(complete=False))
    clock[0] += 1
    assert not cache.eligible('ws-v1', 5000000)
    assert call(env, body).status_code == 202
    assert _drain_async()['outcomes'] == {'settled_now': 1}
    principal = SimpleNamespace(workspace=SimpleNamespace(id='ws-v1'), api_key=key)
    assert status(auth.id + '.settle', principal)['data']['trusted_router_settlement']['settlement_status'] == 'settled'


# 2026-10-31: every async-v1 handoff from europe-west4 timed out. Its batch DML
# and commit are serial round trips to the US leader, longer than the 500 ms
# handoff, and each timed-out attempt left row locks for the retries of the
# same identity. Fresh acceptance is scoped to measured serving regions.
ACCEPT = 'us-central1,us-east4'


def _regional(env, serving, accept=ACCEPT):
    cfg = settings(settle_outbox_enabled=True, serving_region=serving, async_settle_accept_regions=accept)
    env[0].trust_settings = cfg
    return (*env[:3], cfg)


def _count_transactions(env, monkeypatch):
    run = env[1].run_in_transaction
    calls = []

    def counted(fn, **kwargs):
        calls.append(kwargs.get('transaction_tag'))
        return run(fn, **kwargs)

    monkeypatch.setattr(env[1], 'run_in_transaction', counted)
    return calls


@pytest.mark.parametrize('raw,expected', [('', frozenset()), (' , ', frozenset()),
                                          (' us-central1,us-east4,us-central1 ', frozenset({'us-central1', 'us-east4'}))])
def test_accept_regions_parse(raw, expected):
    assert settings(async_settle_accept_regions=raw).async_settle_accept_region_ids == expected


@pytest.mark.parametrize('raw', ['US-central1', 'us_central1', 'us central1', 'a' * 33])
def test_accept_regions_reject_invalid(raw):
    with pytest.raises(ValueError, match='invalid async settle accept region set'):
        settings(async_settle_accept_regions=raw)


@pytest.mark.parametrize('accept,serving,allowed', [
    ('', '', True), ('', 'europe-west4', True), (ACCEPT, 'us-central1', True), (ACCEPT, 'us-east4', True),
    (ACCEPT, 'europe-west4', False), (ACCEPT, 'southamerica-east1', False),
    # The primary_region fallback must not opt an unpinned boot in.
    (ACCEPT, '', False),
])
def test_accept_region_needs_explicit_listed_serving_pin(accept, serving, allowed):
    cfg = settings(async_settle_accept_regions=accept, serving_region=serving, primary_region='us-central1')
    assert cfg.async_settle_accept_region_allowed() is allowed


@pytest.mark.parametrize('serving', ['europe-west4', ''])
def test_region_outside_accept_set_opens_no_transaction(env, monkeypatch, caplog, serving):
    import logging
    body, auth, key = prepare(env)
    env = _regional(env, serving)
    before = copy.deepcopy((env[1].typed, env[1].gateway_authorizations, env[1].reservations))
    calls = _count_transactions(env, monkeypatch)
    with caplog.at_level(logging.INFO, logger=handler.logger.name):
        result = call(env, body)
    assert result.status_code == 200
    assert json.loads(result.body) == json.loads((ROOT/'sync_required_v1.json').read_text())['unsupported_cohort']
    assert calls == []
    assert not env[1].settle_outbox
    assert (env[1].typed, env[1].gateway_authorizations, env[1].reservations) == before
    assert 'metric=async_settle_region_not_accepting' in caplog.text
    # The synchronous snapshot recovery the enclave falls back to still books once.
    assert call(env, body, synchronous=True).status_code == 200
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 2
    assert _typed_key(env[1], key.hash)['usage'] == 2
    assert not env[1].settle_outbox


def test_region_outside_accept_set_still_resolves_accepted_intent(env):
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202  # accepted in a listed region
    europe = _regional(env, 'europe-west4')
    retry = call(europe, body)
    assert retry.status_code == 202
    assert json.loads(retry.body)['data']['acceptance']['status'] == 'duplicate'
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 0
    assert call(europe, body, synchronous=True).status_code == 200
    assert env[1].settle_outbox[(auth.id, 'settle')]['status'] == 'done'
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 2


def test_region_gate_runs_after_ticket_authority(env):
    rt = env[2]
    body, _, _ = prepare(env)
    claims = verify_lookup_ticket(body['settlement_ticket'], [rt.signer.trusted], NOW).model_dump()
    claims['journal_region'] = 'europe-west4'
    body['settlement_ticket'] = rt.signer.sign(claims, NOW)
    body['terminal']['journal_region'] = 'europe-west4'
    with pytest.raises(HTTPException) as exc:
        call(_regional(env, 'europe-west4'), body)
    assert exc.value.status_code == 401


def test_listed_region_still_accepts(env, monkeypatch):
    body, auth, _ = prepare(env)
    env = _regional(env, 'us-east4')
    calls = _count_transactions(env, monkeypatch)
    assert call(env, body).status_code == 202
    assert calls == ['tr_async_settle_enqueue']
    assert env[1].settle_outbox[(auth.id, 'settle')]['async_version'] == 1


@pytest.mark.parametrize('serving,code', [('', 503), ('europe-west4', 200)], ids=['ungated', 'europe-gated'])
def test_cross_region_handoff_model(env, monkeypatch, caplog, serving, code):
    """The incident's shape: the batch returns after the 500 ms handoff."""
    import logging
    body, _, _ = prepare(env)
    if serving:
        env = _regional(env, serving)
    clock = [100.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    original = _FakeTransaction.batch_update
    batches = []

    def leader_round_trips(self, statements, *args, **kwargs):
        batches.append(len(statements))
        clock[0] += .55  # begin + DML from europe-west4 to the US leader
        return original(self, statements, *args, **kwargs)

    monkeypatch.setattr(_FakeTransaction, 'batch_update', leader_round_trips)
    with caplog.at_level(logging.INFO, logger=handler.logger.name):
        if code == 503:
            with pytest.raises(HTTPException) as exc:
                handler.handle(json.dumps(body).encode(), kind='settle', runtime=env[2],
                               settings=env[3], started=100.0)
            assert exc.value.status_code == 503
            assert batches == [4]
            assert 'metric=async_settle_unknown_outcome reason=DeadlineExceeded ' in caplog.text
            assert 'metric=async_settle_rejected' in caplog.text
        else:
            result = handler.handle(json.dumps(body).encode(), kind='settle', runtime=env[2],
                                    settings=env[3], started=100.0)
            assert result.status_code == code
            assert json.loads(result.body)['data']['reason'] == 'unsupported_cohort'
            assert batches == []
            assert 'unknown_outcome' not in caplog.text
    assert not env[1].settle_outbox


def test_unknown_outcome_names_only_the_exception_class(env, monkeypatch, caplog):
    import logging

    from google.api_core.exceptions import DeadlineExceeded
    body, auth, _ = prepare(env)

    def lost(fn, **kwargs):
        raise DeadlineExceeded('lost reply for ' + auth.id)

    monkeypatch.setattr(env[1], 'run_in_transaction', lost)
    with caplog.at_level(logging.INFO, logger=handler.logger.name):
        with pytest.raises(HTTPException) as exc:
            call(env, body)
    assert exc.value.status_code == 503
    lines = [r.getMessage() for r in caplog.records if 'unknown_outcome' in r.getMessage()]
    assert lines == ['metric=async_settle_unknown_outcome reason=DeadlineExceeded value=1'] * 2
    assert auth.id not in caplog.text


def test_rollout_pins_accept_regions_to_measured_regions():
    rollout = (Path(__file__).parents[1] / 'scripts/deploy/rollout.sh').read_text()
    pins = [line.strip().strip('"') for line in rollout.splitlines()
            if line.strip().startswith('"TR_ASYNC_SETTLE_ACCEPT_REGIONS=')]
    assert pins == ['TR_ASYNC_SETTLE_ACCEPT_REGIONS=' + ACCEPT]
    cfg = settings(async_settle_accept_regions=pins[0].split('=', 1)[1], serving_region='europe-west4')
    assert not cfg.async_settle_accept_region_allowed()


@pytest.mark.parametrize(('surface', 'kind', 'attached'), [
    ('internal', 'settle', True), ('internal', 'refund', False), ('combined', 'settle', False),
])
def test_the_internal_surface_attaches_a_settles_refill_to_its_intent(env, surface, kind, attached):
    """The internal surface owns no payments: an accepted settle's intent
    carries its auto-refill work for the payment-owning refill drain, as
    the gateway's own settle intent does there. Elsewhere the in-process
    follow-ups make the check."""
    env[3].service_surface = surface
    body, auth, _ = prepare(env, kind=kind)
    assert call(env, body).status_code == 202
    row = env[1].settle_outbox[(auth.id, kind)]
    assert row['auto_refill_workspace_id'] == ('ws-v1' if attached else None)
    assert row['auto_refill_status'] == ('pending' if attached else None)


def test_a_fresh_synchronous_settle_on_the_internal_surface_is_left_to_the_older_wire(env):
    """A fresh synchronous apply writes no intent, so on the internal surface
    its refill would ride nothing. As the gateway's own settle there, it is
    refused before any money moves; the gateway's older-wire copy settles it
    with the refill attached."""
    env[3].service_surface = 'internal'
    body, auth, _ = prepare(env)
    before = copy.deepcopy(env[1].typed)
    with pytest.raises(HTTPException) as refused:
        call(env, body, synchronous=True)
    assert refused.value.status_code == 503
    assert env[1].typed == before and not env[1].settle_outbox
    assert not env[1].reservations[auth.credit_reservation_id]['settled']


def test_a_synchronous_settle_notes_its_refill_before_its_row_is_resolved(env, monkeypatch):
    """The note follows the apply that books the charge, ahead of the
    resolve: a resolve that fails leaves no row a later pass would note."""
    from trusted_router.services import refill_followups, settle_outbox_drain

    noted: list[tuple[str | None, str | None]] = []
    monkeypatch.setattr(refill_followups.FOLLOW_UPS, 'note', lambda workspace_id, authorization_id: noted.append(
        (workspace_id, authorization_id)))

    def resolve_fails(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError('resolve failed')

    monkeypatch.setattr(settle_outbox_drain, '_resolve_row', resolve_fails)
    body, auth, _ = prepare(env)
    with pytest.raises(RuntimeError, match='resolve failed'):
        call(env, body, synchronous=True)
    assert env[1].reservations[auth.credit_reservation_id]['actual_micro'] == 2
    assert noted == [('ws-v1', auth.id)]


def assert_sync_call_budget_uses_only_injected_time(env, body, monkeypatch, *, elapsed: str) -> None:
    """Assert an unpinned synchronous call() spends its 2 s budget only on
    injected time and restores all four clock attributes afterwards."""
    from google.api_core.exceptions import DeadlineExceeded

    from trusted_router import async_settle_timing as timing
    from trusted_router import storage_gcp_async_settle, storage_gcp_io
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    before = (handler.time, storage_gcp_async_settle.time, storage_gcp_io.time, timing.monotonic)
    observed: list[tuple[float | None, float]] = []
    # (255.901148817 + 2) - 255.901148817 rounds to 2.0000000000000284.
    clock = [255.901148817]
    original_mark = SpannerSettleOutbox.mark

    def mark_with_observation(self: Any, *args: Any, **kwargs: Any) -> Any:
        observed.append((storage_gcp_io.shared_rpc_budget_remaining(), storage_gcp_io.time.monotonic()))
        if elapsed == 'injected':
            clock[0] += 2.001
        return original_mark(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, 'mark', mark_with_observation)
        if elapsed == 'injected':
            patch.setattr(time, 'monotonic', lambda: clock[0])
            with pytest.raises(HTTPException) as exc:
                call(env, body, synchronous=True)
            assert exc.value.status_code == 503
            assert isinstance(exc.value.__cause__, DeadlineExceeded)
            assert 'TrustedRouter shared RPC deadline exceeded' in str(exc.value.__cause__)
        else:
            assert call(env, body, synchronous=True).status_code == 200
    assert len(observed) == 1
    remaining, at = observed[0]
    assert remaining == (at + 2) - at
    assert handler.time is before[0]
    assert storage_gcp_async_settle.time is before[1]
    assert storage_gcp_io.time is before[2]
    assert timing.monotonic is before[3]


@pytest.mark.parametrize('elapsed', ['runner', 'injected'])
def test_call_helper_budget_is_spent_only_by_injected_time(env, monkeypatch, elapsed):
    """call() pins unpinned settle-handler clocks so callers outside
    conftest._SETTLE_HANDLER_BUDGET_FILES cannot lose the 2 s budget to runner
    load, while tests that patch time.monotonic still enforce the deadline."""
    from trusted_router import storage_gcp_async_settle, storage_gcp_io

    for module in (handler, storage_gcp_async_settle, storage_gcp_io):
        monkeypatch.setattr(module, 'time', time)

    body, _, _ = prepare(env)
    assert call(env, body, synchronous=True).status_code == 200
    assert_sync_call_budget_uses_only_injected_time(env, body, monkeypatch, elapsed=elapsed)


@pytest.mark.parametrize('elapsed', ['runner', 'injected'])
def test_call_helper_async_enqueue_budget_is_spent_only_by_injected_time(env, monkeypatch, elapsed):
    """Unpinned async call() pins storage_gcp_async_settle.time alongside
    handler.time and storage_gcp_io.time, spending the 0.5 s enqueue budget
    only on injected time."""
    from google.api_core.exceptions import DeadlineExceeded

    from trusted_router import async_settle_timing as timing
    from trusted_router import storage_gcp_async_settle, storage_gcp_io

    for module in (handler, storage_gcp_async_settle, storage_gcp_io):
        monkeypatch.setattr(module, 'time', time)
    before = (handler.time, storage_gcp_async_settle.time, storage_gcp_io.time, timing.monotonic)

    body, _, _ = prepare(env)
    # (255.901148817 + 0.5) - 255.901148817 also exercises float rounding.
    clock = [255.901148817]
    enqueue_budgets: list[tuple[float, float]] = []
    rpc_budgets: list[tuple[float | None, float]] = []
    enqueue_clock_deltas: list[float] = []

    original_run_tx = storage_gcp_async_settle.run_in_transaction_with_retry
    original_batch = _FakeTransaction.batch_update

    def observe_run_tx(*args: Any, **kwargs: Any) -> Any:
        enqueue_budgets.append((kwargs['total_budget_seconds'], storage_gcp_async_settle.time.monotonic()))
        return original_run_tx(*args, **kwargs)

    def observe_batch(self: Any, *args: Any, **kwargs: Any) -> Any:
        at = storage_gcp_io.time.monotonic()
        rpc_budgets.append((storage_gcp_io.shared_rpc_budget_remaining(), at))
        result = original_batch(self, *args, **kwargs)
        if elapsed == 'injected':
            # Cross the 0.5 s async enqueue deadline without crossing the 2 s handler budget.
            clock[0] += 0.501
        else:
            # Let the real monotonic clock advance; the pinned enqueue clock must stay frozen.
            assert is_real_monotonic(time.monotonic)
            before_enqueue_clock = storage_gcp_async_settle.time.monotonic()
            t0 = time.monotonic()
            while time.monotonic() <= t0:
                pass
            after_enqueue_clock = storage_gcp_async_settle.time.monotonic()
            enqueue_clock_deltas.append(after_enqueue_clock - before_enqueue_clock)
            assert after_enqueue_clock == handler.time.monotonic()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(storage_gcp_async_settle, 'run_in_transaction_with_retry', observe_run_tx)
        patch.setattr(_FakeTransaction, 'batch_update', observe_batch)
        if elapsed == 'injected':
            patch.setattr(time, 'monotonic', lambda: clock[0])
            with pytest.raises(HTTPException) as exc:
                call(env, body)
            assert exc.value.status_code == 503
            assert isinstance(exc.value.__cause__, DeadlineExceeded)
            assert 'Async handoff budget exhausted before commit' in str(exc.value.__cause__)
        else:
            assert call(env, body).status_code == 202
            assert enqueue_clock_deltas == [0.0]

    assert len(enqueue_budgets) == 1
    enqueue_remaining, enqueue_at = enqueue_budgets[0]
    assert enqueue_remaining == (enqueue_at + 0.5) - enqueue_at
    assert len(rpc_budgets) == 1
    rpc_remaining, rpc_at = rpc_budgets[0]
    assert rpc_remaining == ((rpc_at + 0.5) - 0.05) - rpc_at
    assert handler.time is before[0]
    assert storage_gcp_async_settle.time is before[1]
    assert storage_gcp_io.time is before[2]
    assert timing.monotonic is before[3]


@pytest.mark.parametrize('raises', [False, True], ids=['success', 'error'])
def test_injected_handler_time_restores_all_clocks_on_success_and_error(env, monkeypatch, raises):
    """Unpinned calls pin timing.monotonic and restore all four clock attributes."""
    from trusted_router import async_settle_timing as timing
    from trusted_router import storage_gcp_async_settle, storage_gcp_io

    for module in (handler, storage_gcp_async_settle, storage_gcp_io):
        monkeypatch.setattr(module, 'time', time)
    assert is_real_monotonic(timing.monotonic)
    before = (handler.time, storage_gcp_async_settle.time, storage_gcp_io.time, timing.monotonic)

    seen_timing: list[Any] = []
    original_parse = handler.parse

    def observe_parse(raw: bytes) -> Any:
        seen_timing.append(timing.monotonic)
        return original_parse(raw)

    monkeypatch.setattr(handler, 'parse', observe_parse)
    body, _, _ = prepare(env)
    if raises:
        body['settlement_ticket'] = 'invalid'

    try:
        if raises:
            with pytest.raises(HTTPException) as exc:
                call(env, body)
            assert exc.value.status_code == 401
        else:
            assert call(env, body).status_code == 202
        after = (handler.time, storage_gcp_async_settle.time, storage_gcp_io.time, timing.monotonic)
    finally:
        # A failure here must not leave a leaked timing clock to later tests.
        timing.monotonic = before[3]

    assert len(seen_timing) == 1 and seen_timing[0] is not before[3]
    assert after[0] is before[0]
    assert after[1] is before[1]
    assert after[2] is before[2]
    assert after[3] is before[3]


@pytest.mark.parametrize('attr_kind', ['handler', 'enqueue', 'io', 'timing'])
def test_a_clock_patched_inside_call_never_outlives_the_test(monkeypatch, attr_kind):
    """A clock patched via the test's monkeypatch inside call() is kept for the
    test and never leaves the temporary PassClock behind after teardown."""
    from trusted_router import async_settle_timing as timing
    from trusted_router import storage_gcp_async_settle, storage_gcp_io

    for module in (handler, storage_gcp_async_settle, storage_gcp_io):
        monkeypatch.setattr(module, 'time', time)
    assert is_real_monotonic(timing.monotonic)
    before = (handler.time, storage_gcp_async_settle.time, storage_gcp_io.time, timing.monotonic)

    targets: dict[str, tuple[Any, str]] = {
        'handler': (handler, 'time'),
        'enqueue': (storage_gcp_async_settle, 'time'),
        'io': (storage_gcp_io, 'time'),
        'timing': (timing, 'monotonic'),
    }
    target, attr = targets[attr_kind]
    # Stands in for the test's function-scoped monkeypatch, so its teardown
    # can be observed here.
    test_monkeypatch = pytest.MonkeyPatch()
    kept = False
    original_parse = handler.parse
    try:
        with _env_context(test_monkeypatch) as local_env:
            body, _, _ = prepare(local_env)
            own: Any = None

            def patch_inside(raw: bytes) -> Any:
                nonlocal own
                now = handler.time.monotonic()
                own = (lambda: now) if attr_kind == 'timing' else SimpleNamespace(
                    monotonic=lambda: now, time=time.time,
                )
                assert getattr(target, attr) is not before[list(targets).index(attr_kind)]
                # Saves the temporary pin as the value its teardown restores
                # unless the pin was recorded in test_monkeypatch first.
                test_monkeypatch.setattr(target, attr, own)
                return original_parse(raw)

            test_monkeypatch.setattr(handler, 'parse', patch_inside)
            assert call(local_env, body).status_code == 202
            kept = own is not None and getattr(target, attr) is own
    finally:
        test_monkeypatch.undo()  # The test's teardown.
        after_teardown = (handler.time, storage_gcp_async_settle.time, storage_gcp_io.time, timing.monotonic)
        # A failure here must not leave a temporary clock to later tests.
        handler.time = before[0]
        storage_gcp_async_settle.time = before[1]
        storage_gcp_io.time = before[2]
        timing.monotonic = before[3]

    assert kept
    assert after_teardown[0] is before[0], after_teardown[0]
    assert after_teardown[1] is before[1], after_teardown[1]
    assert after_teardown[2] is before[2], after_teardown[2]
    assert after_teardown[3] is before[3], after_teardown[3]


def test_call_accepts_explicit_monkeypatch_context_and_rejects_unanchored_replacement(env, monkeypatch):
    """Callers using monkeypatch.context() can pass it so context exit does not
    revive PassClock; unanchored replacements without any monkeypatch fail loudly."""
    from trusted_router import async_settle_timing as timing
    from trusted_router import storage_gcp_async_settle, storage_gcp_io

    for module in (handler, storage_gcp_async_settle, storage_gcp_io):
        monkeypatch.setattr(module, 'time', time)
    original_timing = timing.monotonic
    body, _, _ = prepare(env)
    own = SimpleNamespace(monotonic=lambda: 5.0, time=time.time)
    original_parse = handler.parse

    with monkeypatch.context() as patch:
        def patch_inside(raw: bytes) -> Any:
            patch.setattr(handler, 'time', own)
            return original_parse(raw)

        patch.setattr(handler, 'parse', patch_inside)
        assert call(env, body, monkeypatch=patch).status_code == 202
        assert handler.time is own
    assert handler.time is time
    assert storage_gcp_async_settle.time is time
    assert storage_gcp_io.time is time
    assert timing.monotonic is original_timing

    # With monkeypatch=None, replacing a pinned clock raises rather than
    # letting a later teardown restore the temporary clock.
    try:
        with pytest.raises(RuntimeError, match='without a monkeypatch'):
            with _injected_handler_time():
                handler.time = own
    finally:
        handler.time = time
        storage_gcp_async_settle.time = time
        storage_gcp_io.time = time
        timing.monotonic = original_timing


def test_env_monkeypatch_survives_out_of_order_teardown():
    """Each env carries its own monkeypatch on env[0], so out-of-order
    generator teardown cannot clear or corrupt another env's monkeypatch."""
    mp_a, mp_b = pytest.MonkeyPatch(), pytest.MonkeyPatch()
    ctx_a, ctx_b = _env_context(mp_a), _env_context(mp_b)
    env_a = ctx_a.__enter__()
    env_b = ctx_b.__enter__()
    try:
        assert _env_monkeypatch(env_a) is mp_a
        assert _env_monkeypatch(env_b) is mp_b
        ctx_a.__exit__(None, None, None)
        assert _env_monkeypatch(env_a) is None
        assert _env_monkeypatch(env_b) is mp_b
        assert _env_monkeypatch((*env_b[:3], env_b[3])) is mp_b
        ctx_b.__exit__(None, None, None)
        assert _env_monkeypatch(env_b) is None
    finally:
        if _env_monkeypatch(env_b) is not None:
            ctx_b.__exit__(None, None, None)
        if _env_monkeypatch(env_a) is not None:
            ctx_a.__exit__(None, None, None)
        mp_b.undo()
        mp_a.undo()


@pytest.mark.parametrize('pinned_name', ['handler', 'io', 'enqueue', 'handler_and_enqueue'])
@pytest.mark.parametrize('origin_kind', ['behind', 'ahead'])
def test_partial_pins_keep_all_clocks_in_one_domain(env, monkeypatch, pinned_name, origin_kind):
    """When only some settle modules are pinned, _injected_handler_time seeds
    the remaining modules in the existing pinned clock domain."""
    from trusted_router import async_settle_timing as timing
    from trusted_router import storage_gcp_async_settle, storage_gcp_io
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    for module in (handler, storage_gcp_async_settle, storage_gcp_io):
        monkeypatch.setattr(module, 'time', time)

    origin = 0.0 if origin_kind == 'behind' else time.monotonic() + 10_000.0
    pinned_clock = SimpleNamespace(monotonic=lambda: origin, time=time.time)
    pinned_modules = {
        'handler': (handler,),
        'io': (storage_gcp_io,),
        'enqueue': (storage_gcp_async_settle,),
        'handler_and_enqueue': (handler, storage_gcp_async_settle),
    }[pinned_name]
    for module in pinned_modules:
        monkeypatch.setattr(module, 'time', pinned_clock)

    body, _, _ = prepare(env)
    before = (handler.time, storage_gcp_async_settle.time, storage_gcp_io.time, timing.monotonic)

    enqueue_budgets: list[float] = []
    rpc_budgets: list[float | None] = []
    sync_budgets: list[float | None] = []

    original_run_tx = storage_gcp_async_settle.run_in_transaction_with_retry
    original_batch = _FakeTransaction.batch_update
    original_mark = SpannerSettleOutbox.mark

    def observe_run_tx(*args: Any, **kwargs: Any) -> Any:
        enqueue_budgets.append(kwargs['total_budget_seconds'])
        return original_run_tx(*args, **kwargs)

    def observe_batch(self: Any, *args: Any, **kwargs: Any) -> Any:
        rpc_budgets.append(storage_gcp_io.shared_rpc_budget_remaining())
        return original_batch(self, *args, **kwargs)

    def observe_mark(self: Any, *args: Any, **kwargs: Any) -> Any:
        sync_budgets.append(storage_gcp_io.shared_rpc_budget_remaining())
        return original_mark(self, *args, **kwargs)

    monkeypatch.setattr(storage_gcp_async_settle, 'run_in_transaction_with_retry', observe_run_tx)
    monkeypatch.setattr(SpannerSettleOutbox, 'mark', observe_mark)

    with monkeypatch.context() as batch_patch:
        batch_patch.setattr(_FakeTransaction, 'batch_update', observe_batch)
        assert call(env, body).status_code == 202
    assert call(env, body, synchronous=True).status_code == 200

    assert enqueue_budgets == [(origin + 0.5) - origin]
    assert rpc_budgets == [((origin + 0.5) - 0.05) - origin]
    assert sync_budgets == [(origin + 2) - origin]
    assert handler.time is before[0]
    assert storage_gcp_async_settle.time is before[1]
    assert storage_gcp_io.time is before[2]
    assert timing.monotonic is before[3]


@pytest.mark.parametrize('pinned_name', ['global', 'handler', 'enqueue', 'io', 'handler_and_enqueue'])
def test_partial_pins_follow_advancing_clock(env, monkeypatch, pinned_name):
    """Advancing a partially pinned module's clock inside batch_update moves
    the unpinned peers live, matching global time.monotonic injection."""
    from google.api_core.exceptions import DeadlineExceeded

    from trusted_router import async_settle_timing as timing
    from trusted_router import storage_gcp_async_settle, storage_gcp_io

    for module in (handler, storage_gcp_async_settle, storage_gcp_io):
        monkeypatch.setattr(module, 'time', time)

    now = [100.0]
    if pinned_name == 'global':
        monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    else:
        pinned_modules = {
            'handler': (handler,),
            'enqueue': (storage_gcp_async_settle,),
            'io': (storage_gcp_io,),
            'handler_and_enqueue': (handler, storage_gcp_async_settle),
        }[pinned_name]
        # Storage-only pins need not expose wall time; the proxy falls back to time.
        pinned_clock = (
            SimpleNamespace(monotonic=lambda: now[0], time=time.time)
            if handler in pinned_modules
            else SimpleNamespace(monotonic=lambda: now[0])
        )
        for module in pinned_modules:
            monkeypatch.setattr(module, 'time', pinned_clock)

    body, _, _ = prepare(env)
    before = (handler.time, storage_gcp_async_settle.time, storage_gcp_io.time, timing.monotonic)

    before_readings: list[tuple[float, float, float]] = []
    after_readings: list[tuple[float, float, float]] = []
    after_rpc_remaining: list[float | None] = []
    original_batch = _FakeTransaction.batch_update

    def advance_in_batch(self: Any, *args: Any, **kwargs: Any) -> Any:
        before_readings.append((
            handler.time.monotonic(),
            storage_gcp_async_settle.time.monotonic(),
            storage_gcp_io.time.monotonic(),
        ))
        result = original_batch(self, *args, **kwargs)
        now[0] += 0.501
        after_readings.append((
            handler.time.monotonic(),
            storage_gcp_async_settle.time.monotonic(),
            storage_gcp_io.time.monotonic(),
        ))
        after_rpc_remaining.append(storage_gcp_io.shared_rpc_budget_remaining())
        return result

    monkeypatch.setattr(_FakeTransaction, 'batch_update', advance_in_batch)
    with pytest.raises(HTTPException) as exc:
        call(env, body)

    assert exc.value.status_code == 503
    assert isinstance(exc.value.__cause__, DeadlineExceeded)
    assert 'Async handoff budget exhausted before commit' in str(exc.value.__cause__)
    assert not env[1].settle_outbox
    assert before_readings == [(100.0, 100.0, 100.0)]
    assert after_readings == [(100.501, 100.501, 100.501)]
    assert after_rpc_remaining == [0.0]
    assert handler.time is before[0]
    assert storage_gcp_async_settle.time is before[1]
    assert storage_gcp_io.time is before[2]
    assert timing.monotonic is before[3]


def test_sync_retry_marks_non_object_settle_body_dead_and_retains_body(env):
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    env[1].settle_outbox[(auth.id, 'settle')]['settle_body'] = '[]'

    with pytest.raises(HTTPException) as exc:
        call(env, body, synchronous=True)

    assert exc.value.status_code == 503
    assert exc.value.headers == {'Retry-After': '1'}
    after = env[1].settle_outbox[(auth.id, 'settle')]
    assert after['status'] == 'dead'
    assert after['last_error'] == 'invalid_row'
    assert after['attempts'] == 1
    assert after['settle_body'] == '[]'
    assert after['next_attempt_at'] is None
    assert env[1].reservations[auth.credit_reservation_id]['settled'] is False
    assert env[1].gateway_authorizations[auth.id]['settled'] is False
