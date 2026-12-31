from __future__ import annotations

import copy
import json
import logging
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from google.api_core.exceptions import AlreadyExists, DeadlineExceeded
from pydantic import ValidationError

from tests.patience import HANG, HOLD, no_waiting
from tests.test_async_settle_drain import healthy
from tests.test_async_settle_handler import (
    NOW,
    _drain_async,
    assert_sync_call_budget_uses_only_injected_time,
    call,
    prepare,
    row_for,
)
from tests.test_async_settle_handler import env as env  # noqa: F401
from tests.test_async_settle_ticket import settings
from tests.test_settle_outbox_drain import _typed_credit, _typed_key
from trusted_router import billing_snapshot as billing
from trusted_router import storage_gcp_async_settle, storage_gcp_io
from trusted_router.async_settle_ticket import verify_lookup_ticket
from trusted_router.config import Settings
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import async_settle_memory as memory
from trusted_router.services.async_settle import (
    CACHE_SECONDS,
    Admission,
    AdmissionCache,
    DrainHealth,
)
from trusted_router.services.async_settle_admission_refresh import (
    ACTIVE_SECONDS,
    AdmissionRefresher,
    install,
)
from trusted_router.storage_gcp_async_settle import ReservationNotOpen


class Clock:
    def __init__(self):
        self.value = time.monotonic()

    def __call__(self):
        return self.value


class SharedClockTime:
    """``time`` for storage_gcp_io and storage_gcp_async_settle on the test's Clock.

    MemoryHandoff computes RPC deadlines from its injected clock, and both
    storage_gcp_io and storage_gcp_async_settle check them against their
    monotonic clocks. With a frozen fake clock and the real monotonic clock, a
    runner stalled for more than ATTEMPT_SECONDS after the clock was created
    saw every writer attempt expire before enqueue, which write_once records as
    a retry. Installed only around the writer's calls: the request path uses
    its own clock domain.
    """

    def __init__(self, clock):
        self.monotonic = clock

    def __getattr__(self, name):
        return getattr(time, name)


@contextmanager
def writer_clock(monkeypatch, clock):
    """Scope SharedClockTime around MemoryHandoff writer calls for both storage modules."""
    shared = SharedClockTime(clock)
    # The background writer runs in its own Context in production, so a nested
    # test call inside call() must not inherit the handler's RPC deadline.
    deadline_token = storage_gcp_io._SPANNER_RPC_DEADLINE.set(None)
    strict_token = storage_gcp_io._STRICT_RPC_DEADLINE.set(False)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(storage_gcp_io, 'time', shared)
            patch.setattr(storage_gcp_async_settle, 'time', shared)
            yield
    finally:
        storage_gcp_io._STRICT_RPC_DEADLINE.reset(strict_token)
        storage_gcp_io._SPANNER_RPC_DEADLINE.reset(deadline_token)


class ParkedThread:
    ident = None
    alive = True

    def is_alive(self):
        return self.alive


def _make_ram(env, *, kind='settle'):
    body, auth, key = prepare(env, kind=kind)
    env[3].async_settle_handoff_mode = 'memory'
    clock = Clock()
    writer = memory.MemoryHandoff(clock=clock)
    writer.thread = ParkedThread()
    env[2].memory = writer
    return body, auth, key, writer, clock


@pytest.fixture
def ram(env):
    body, _, _, writer, clock = _make_ram(env)
    return body, writer, clock


def reason(response):
    return json.loads(response.body)['data']['reason']


def status(response):
    return json.loads(response.body)['data']['acceptance']['status']


def forbidden(*args, **kwargs):
    raise AssertionError('storage must not be called by a memory handoff')


class ForbiddenStore:
    _database = object()  # Backend capability metadata, not a database call.

    def __getattr__(self, name):
        forbidden()


@pytest.fixture
def admission_rig():
    clock = Clock()
    read = Mock(return_value=Admission(0, 2))
    health = Mock(return_value=healthy(observed_at=100, worker_heartbeat=100))
    cache = AdmissionCache(read, clock=clock, health_read=health, wall_clock=lambda: 100)
    return SimpleNamespace(clock=clock, read=read, health=health, cache=cache,
                           worker=AdmissionRefresher(cache))


def test_cold_cached_only_miss_warms_via_read_ahead(admission_rig):
    rig = admission_rig
    assert not rig.cache.eligible('cold', 0, cached_only=True)
    rig.read.assert_not_called()
    rig.health.assert_not_called()
    rig.worker.refresh_once(now=rig.clock())
    rig.read.assert_called_once_with('cold')
    rig.health.assert_called_once_with()
    assert rig.cache.entries['cold'] == (rig.clock(), Admission(0, 2))
    assert rig.cache.eligible('cold', 0, cached_only=True)
    rig.read.assert_called_once_with('cold')
    rig.health.assert_called_once_with()


def test_stale_cached_only_miss_reactivates_read_ahead(admission_rig):
    rig = admission_rig
    stale = (rig.clock() - CACHE_SECONDS - 1, Admission(0, 2))
    rig.cache.entries['stale'] = stale
    rig.cache.evaluated_at['stale'] = rig.clock() - ACTIVE_SECONDS - 1
    assert not rig.cache.eligible('stale', 0, cached_only=True)
    assert rig.cache.entries['stale'] == stale
    rig.read.assert_not_called()
    rig.health.assert_not_called()
    rig.worker.refresh_once(now=rig.clock())
    rig.read.assert_called_once_with('stale')
    assert rig.cache.eligible('stale', 0, cached_only=True)
    rig.read.assert_called_once_with('stale')


def test_cached_only_miss_at_capacity_adds_no_entry(admission_rig):
    rig = admission_rig
    entries = {str(i): (rig.clock(), Admission(0, 2)) for i in range(4096)}
    rig.cache.entries = entries.copy()
    assert not rig.cache.eligible('cold', 0, cached_only=True)
    assert rig.cache.entries == entries
    assert rig.cache.evaluated_at['cold'] == rig.clock()
    rig.read.assert_not_called()
    rig.health.assert_not_called()
    rig.worker.refresh_once(now=rig.clock())
    rig.read.assert_not_called()
    assert 'cold' not in rig.cache.evaluated_at


@pytest.mark.parametrize('cached_only', [False, True])
@pytest.mark.parametrize('fresh_health', [False, True])
def test_placeholder_is_never_admission_evidence(admission_rig, cached_only, fresh_health):
    rig = admission_rig
    rig.cache.entries['cold'] = (float('-inf'), None)
    if fresh_health:
        rig.cache.health = DrainHealth(rig.clock(), 0)
    runtime = SimpleNamespace(admission=rig.cache)
    assert handler.admission_reason(runtime, 'cold', 0) == 'admission_stale'
    rig.read.side_effect = RuntimeError('no evidence available')
    assert not rig.cache.eligible('cold', 0, cached_only=cached_only)
    assert rig.read.call_count == (0 if cached_only else 1)


def test_full_path_reads_placeholder_once(admission_rig):
    rig = admission_rig
    rig.cache.entries['cold'] = (float('-inf'), None)
    assert rig.cache.eligible('cold', 0)
    assert rig.cache.entries['cold'] == (rig.clock(), Admission(0, 2))
    assert rig.cache.eligible('cold', 0)
    rig.read.assert_called_once_with('cold')
    rig.health.assert_called_once_with()


def test_full_path_capacity_prunes_placeholder(admission_rig):
    rig = admission_rig
    rig.cache.entries = {str(i): (rig.clock(), Admission(0, 2)) for i in range(4095)}
    rig.cache.entries['placeholder'] = (float('-inf'), None)
    rig.cache.evaluated_at['placeholder'] = rig.clock()
    assert rig.cache.eligible('new', 0)
    assert len(rig.cache.entries) == 4096
    assert 'placeholder' not in rig.cache.entries
    assert 'placeholder' not in rig.cache.evaluated_at
    rig.read.assert_called_once_with('new')


@pytest.mark.parametrize('value', [Admission(0, 0), Admission(11, 1), Admission(11, 2), Admission(-1, 2)])
def test_placeholder_refresh_preserves_tier_and_amount_checks(admission_rig, value):
    rig = admission_rig
    rig.read.return_value = value
    assert not rig.cache.eligible('cold', 10, cached_only=True)
    rig.worker.refresh_once(now=rig.clock())
    rig.read.assert_called_once_with('cold')
    assert not rig.cache.eligible('cold', 10, cached_only=True)
    rig.read.assert_called_once_with('cold')
    if value.pending_micro < 0:
        assert rig.cache.entries['cold'] == (float('-inf'), None)


@pytest.mark.parametrize('initial_reader', ['full', 'read_ahead'])
@pytest.mark.parametrize('cached_only', [True, False])
def test_health_failure_preserves_cached_evidence_until_expiry(admission_rig, initial_reader, cached_only):
    rig = admission_rig
    rig.clock.value = 0
    if initial_reader == 'full':
        assert rig.cache.eligible('initial', 0)
    else:
        assert not rig.cache.eligible('initial', 0, cached_only=True)
        rig.worker.refresh_once(now=0)
    evidence = rig.cache.health
    assert evidence == DrainHealth(0, 1)
    rig.clock.value = 2
    # Read-ahead supplies fresh workspace evidence so only health expires at 5.
    assert not rig.cache.eligible('fresh', 0, cached_only=True)
    rig.health.side_effect = RuntimeError('health unavailable')
    rig.worker.refresh_once(now=2)
    assert rig.cache.entries['fresh'] == (2, Admission(0, 2))
    assert rig.cache.health is evidence and rig.cache.health_read_at == 0
    assert rig.health.call_count == 2  # success at 0, read-ahead failure at 2
    assert rig.cache.eligible('fresh', 0, cached_only=cached_only) is cached_only
    if not cached_only:
        assert rig.cache.health is None  # unchanged full-path failure rule
        assert rig.health.call_count == 3
        return
    rig.clock.value = 4.9
    assert rig.cache.eligible('fresh', 0, cached_only=True)
    rig.clock.value = 5.0
    assert not rig.cache.eligible('fresh', 0, cached_only=True)
    assert rig.cache.health is evidence
    assert rig.health.call_count == 2
    assert rig.read.call_count == 2


@pytest.mark.parametrize('initial_reader', ['full', 'read_ahead'])
def test_shared_health_failure_and_read_ahead_recovery(admission_rig, initial_reader):
    rig = admission_rig
    rig.clock.value = 0
    rig.cache.wall_clock = lambda: 100 + rig.clock()
    assert (rig.health.call_count, rig.read.call_count) == (0, 0)
    if initial_reader == 'full':
        assert rig.cache.eligible('workspace', 0)
    else:
        assert not rig.cache.eligible('workspace', 0, cached_only=True)
        assert (rig.health.call_count, rig.read.call_count) == (0, 0)
        rig.worker.refresh_once(now=0)
    assert rig.cache.health == DrainHealth(0, 1)
    assert rig.cache.health_read_at == 0
    assert (rig.health.call_count, rig.read.call_count) == (1, 1)
    assert rig.cache.eligible('workspace', 0, cached_only=True)
    assert (rig.health.call_count, rig.read.call_count) == (1, 1)
    # Finish before workspace read-ahead is due (3s) or evidence expires (5s).
    # Health read-ahead reads only when its last attempt is at least
    # HEALTH_SECONDS (0.5s) old and the slot is empty or that old: hence the
    # reads at 2.25 (slot cleared at 2) and 2.75 (0.5s after 2.25) below.
    workspace_evidence = rig.cache.entries['workspace']
    assert workspace_evidence == (0, Admission(0, 2))

    rig.clock.value = 2
    rig.health.side_effect = RuntimeError('health unavailable')
    assert not rig.cache.eligible('workspace', 0)
    assert rig.cache.health is None
    assert rig.cache.health_read_at == 2
    assert (rig.health.call_count, rig.read.call_count) == (2, 1)
    assert not rig.cache.eligible('workspace', 0, cached_only=True)
    assert (rig.health.call_count, rig.read.call_count) == (2, 1)

    rig.clock.value = 2.25
    rig.worker.refresh_once(now=2.25)
    assert (rig.health.call_count, rig.read.call_count) == (3, 1)
    assert rig.cache.health is None
    assert rig.cache.health_read_at == 2
    assert not rig.cache.eligible('workspace', 0, cached_only=True)
    assert (rig.health.call_count, rig.read.call_count) == (3, 1)

    rig.clock.value = 2.75
    rig.health.side_effect = None
    rig.health.return_value = healthy(observed_at=102.75, worker_heartbeat=102.75)
    rig.worker.refresh_once(now=2.75)
    assert (rig.health.call_count, rig.read.call_count) == (4, 1)
    assert rig.cache.health == DrainHealth(2.75, 1)
    assert rig.cache.health_read_at == 2.75
    assert rig.cache.eligible('workspace', 0, cached_only=True)
    assert (rig.health.call_count, rig.read.call_count) == (4, 1)
    assert rig.cache.entries['workspace'] is workspace_evidence


def test_unhealthy_read_ahead_record_closes_cached_only_admission(admission_rig):
    # A valid, fresh record of an unhealthy drain is a successful read: it
    # replaces the healthy evidence at once instead of being kept out like a
    # failed read, so cached-only admission closes without waiting for expiry.
    # Health read-ahead reads only when its last attempt is at least
    # HEALTH_SECONDS (0.5s) old and the slot is empty or that old: hence the
    # reads at 0, 0.5 and 1.0 below.
    rig = admission_rig
    rig.clock.value = 0
    rig.cache.wall_clock = lambda: 100 + rig.clock()
    assert not rig.cache.eligible('workspace', 0, cached_only=True)
    rig.worker.refresh_once(now=0)
    assert rig.cache.health == DrainHealth(0, 1)
    assert rig.cache.eligible('workspace', 0, cached_only=True)
    assert (rig.health.call_count, rig.read.call_count) == (1, 1)

    rig.clock.value = 0.5
    rig.health.return_value = healthy(observed_at=100.5, worker_heartbeat=100.5,
                                      p95_age_seconds=6, oldest_unresolved_age_seconds=6)
    rig.worker.refresh_once(now=0.5)
    assert (rig.health.call_count, rig.read.call_count) == (2, 1)
    assert rig.cache.health == DrainHealth(0.5, 6)
    assert rig.cache.health_read_at == 0.5
    assert not rig.cache.eligible('workspace', 0, cached_only=True)
    assert handler.admission_reason(SimpleNamespace(admission=rig.cache), 'workspace', 0) == 'drain_unhealthy'
    assert (rig.health.call_count, rig.read.call_count) == (2, 1)

    rig.clock.value = 1.0
    rig.health.return_value = healthy(observed_at=101.0, worker_heartbeat=101.0)
    rig.worker.refresh_once(now=1.0)
    assert (rig.health.call_count, rig.read.call_count) == (3, 1)
    assert rig.cache.health == DrainHealth(1.0, 1)
    assert rig.cache.eligible('workspace', 0, cached_only=True)
    assert (rig.health.call_count, rig.read.call_count) == (3, 1)


@pytest.mark.parametrize('reader', ['full', 'read_ahead'])
def test_health_evidence_keeps_its_observation_time(admission_rig, reader):
    # Evidence is as old as the drain's observation, not as the read: a record
    # read 4.5 s after it was observed admits for only 0.5 s more, through
    # either reader, with no further read.
    rig = admission_rig
    rig.clock.value = 0
    rig.cache.wall_clock = lambda: 100 + rig.clock()
    rig.health.return_value = healthy(observed_at=95.5, worker_heartbeat=100)
    if reader == 'full':
        assert rig.cache.eligible('workspace', 0)
    else:
        assert not rig.cache.eligible('workspace', 0, cached_only=True)
        rig.worker.refresh_once(now=0)
    assert rig.cache.health == DrainHealth(-4.5, 1)
    assert (rig.health.call_count, rig.read.call_count) == (1, 1)
    rig.clock.value = 0.4
    assert rig.cache.eligible('workspace', 0, cached_only=True)
    rig.clock.value = 0.5
    assert not rig.cache.eligible('workspace', 0, cached_only=True)
    assert (rig.health.call_count, rig.read.call_count) == (1, 1)


def different_valid_payload(env, body):
    changed = copy.deepcopy(body)
    changed['raw_usage']['output_tokens'] = 12
    value = handler.parse(json.dumps(changed).encode())
    evaluated = billing.evaluate(value.snapshot, value.terminal.selected_endpoint,
                                 value.raw, value.observed)
    changed['terminal'].update(usage=evaluated.usage.model_dump(), charge_micro=evaluated.charge_micro)
    original, alternate = row_for(env, body), row_for(env, changed)
    assert original.actual_cost_micro == 2 and alternate.actual_cost_micro == 7
    assert original.payload_hash != alternate.payload_hash
    return changed


def memory_commit_outcomes(caplog):
    return [record.getMessage().split('outcome=')[1].split()[0]
            for record in caplog.records
            if record.name == memory.logger.name
            and record.getMessage().startswith('metric=async_settle_memory_commit ')]


def assert_settled_once(env, body):
    """Check money and the winning payload, then replay without a second charge."""
    store, db, _, _ = env
    terminal = body['terminal']
    def state():
        auth = store.get_gateway_authorization(terminal['authorization_id'])
        assert auth.settled
        reservation = db.reservations[auth.credit_reservation_id]
        assert reservation['settled'] and reservation['actual_micro'] == terminal['charge_micro']
        credit = _typed_credit(db, 'ws-v1')
        assert credit['total_usage'] == terminal['charge_micro'] and credit['reserved'] == 0
        assert _typed_key(db, terminal['key_id'])['usage'] == terminal['charge_micro']
        generation = store.get_generation(auth.finalized_generation_id)
        assert generation.total_cost_microdollars == terminal['charge_micro']
        assert generation.tokens_prompt == terminal['usage']['total_prompt_tokens']
        assert generation.tokens_completion == terminal['usage']['output_tokens']
        return auth.finalized_generation_id
    generation_id = state()
    assert call(env, body, synchronous=True).status_code == 200
    assert _drain_async(concurrency=1)['outcomes'] == {}
    assert state() == generation_id


@pytest.mark.parametrize('different', [False, True])
def test_two_memory_instances_share_one_durable_winner(env, ram, monkeypatch, caplog, different):
    body, first, clock = ram
    other_body = different_valid_payload(env, body) if different else copy.deepcopy(body)
    second = memory.MemoryHandoff(clock=clock)
    second.thread = ParkedThread()
    other_env = (env[0], env[1], replace(env[2], memory=second), env[3])
    caplog.set_level(logging.INFO, logger=memory.logger.name)
    assert call(env, body).status_code == 202
    assert call(other_env, other_body).status_code == 202
    assert not env[1].settle_outbox
    with writer_clock(monkeypatch, clock):
        assert first.write_once()
        assert memory_commit_outcomes(caplog) == ['committed']
        assert second.write_once()
    expected = ['committed', 'conflict' if different else 'duplicate']
    assert memory_commit_outcomes(caplog) == expected
    assert not first.index and not second.index
    assert len(env[1].settle_outbox) == 1
    durable = env[1].settle_outbox[(body['terminal']['authorization_id'], 'settle')]
    assert durable['payload_hash'] == row_for(env, body).payload_hash
    assert durable['actual_cost_micro'] == 2
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 0  # enqueue never applies money
    assert _drain_async(concurrency=1)['outcomes'] == {'settled_now': 1}
    assert_settled_once(env, body)
    with writer_clock(monkeypatch, clock):
        assert not first.write_once() and not second.write_once()
    assert memory_commit_outcomes(caplog) == expected


def test_evicted_acceptance_then_different_ram_payload(env, ram, monkeypatch, caplog):
    body, writer, clock = ram
    alternate = different_valid_payload(env, body)
    caplog.set_level(logging.INFO, logger=memory.logger.name)
    assert call(env, body).status_code == 202
    with writer_clock(monkeypatch, clock):
        assert writer.write_once() and not writer.index
    accepted = call(env, alternate)
    assert accepted.status_code == 202 and status(accepted) == 'accepted'
    with writer_clock(monkeypatch, clock):
        assert writer.write_once() and not writer.index
    assert memory_commit_outcomes(caplog) == ['committed', 'conflict']
    assert len(env[1].settle_outbox) == 1
    durable = env[1].settle_outbox[(body['terminal']['authorization_id'], 'settle')]
    assert durable['payload_hash'] == row_for(env, body).payload_hash
    assert durable['actual_cost_micro'] == 2
    assert _drain_async(concurrency=1)['outcomes'] == {'settled_now': 1}
    assert_settled_once(env, body)
    with writer_clock(monkeypatch, clock):
        assert not writer.write_once()
    assert memory_commit_outcomes(caplog) == ['committed', 'conflict']


@pytest.mark.parametrize('different', [False, True])
def test_synchronous_winner_before_memory_writer(env, ram, monkeypatch, caplog, different):
    body, writer, clock = ram
    # Simulate a runner stalled past ATTEMPT_SECONDS between fixture setup and write_once.
    clock.value -= memory.ATTEMPT_SECONDS + 1.0
    winner = different_valid_payload(env, body) if different else copy.deepcopy(body)
    caplog.set_level(logging.INFO, logger=memory.logger.name)
    assert call(env, body).status_code == 202
    assert call(env, winner, synchronous=True).status_code == 200
    with writer_clock(monkeypatch, clock):
        assert writer.write_once() and not writer.index
    assert not env[1].settle_outbox
    assert memory_commit_outcomes(caplog) == ['reservation_not_open']
    assert_settled_once(env, winner)
    with writer_clock(monkeypatch, clock):
        assert not writer.write_once()
    assert memory_commit_outcomes(caplog) == ['reservation_not_open']


SAID = {'v': 1, 'app': 'Example App', 'finish_reason': 'length', 'elapsed_ms': 1_234}
SAID_AGAIN = {'v': 1, 'app': 'Another App', 'finish_reason': 'stop', 'elapsed_ms': 9}


@pytest.mark.parametrize('different', [False, True])
@pytest.mark.parametrize(('first', 'again'), [(SAID, SAID_AGAIN), (SAID, None), (None, SAID_AGAIN)])
def test_a_synchronous_retry_keeps_what_the_accepted_settle_said(
        env, ram, monkeypatch, caplog, first, again, different):
    """The accepted settle is known here before its row is written, so a retry of
    it is the first, whatever it says of its request. One with another charge is
    another settle, which wins with all that it says."""
    def with_activity(body, activity):
        return {**body, 'activity': activity} if activity is not None else body

    body, writer, clock = ram
    retry = different_valid_payload(env, body) if different else body
    caplog.set_level(logging.INFO, logger=memory.logger.name)
    assert call(env, with_activity(body, first)).status_code == 202
    assert call(env, with_activity(retry, again), synchronous=True).status_code == 200

    def app():
        store = env[0]
        row = store.get_gateway_authorization(body['terminal']['authorization_id'])
        return store.get_generation(row.finalized_generation_id).app

    kept = (again if different else first) or {'app': 'TrustedRouter Gateway'}
    assert app() == kept['app']
    with writer_clock(monkeypatch, clock):
        assert writer.write_once() and not writer.index
    assert memory_commit_outcomes(caplog) == ['reservation_not_open']
    assert_settled_once(env, retry)
    assert app() == kept['app']


@pytest.mark.parametrize('retry_reason', ['expired', 'disabled'])
def test_duplicate_survives_writer_eviction(env, ram, monkeypatch, caplog, retry_reason):
    body, writer, clock = ram
    assert call(env, body).status_code == 202
    if retry_reason == 'expired':
        claims = verify_lookup_ticket(body['settlement_ticket'], [env[2].signer.trusted], NOW)
        monkeypatch.setattr(time, 'time', lambda: claims.exp + 1)
    else:
        env[3].async_settle_enabled = False
    original_get = writer.get
    lookups = []
    def get_then_evict(*key):
        existing = original_get(*key)
        lookups.append(existing)
        if existing is not None:
            with writer_clock(monkeypatch, clock):
                assert writer.write_once() and not writer.index
        return existing
    monkeypatch.setattr(writer, 'get', get_then_evict)
    caplog.set_level(logging.INFO, logger=memory.logger.name)
    result = call(env, body)
    assert result.status_code == 202 and status(result) == 'duplicate'
    assert len(lookups) == 1
    assert result.body == handler.response(lookups[0], duplicate=True, resolve=False).body
    assert len(env[1].settle_outbox) == 1
    assert memory_commit_outcomes(caplog) == ['committed']


def test_memory_refund_acceptance_and_commit(env, monkeypatch, caplog):
    body, auth, key, writer, clock = _make_ram(env, kind='refund')
    caplog.set_level(logging.INFO, logger=memory.logger.name)
    result = call(env, body)
    assert result.status_code == 202 and status(result) == 'accepted'
    assert writer.get(auth.id, 'refund').actual_cost_micro == 0
    assert not env[1].settle_outbox
    with writer_clock(monkeypatch, clock):
        assert writer.write_once() and not writer.index
    assert memory_commit_outcomes(caplog) == ['committed']
    assert env[1].settle_outbox[(auth.id, 'refund')]['actual_cost_micro'] == 0
    assert _drain_async(concurrency=1)['outcomes'] == {'settled_now': 1}
    assert _typed_credit(env[1], 'ws-v1')['reserved'] == 0
    assert _typed_credit(env[1], 'ws-v1')['total_usage'] == 0
    assert _typed_key(env[1], key.hash)['usage'] == 0


def test_setting_strict(monkeypatch):
    monkeypatch.delenv('TR_ASYNC_SETTLE_HANDOFF_MODE', raising=False)
    assert Settings(environment='test').async_settle_handoff_mode == 'outbox'
    for value in ('memory', 'outbox'):
        monkeypatch.setenv('TR_ASYNC_SETTLE_HANDOFF_MODE', value)
        assert Settings(environment='test').async_settle_handoff_mode == value
    for value in ('', 'Memory', 'memory ', 'invalid'):
        monkeypatch.setenv('TR_ASYNC_SETTLE_HANDOFF_MODE', value)
        with pytest.raises(ValidationError):
            Settings(environment='test')


def test_accept_then_background_commit_and_wire(env, ram, monkeypatch, caplog):
    body, writer, clock = ram
    row = row_for(env, body)
    before = copy.deepcopy(env[1].typed)
    with caplog.at_level(logging.INFO):
        accepted = call(env, body)
        assert accepted.status_code == 202
        assert accepted.body == handler.response(row).body
        assert not env[1].settle_outbox
        assert writer.pending('ws-v1') == row.actual_cost_micro
        clock.value += .003
        with writer_clock(monkeypatch, clock):
            assert writer.write_once()
    assert not writer.index
    assert env[1].typed == before
    assert len(env[1].settle_outbox) == 1
    assert 'outcome=committed' in caplog.text
    env[3].async_settle_handoff_mode = 'outbox'
    # A new outbox success uses exactly the same row and response bytes.
    env[1].settle_outbox.clear()
    assert call(env, body).body == accepted.body


def test_no_spanner_on_memory_branches(env, ram, monkeypatch):
    body, writer, clock = ram
    monkeypatch.setattr(handler, 'STORE', ForbiddenStore())
    monkeypatch.setattr(handler, 'spanner_settle_outbox', forbidden)
    monkeypatch.setattr(handler, 'enqueue', forbidden)
    env[2].admission.read = forbidden
    env[2].admission.health_read = forbidden
    assert status(call(env, body)) == 'accepted'
    assert status(call(env, body)) == 'duplicate'
    entry = next(iter(writer.index.values()))
    entry.row.payload_hash = 'different'
    with pytest.raises(HTTPException) as exc:
        call(env, body)
    assert exc.value.status_code == 409
    writer.index.clear()
    monkeypatch.setattr(memory, 'ITEM_CAP', 0)
    assert reason(call(env, body)) == 'handoff_queue_full'
    monkeypatch.setattr(memory, 'ITEM_CAP', 64)
    writer.thread.alive = False
    assert reason(call(env, body)) == 'handoff_unhealthy'
    writer.thread.alive = True
    env[2].admission.entries.clear()
    assert reason(call(env, body)) == 'admission_stale'


def test_duplicate_and_conflict(env, ram):
    body, writer, _ = ram
    assert status(call(env, body)) == 'accepted'
    assert status(call(env, body)) == 'duplicate'
    row = row_for(env, body)
    with pytest.raises(HTTPException) as exc:
        writer.accept(replace(row, payload_hash='different'))
    assert exc.value.status_code == 409
    assert len(writer.index) == 1
    assert writer.pending('ws-v1') == row.actual_cost_micro


@pytest.mark.parametrize('limit', ['items', 'amount'])
def test_queue_caps(env, ram, limit):
    body, writer, _ = ram
    row = row_for(env, body)
    count = memory.ITEM_CAP if limit == 'items' else 1
    amount = 0 if limit == 'items' else memory.AMOUNT_CAP_MICRO
    for i in range(count):
        assert writer.accept(replace(row, authorization_id=str(i), actual_cost_micro=amount)).status_code == 202
    assert reason(call(env, body)) == 'handoff_queue_full'
    assert len(writer.index) == count


@pytest.mark.parametrize('unhealthy', ['dead', 'old', 'absent', 'shutdown'])
def test_writer_health(env, ram, unhealthy):
    body, writer, clock = ram
    if unhealthy == 'old':
        writer.accept(replace(row_for(env, body), authorization_id='older'))
        clock.value += memory.MAX_AGE_SECONDS + .001
    elif unhealthy == 'dead':
        writer.thread.alive = False
    elif unhealthy == 'absent':
        env[2].memory = None
    else:
        writer.accepting = False
    assert reason(call(env, body)) == 'handoff_unhealthy'


@pytest.mark.parametrize('check', ['region', 'pilot', 'eligible', 'expired', 'disabled', 'health', 'signature', 'snapshot', 'cohort', 'amount'])
def test_checks_before_acceptance(env, ram, check):
    body, writer, _ = ram
    cfg = env[3]
    if check == 'region':
        cfg._async_settle_accept_region_ids = frozenset({'other'})
    elif check == 'pilot':
        cfg._async_settle_pilot_workspace_ids = frozenset({'other'})
    elif check in {'eligible', 'expired'}:
        claims = verify_lookup_ticket(body['settlement_ticket'], [env[2].signer.trusted], NOW).model_dump()
        if check == 'eligible':
            claims['async_eligible'] = False
        else:
            claims.update(iat=NOW-400, exp=NOW-100)
        body['settlement_ticket'] = env[2].signer.sign(claims, claims['iat'])
    elif check == 'disabled':
        cfg.async_settle_enabled = False
    elif check == 'health':
        env[2].admission.health = None
    elif check == 'signature':
        body['settlement_ticket'] = 'invalid'
    elif check == 'snapshot':
        body['billing_snapshot']['candidates'][0]['rates']['input_micro_per_million'] += 1
    elif check == 'cohort':
        body['observed']['tool_cost'] = True
    else:
        body['terminal']['charge_micro'] += 1
    try:
        assert status(call(env, body)) == 'sync_required'
    except HTTPException as exc:
        assert check in {'signature', 'snapshot', 'amount'}
        assert exc.status_code in {400, 401, 409}
    assert not writer.index
    assert not env[1].settle_outbox


def test_queued_workspace_amount_counts_in_admission(env, ram):
    body, writer, _ = ram
    cfg, cache = env[3], env[2].admission
    cfg.async_settle_pilot_cap_micro = 10
    cache.entries['ws-v1'] = (cache.clock(), Admission(9, 2))
    row = row_for(env, body)
    assert writer.accept(replace(row, authorization_id='other', workspace_id='another')).status_code == 202
    assert call(env, body).status_code == 202
    # 9 durable + 2 local exceeds 10; a fresh identity must be refused.
    body2, _, _ = prepare(env)
    assert reason(call(env, body2)) == 'cap_exceeded'
    assert len(writer.index) == 2


@pytest.mark.parametrize('outcome', ['committed', 'duplicate', 'conflict', 'reservation_not_open'])
def test_background_outcomes(env, ram, monkeypatch, caplog, outcome):
    body, writer, clock = ram
    row = row_for(env, body)
    existing = replace(row, payload_hash='other') if outcome == 'conflict' else row
    writer.outbox = lambda: SimpleNamespace(get=lambda *args: existing)
    def enqueue(outbox, queued, deadline):
        if outcome in {'duplicate', 'conflict'}:
            raise AlreadyExists('private content must not be logged')
        if outcome == 'reservation_not_open':
            raise ReservationNotOpen('private content must not be logged')
    monkeypatch.setattr(handler, 'enqueue', enqueue)
    assert call(env, body).status_code == 202
    with caplog.at_level(logging.INFO), writer_clock(monkeypatch, clock):
        assert writer.write_once()
    assert not writer.index and not writer.lost
    assert f'outcome={outcome}' in caplog.text
    assert 'private content' not in caplog.text
    assert row.authorization_id not in caplog.text


# CI run 42372491661 failed this test with the fake clock starting at
# 255.701148817. At the second attempt (start + 0.1),
# (now + ATTEMPT_SECONDS) - now rounds to 5.000000000000028, so checking the
# bound by subtraction failed the assertion inside the fake enqueue, which
# write_once records as a retry, and the entry stayed queued. The bound is
# now checked by addition, the same arithmetic the writer uses for the
# deadline. A start far behind the real monotonic clock (1.0) also pins the
# shared timebase (SharedClockTime).
@pytest.mark.parametrize('start', [None, 255.701148817, 1.0])
@pytest.mark.parametrize('recover', [True, False])
def test_transient_retry_or_budget_loss(env, ram, monkeypatch, caplog, recover, start):
    body, writer, clock = ram
    if start is not None:
        clock.value = start
    calls = []
    writer.outbox = lambda: SimpleNamespace(get=lambda *args: None)
    def enqueue(outbox, row, deadline):
        calls.append((copy.deepcopy(row), deadline))
        assert clock() < deadline <= clock() + memory.ATTEMPT_SECONDS
        if len(calls) == 1 or not recover:
            raise DeadlineExceeded('secret')
    monkeypatch.setattr(handler, 'enqueue', enqueue)
    assert call(env, body).status_code == 202
    # The writer's RPC deadlines are on the fake clock from here on.
    with caplog.at_level(logging.INFO), writer_clock(monkeypatch, clock):
        assert writer.write_once()
        assert len(writer.index) == 1
        assert not writer.write_once()  # backoff, no busy retry
        clock.value += .1
        assert writer.write_once()
        if not recover:
            clock.value += memory.RETRY_SECONDS
            assert writer.write_once()
    assert not writer.index
    assert writer.lost == (0 if recover else 1)
    assert calls[0][0] == calls[1][0]
    assert f"outcome={'committed' if recover else 'lost'}" in caplog.text
    assert 'secret' not in caplog.text


def test_unknown_already_exists_retries(env, ram, monkeypatch):
    body, writer, clock = ram
    writer.outbox = lambda: SimpleNamespace(get=lambda *args: None)
    enqueues = 0

    def already_exists(*args):
        nonlocal enqueues
        enqueues += 1
        raise AlreadyExists('unknown')

    monkeypatch.setattr(handler, 'enqueue', already_exists)
    call(env, body)
    with writer_clock(monkeypatch, clock):
        assert writer.write_once()
    assert enqueues == 1
    assert len(writer.index) == 1


def test_shutdown_flushes_in_order_with_fresh_context(env, ram, monkeypatch, caplog):
    body, _, _ = ram
    context = ContextVar('request-content', default=None)
    token = context.set('secret')
    writer = memory.MemoryHandoff(outbox=lambda: SimpleNamespace())
    row = row_for(env, body)
    seen = []
    flush = threading.Event()
    original_join = writer.thread.join
    def join(timeout=None):
        flush.set()
        original_join(timeout)
    monkeypatch.setattr(writer.thread, "join", join)
    def enqueue(outbox, queued, deadline):
        assert flush.wait(HOLD)
        assert context.get() is None
        seen.append(queued.authorization_id)
    monkeypatch.setattr(handler, 'enqueue', enqueue)
    # Hold startup until both entries are queued; no scheduling race in the test.
    with writer.condition:
        writer.thread.start()
        writer.accept(row)
        writer.accept(replace(row, authorization_id='second'))
    try:
        with caplog.at_level(logging.INFO):
            writer.close()
        assert seen == [row.authorization_id, 'second']
    finally:
        flush.set()
        original_join(2)
        context.reset(token)
    assert not writer.index and not writer.lost
    assert not writer.thread.is_alive()
    assert reason(writer.accept(replace(row, authorization_id='third'))) == 'handoff_unhealthy'


def test_shutdown_bound_logs_remaining_once(env, ram, monkeypatch, caplog):
    body, _, _ = ram
    entered, release = threading.Event(), threading.Event()
    def enqueue(*args):
        entered.set()
        assert release.wait(HOLD)
    monkeypatch.setattr(handler, 'enqueue', enqueue)
    monkeypatch.setattr(memory, 'SHUTDOWN_SECONDS', .02)
    writer = memory.MemoryHandoff(outbox=lambda: SimpleNamespace())
    with writer.condition:
        writer.thread.start()
        writer.accept(row_for(env, body))
    assert entered.wait(HANG)
    original_join, waits = writer.thread.join, []
    def join(timeout=None):
        waits.append(timeout)
        original_join(timeout)
    monkeypatch.setattr(writer.thread, "join", join)
    try:
        with caplog.at_level(logging.INFO):
            with no_waiting():  # for anything but its thread, which join() above sees
                writer.close()
            assert waits == [.02]
            assert writer.thread.is_alive(), "close() waited for the stalled write"
            assert writer.lost == 1 and not writer.index
            release.set()
            original_join(HANG)
        assert caplog.text.count('outcome=lost') == 1
        assert 'outcome=committed' not in caplog.text
    finally:
        release.set()
        original_join(HANG)


def test_memory_timing_fields(env, ram, monkeypatch, caplog):
    body, writer, _ = ram
    now = [100.0]
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    original_parse = handler.parse
    original_eligible = env[2].admission.eligible
    original_accept = writer.accept

    def parse_with_time(raw):
        now[0] += 0.002
        return original_parse(raw)

    def eligible_with_time(*args, **kwargs):
        now[0] += 0.003
        return original_eligible(*args, **kwargs)

    def accept_with_time(row):
        now[0] += 0.010
        return original_accept(row)

    monkeypatch.setattr(handler, 'parse', parse_with_time)
    monkeypatch.setattr(env[2].admission, 'eligible', eligible_with_time)
    monkeypatch.setattr(writer, 'accept', accept_with_time)
    with caplog.at_level(logging.INFO, logger='trusted_router.async_settle_timing'):
        assert call(env, body).status_code == 202
    line = next(r.message for r in caplog.records if 'metric=async_settle_handoff_phases' in r.message)
    fields = dict(part.split('=') for part in line.split())
    assert fields['outcome'] == 'accepted'
    assert fields['validate_ms'] == '2.000'
    assert fields['admission_ms'] == '3.000'
    assert fields['enqueue_ms'] == '10.000'
    assert fields['callback_ms'] == fields['commit_ms'] == '0.000'
    assert fields['attempts'] == '0'
    assert fields['unclassified_ms'] == '0.000'
    assert fields['total_ms'] == '15.000'
    from trusted_router.async_settle_timing import FIELDS, TOP_LEVEL
    assert list(fields)[2:] == list(FIELDS)
    assert abs(float(fields['total_ms']) - sum(float(fields[k]) for k in (*TOP_LEVEL, 'unclassified_ms'))) < .01


# Installation invariant for async_settle_handler._handle
# (`memory = runtime.memory if memory_mode else None`): a validly installed
# outbox runtime never attaches a MemoryHandoff worker (runtime.memory stays
# None whenever async_settle_handoff_mode != 'memory'), so the handler's
# memory_mode guard on runtime.memory only differs under an inconsistent
# runtime/settings pairing.
@pytest.mark.asyncio
@pytest.mark.parametrize('mode,surface,enabled,installed', [
    ('memory', 'combined', True, True), ('memory', 'internal', True, True),
    ('outbox', 'combined', True, False), ('memory', 'settle-drain', True, False),
    ('memory', 'combined', False, False),
])
async def test_lifecycle(env, mode, surface, enabled, installed):
    app = FastAPI()
    app.state.async_settle = env[2]
    cfg = settings(async_settle_handoff_mode=mode, async_settle_enabled=enabled)
    cfg.service_surface = surface
    install(app, cfg)
    for start in app.router.on_startup:
        await start()
    worker = env[2].memory
    try:
        assert (worker is not None) == installed
        if worker:
            assert worker.thread.is_alive() and worker.thread.daemon
    finally:
        for stop in app.router.on_shutdown:
            await stop()
    if worker:
        assert not worker.thread.is_alive()
        for start in app.router.on_startup:
            await start()
        restarted = env[2].memory
        try:
            assert restarted is not worker and restarted.thread.is_alive()
        finally:
            for stop in app.router.on_shutdown:
                await stop()
        assert not restarted.thread.is_alive()


def test_synchronous_fallback_unchanged(env, ram, monkeypatch):
    body, writer, _ = ram
    monkeypatch.setattr(writer, 'accept', forbidden)
    result = call(env, body, synchronous=True)
    assert result.status_code == 200
    assert not writer.index
    assert json.loads(result.body)['data']['trusted_router_settlement']['settlement_status'] == 'settled'


def test_unattempted_budget_loss_records_queue_wait(env, ram, monkeypatch, caplog):
    body, writer, clock = ram
    monkeypatch.setattr(handler, 'enqueue', forbidden)
    assert call(env, body).status_code == 202
    clock.value += memory.RETRY_SECONDS
    with caplog.at_level(logging.INFO), writer_clock(monkeypatch, clock):
        assert writer.write_once()
    assert writer.lost == 1 and not writer.index
    assert 'queue_wait_ms=120000.000 enqueue_ms=0.000 attempts=0 outcome=lost' in caplog.text


def test_a_memory_handoff_on_the_internal_surface_commits_the_settles_refill(env, ram, monkeypatch):
    """The memory handoff inserts the same intent the direct mode does, so
    on the internal surface the settle's refill work is committed with it."""
    body, writer, clock = ram
    env[3].service_surface = 'internal'
    assert call(env, body).status_code == 202
    clock.value += .003
    with writer_clock(monkeypatch, clock):
        assert writer.write_once()
    [row] = env[1].settle_outbox.values()
    assert row['auto_refill_workspace_id'] == 'ws-v1' and row['auto_refill_status'] == 'pending'


def test_outbox_factory_failure_retries_on_real_writer_thread(env, monkeypatch):
    """One outbox factory exception must become a retry inside the writer thread,
    not kill the thread after the request already got 202."""
    from trusted_router.services.settle_outbox_drain import spanner_settle_outbox

    body, _, _ = prepare(env)
    env[3].async_settle_handoff_mode = 'memory'
    clock = Clock()
    first_failed = threading.Event()
    factory_calls = 0

    def flaky_outbox():
        nonlocal factory_calls
        assert storage_gcp_io._SPANNER_RPC_DEADLINE.get() is not None
        factory_calls += 1
        if factory_calls == 1:
            first_failed.set()
            raise RuntimeError('transient outbox factory failure')
        return spanner_settle_outbox()

    writer = memory.MemoryHandoff(outbox=flaky_outbox, clock=clock)
    env[2].memory = writer
    with writer_clock(monkeypatch, clock):
        writer.thread.start()
        try:
            accepted = call(env, body)
            assert accepted.status_code == 202
            assert first_failed.wait(HANG)
            wait_until = time.monotonic() + HANG
            while time.monotonic() < wait_until:
                with writer.condition:
                    entry = next(iter(writer.index.values()), None)
                    if entry is None or entry.next_at > entry.accepted_at or not writer.thread.is_alive():
                        break
                    writer.condition.wait(timeout=0.01)
            with writer.condition:
                clock.value += 0.2
                writer.condition.notify_all()
        finally:
            writer.close()

    assert factory_calls == 2
    assert len(env[1].settle_outbox) == 1
    assert writer.lost == 0
    assert not writer.index
    assert not writer.thread.is_alive()


@pytest.mark.parametrize('elapsed', ['runner', 'injected'])
def test_sync_replay_budget_is_spent_only_by_injected_time(env, ram, monkeypatch, elapsed):
    """Runner load cannot spend assert_settled_once's 2 s sync replay budget;
    injected time still hits run_in_transaction_with_retry's DeadlineExceeded
    and answers 503."""
    body, writer, clock = ram
    # Simulate a runner stalled past ATTEMPT_SECONDS between fixture setup and write_once.
    clock.value -= memory.ATTEMPT_SECONDS + 1.0
    winner = different_valid_payload(env, body)
    assert call(env, body).status_code == 202
    assert call(env, winner, synchronous=True).status_code == 200
    with writer_clock(monkeypatch, clock):
        assert writer.write_once() and not writer.index

    assert_sync_call_budget_uses_only_injected_time(env, winner, monkeypatch, elapsed=elapsed)
    if elapsed == 'runner':
        assert_settled_once(env, winner)


def test_writer_clock_covers_both_storage_modules_past_attempt_budget(env, ram, monkeypatch, caplog):
    """Committing write_once() checks deadlines in both storage_gcp_io and
    storage_gcp_async_settle, and writer_clock restores both afterwards."""
    body, writer, clock = ram
    clock.value -= memory.ATTEMPT_SECONDS + 1.0
    caplog.set_level(logging.INFO, logger=memory.logger.name)
    assert call(env, body).status_code == 202
    with writer_clock(monkeypatch, clock):
        assert writer.write_once() and not writer.index
    assert storage_gcp_io.time is time and storage_gcp_async_settle.time is time
    assert memory_commit_outcomes(caplog) == ['committed']
    assert len(env[1].settle_outbox) == 1


def _run_stalled_writer_case(env, monkeypatch, caplog, case):
    """Run one fake-clock writer path with real time past ATTEMPT_SECONDS ahead."""
    stall = memory.ATTEMPT_SECONDS + 1.0
    real_clock = Clock
    created = []

    class BehindClock(real_clock):
        def __init__(self):
            super().__init__()
            self.value -= stall
            assert time.monotonic() - self.value > memory.ATTEMPT_SECONDS
            created.append(self)

    monkeypatch.setattr(sys.modules[__name__], 'Clock', BehindClock)

    def stalled_ram():
        body, _, _, writer, clock = _make_ram(env)
        return body, writer, clock

    if case == 'two_instances_same':
        test_two_memory_instances_share_one_durable_winner(env, stalled_ram(), monkeypatch, caplog, different=False)
    elif case == 'two_instances_different':
        test_two_memory_instances_share_one_durable_winner(env, stalled_ram(), monkeypatch, caplog, different=True)
    elif case == 'evicted_then_different':
        test_evicted_acceptance_then_different_ram_payload(env, stalled_ram(), monkeypatch, caplog)
    elif case == 'duplicate_eviction_expired':
        test_duplicate_survives_writer_eviction(env, stalled_ram(), monkeypatch, caplog, retry_reason='expired')
    elif case == 'duplicate_eviction_disabled':
        test_duplicate_survives_writer_eviction(env, stalled_ram(), monkeypatch, caplog, retry_reason='disabled')
    elif case == 'refund_commit':
        test_memory_refund_acceptance_and_commit(env, monkeypatch, caplog)
    elif case == 'accept_and_wire':
        test_accept_then_background_commit_and_wire(env, stalled_ram(), monkeypatch, caplog)
    elif case.startswith('background_'):
        outcome = case.removeprefix('background_')
        test_background_outcomes(env, stalled_ram(), monkeypatch, caplog, outcome=outcome)
    elif case == 'unknown_already_exists':
        test_unknown_already_exists_retries(env, stalled_ram(), monkeypatch)
    elif case == 'internal_refill':
        test_a_memory_handoff_on_the_internal_surface_commits_the_settles_refill(env, stalled_ram(), monkeypatch)
    elif case == 'real_thread_factory_failure':
        test_outbox_factory_failure_retries_on_real_writer_thread(env, monkeypatch)
    else:
        raise AssertionError(f'unknown stalled writer case: {case}')
    assert created
    assert storage_gcp_io.time is time and storage_gcp_async_settle.time is time


@pytest.mark.parametrize('case', [
    'two_instances_same',
    'two_instances_different',
    'evicted_then_different',
    'duplicate_eviction_expired',
    'duplicate_eviction_disabled',
    'refund_commit',
    'accept_and_wire',
    'background_committed',
    'background_duplicate',
    'background_conflict',
    'background_reservation_not_open',
    'unknown_already_exists',
    'internal_refill',
    'real_thread_factory_failure',
])
def test_memory_writer_paths_ignore_real_clock_ahead_of_injected_clock(env, monkeypatch, caplog, case):
    """Moving the injected clock past ATTEMPT_SECONDS behind real monotonic
    time must not change any fake-clock writer path's outcome."""
    _run_stalled_writer_case(env, monkeypatch, caplog, case)


def test_enqueue_outcome_reraises_non_already_exists_without_readback(env, ram, monkeypatch):
    body, _, clock = ram
    row = row_for(env, body)
    outbox = SimpleNamespace(get=forbidden)

    def fail_uncertain(*_args):
        raise DeadlineExceeded('uncertain')

    monkeypatch.setattr(handler, 'enqueue', fail_uncertain)
    with pytest.raises(DeadlineExceeded):
        handler.enqueue_outcome(outbox, row, clock() + memory.ATTEMPT_SECONDS)


def test_drop_ignores_already_removed_entry_without_raising(env, ram, caplog):
    body, writer, _ = ram
    assert call(env, body).status_code == 202
    key, entry = next(iter(writer.index.items()))
    del writer.index[key]
    with caplog.at_level(logging.INFO, logger=memory.logger.name), writer.condition:
        writer._drop(key, entry, 'lost')
    assert writer.lost == 0
    assert memory_commit_outcomes(caplog) == []


def test_queue_wait_ms_captured_on_first_attempt_and_preserved_across_retry(env, ram, monkeypatch, caplog):
    body, writer, clock = ram
    attempts = 0
    real_enqueue = handler.enqueue

    def fail_once_then_commit(outbox, queued, deadline):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            clock.value += 0.05
            raise DeadlineExceeded('transient')
        clock.value += 0.02
        return real_enqueue(outbox, queued, deadline)

    monkeypatch.setattr(handler, 'enqueue', fail_once_then_commit)
    assert call(env, body).status_code == 202
    clock.value += 0.25
    with caplog.at_level(logging.INFO, logger=memory.logger.name), writer_clock(monkeypatch, clock):
        assert writer.write_once()
        assert len(writer.index) == 1
        clock.value += 0.50
        assert writer.write_once()
    assert not writer.index and attempts == 2
    assert 'queue_wait_ms=250.000 enqueue_ms=70.000 attempts=2 outcome=committed' in caplog.text


def test_write_once_drops_entry_when_attempt_reaches_exact_budget(env, ram, monkeypatch, caplog):
    body, writer, clock = ram
    accepted_at = clock.value

    def exhaust_budget(*_args):
        clock.value = accepted_at + memory.RETRY_SECONDS
        raise DeadlineExceeded('budget reached')

    monkeypatch.setattr(handler, 'enqueue', exhaust_budget)
    assert call(env, body).status_code == 202
    with caplog.at_level(logging.INFO, logger=memory.logger.name), writer_clock(monkeypatch, clock):
        assert writer.write_once()
    assert not writer.index and writer.lost == 1
    assert memory_commit_outcomes(caplog) == ['lost']


def test_write_once_sets_rpc_deadline_to_attempt_not_full_retry_budget(env, ram, monkeypatch):
    from trusted_router import storage_gcp_io

    body, writer, clock = ram
    seen_rpc_deadlines = []
    real_enqueue_outcome = handler.enqueue_outcome

    def capture_deadline(outbox, row, deadline, **kwargs):
        seen_rpc_deadlines.append((storage_gcp_io._SPANNER_RPC_DEADLINE.get(), deadline))
        return real_enqueue_outcome(outbox, row, deadline, **kwargs)

    monkeypatch.setattr(handler, 'enqueue_outcome', capture_deadline)
    assert call(env, body).status_code == 202
    expected_attempt_deadline = clock.value + memory.ATTEMPT_SECONDS
    with writer_clock(monkeypatch, clock):
        assert writer.write_once()
    assert seen_rpc_deadlines == [(expected_attempt_deadline, expected_attempt_deadline)]


def test_run_waits_when_idle_and_not_when_draining(ram, monkeypatch):
    _, writer, _ = ram
    events = []
    outcomes = iter([True, False])

    def fake_write_once():
        result = next(outcomes)
        events.append(('write', result))
        if not result:
            writer.accepting = False
        return result

    def fake_wait(timeout=None):
        events.append(('wait', timeout))
        return False

    monkeypatch.setattr(writer, 'write_once', fake_write_once)
    monkeypatch.setattr(writer.condition, 'wait', fake_wait)
    writer._run()
    assert events == [('write', True), ('write', False), ('wait', 0.05)]


def test_close_on_unstarted_writer_drops_queued_entries(env, ram):
    body, _, clock = ram
    writer = memory.MemoryHandoff(clock=clock)
    assert writer.thread.ident is None
    row = row_for(env, body)
    key = (row.authorization_id, row.intent_kind)
    writer.index[key] = memory.Pending(row, clock(), clock())
    writer.close()
    assert not writer.accepting and not writer.index and writer.lost == 1


@pytest.mark.asyncio
async def test_memory_install_guards_duplicate_start_missing_runtime_and_idle_stop(env):
    cfg = settings(async_settle_handoff_mode='memory', async_settle_enabled=True)
    cfg.service_surface = 'combined'

    app_outbox = FastAPI()
    outbox_cfg = settings(async_settle_handoff_mode='outbox', async_settle_enabled=True)
    outbox_cfg.service_surface = 'combined'
    outbox_rt = replace(env[2], memory=None)
    app_outbox.state.async_settle = outbox_rt
    memory.install(app_outbox, outbox_cfg)
    assert app_outbox.router.on_startup == [] and app_outbox.router.on_shutdown == []
    assert outbox_rt.memory is None

    app_missing = FastAPI()
    memory.install(app_missing, cfg)
    for start in app_missing.router.on_startup:
        await start()
    for stop in app_missing.router.on_shutdown:
        await stop()

    app_no_adm = FastAPI()
    no_adm_rt = replace(env[2], admission=None, memory=None)
    app_no_adm.state.async_settle = no_adm_rt
    memory.install(app_no_adm, cfg)
    for start in app_no_adm.router.on_startup:
        await start()
    assert no_adm_rt.memory is None
    for stop in app_no_adm.router.on_shutdown:
        await stop()

    app_dup = FastAPI()
    dup_rt = replace(env[2], memory=None)
    app_dup.state.async_settle = dup_rt
    memory.install(app_dup, cfg)
    try:
        for start in app_dup.router.on_startup:
            await start()
        first_worker = dup_rt.memory
        assert first_worker is not None and first_worker.thread.is_alive()
        for start in app_dup.router.on_startup:
            await start()
        assert dup_rt.memory is first_worker
    finally:
        for stop in app_dup.router.on_shutdown:
            await stop()
    assert not first_worker.thread.is_alive()
    for stop in app_dup.router.on_shutdown:
        await stop()


def test_write_once_keeps_entry_after_attempt_deadline_and_times_from_started(env, ram, monkeypatch):
    body, _, _ = ram
    row = row_for(env, body)
    key = (row.authorization_id, row.intent_kind)

    # An attempt reaching its 5 s attempt deadline before the 120 s budget stays queued for retry.
    clock1 = Clock()
    clock1.value = 100.0
    writer = memory.MemoryHandoff(outbox=lambda: object(), clock=clock1)
    writer.index[key] = memory.Pending(row, 100.0, 100.0)

    def slow_fail(*_args, **_kwargs):
        clock1.value += 5.0
        raise RuntimeError('attempt timed out')

    monkeypatch.setattr(handler, 'enqueue_outcome', slow_fail)
    with writer_clock(monkeypatch, clock1):
        assert writer.write_once() is True
    assert writer.lost == 0 and key in writer.index
    assert writer.index[key].next_at == pytest.approx(105.1)

    # enqueue_ms measures from `started` (after lock release), not the earlier `now` read.
    ticks = iter([200.0, 200.25, 200.5])
    last_tick = [200.0]

    def stepping_clock():
        last_tick[0] = next(ticks)
        return last_tick[0]

    timed_writer = memory.MemoryHandoff(outbox=lambda: object(), clock=stepping_clock)
    timed_writer.index[key] = memory.Pending(row, 200.0, 200.0)
    monkeypatch.setattr(handler, 'enqueue_outcome', lambda *_a, **_kw: ('committed', None))
    recorded = []
    orig_drop = timed_writer._drop

    def capture_drop(k, entry, outcome):
        recorded.append(entry.enqueue_ms)
        orig_drop(k, entry, outcome)

    monkeypatch.setattr(timed_writer, '_drop', capture_drop)
    with writer_clock(monkeypatch, lambda: last_tick[0]):
        assert timed_writer.write_once() is True
    assert recorded == [pytest.approx(250.0)]
