# ruff: noqa: F811, F401 - shared fixture
from __future__ import annotations

import copy
import datetime as dt
import json
import math
import queue
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.fakes.spanner import _FakeSnapshot, make_fake_store
from tests.real_time_free import GUARD, FakeClock, family_logs, freeze_spanner_clock, record_waits
from tests.test_settle_outbox_drain import _bare_authorization, _outbox, _row, fake_store
from trusted_router.config import Settings
from trusted_router.services import settle_outbox_drain as drain
from trusted_router.services import settle_outbox_worker as worker
from trusted_router.services.async_settle import (
    Admission,
    AdmissionCache,
    decode_health,
    load_runtime,
)
from trusted_router.services.settle_outbox_apply import ApplyOutcome
from trusted_router.storage_gcp_async_admission import (
    HEALTH_ID,
    HEALTH_KIND,
    HEALTH_PUBLISH_ID,
    claim_health_publish,
    claim_housekeeping,
    publish_health,
    read_health,
    unresolved_statement,
)
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox


@pytest.fixture(autouse=True)
def _freeze_spanner_io(monkeypatch):
    return freeze_spanner_clock(monkeypatch, freeze_drain=True)


def settings(**kw):
    return Settings(environment='test', settle_outbox_fast_drain_enabled=True,
                    **kw)


def seed(store, count=8):
    box = _outbox(store)
    for i in range(count):
        box.enqueue(_row(_bare_authorization(f'fast-{i}')))
    return box


def healthy(**overrides):
    return dict(dict(v=1, authority='local', observed_at=100., worker_heartbeat=100.,
                     complete=True, p95_age_seconds=1., backlog_count=1,
                     sample_count=1, frozen_micro=7, dead_count=0,
                     p50_age_seconds=.5, oldest_unresolved_age_seconds=2.), **overrides)


@pytest.mark.parametrize('state', ['fresh', 'stale', 'missing'])
@pytest.mark.parametrize('empty', [False, True])
@pytest.mark.parametrize('heartbeat', [False, True])
def test_health_freshness_matrix(state, empty, heartbeat):
    value = healthy()
    if empty:
        value.update(backlog_count=0, sample_count=0, frozen_micro=0, p95_age_seconds=0.,
                     p50_age_seconds=0., oldest_unresolved_age_seconds=0.)
    if not heartbeat:
        value.pop('worker_heartbeat')
    if state == 'stale':
        value['observed_at'] = 95.
    if state == 'missing':
        value = None
    cache = AdmissionCache(lambda ws: Admission(0, 2), clock=lambda: 40.,
                           wall_clock=lambda: 100., health_read=lambda: value)
    assert cache.eligible('ws', 0) is (state == 'fresh' and heartbeat)


@pytest.mark.parametrize('overrides', [dict(worker_heartbeat=94), dict(worker_heartbeat=101),
    dict(observed_at=101), dict(complete=False), dict(p95_age_seconds=6),
    dict(p95_age_seconds=float('nan')), dict(sample_count=0), dict(backlog_count=True),
    dict(frozen_micro=-1), dict(worker_heartbeat=None), dict(observed_at=float('inf'))])
def test_health_invalid_evidence(overrides):
    assert decode_health(healthy(**overrides), now=40., wall=100.) is None


def test_health_cache_never_rejuvenates_and_refresh_failure_closes():
    clock = [100.]
    reads = []
    def read():
        reads.append(clock[0])
        if clock[0] >= 102:
            raise TimeoutError
        return healthy(observed_at=96., worker_heartbeat=99.)
    cache = AdmissionCache(lambda ws: Admission(0, 2), clock=lambda: clock[0],
                           wall_clock=lambda: clock[0], health_read=read)
    assert cache.eligible('ws', 0)
    clock[0] = 100.9
    assert cache.eligible('ws', 0)
    assert len(reads) == 1
    clock[0] = 101.
    assert not cache.eligible('ws', 0)  # freshly read OLD row is still stale
    clock[0] = 102.
    assert not cache.eligible('ws', 0)
    assert cache.health is None


def test_consumer_off_no_rpc_and_on_bounded_refresh(monkeypatch):
    from trusted_router import storage_gcp_async_admission as adapter
    store, db = make_fake_store()
    calls = []
    original = _FakeSnapshot.execute_sql
    def spy(self, sql, **kwargs):
        calls.append((sql, kwargs))
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', spy)
    _freeze_health_wall(monkeypatch)
    publish_health(db)
    calls.clear()
    monkeypatch.setattr(adapter, 'read_admission', lambda *a: Admission(0, 2))
    cfg = Settings(environment='test')
    runtime = load_runtime(cfg, store)
    assert runtime.admission is not None
    assert not runtime.admission.eligible('ws', 0)
    assert calls == []
    cfg = Settings(environment='test', async_settle_enabled=True, async_settle_protection=True)
    cache = load_runtime(cfg, store).admission
    assert cache is not None and (cache.clock, cache.wall_clock) == (_REAL_MONOTONIC, _REAL_TIME)
    cache.clock, cache.wall_clock = time.monotonic, time.time  # the frozen ones: only a wait of the code's moves them
    assert cache.eligible('ws', 0)
    assert len(calls) == 1
    sql, options = calls[0]
    assert sql == 'SELECT body FROM tr_entities WHERE kind=@kind AND id=@id'
    assert options['params'] == dict(kind=HEALTH_KIND, id=HEALTH_ID)
    assert 0 < options['timeout'] <= .5 and options['retry'] is None
    assert options['request_options'] == {'priority': 'PRIORITY_LOW', 'request_tag': 'tr_async_drain_health'}
    assert cache.eligible('ws', 0) and len(calls) == 1
    cfg.async_settle_enabled = False
    cache.health_read_at = float('-inf')
    assert not cache.eligible('ws', 0) and len(calls) == 1


def test_publisher_includes_leased_dead_and_legacy_no_workspace(fake_store, monkeypatch):
    store, db = fake_store
    box = seed(store, 4)
    now = dt.datetime.now(dt.UTC)
    for i, record in enumerate(db.settle_outbox.values()):
        record['created_at'] = (now - dt.timedelta(seconds=10+i)).isoformat()
    [leased] = box.claim(limit=1)
    assert box.mark('fast-1', 'settle', done=False, force_dead=True) == 'dead'
    assert box.mark('fast-2', 'settle', done=True) == 'done'
    value = publish_health(db)
    assert value['backlog_count'] == value['sample_count'] == 3
    assert value['frozen_micro'] == 3 * 777777
    assert value['dead_count'] == 1 and value['complete']
    assert value['worker_heartbeat'] >= value['observed_at']
    assert value['oldest_unresolved_age_seconds'] >= 13
    assert read_health(db) == value
    assert box.get(leased.authorization_id, 'settle').lease_owner == leased.lease_owner
    from trusted_router import storage_gcp_async_admission as adapter
    monkeypatch.setattr(adapter, 'HEALTH_ROW_LIMIT', 1)
    assert publish_health(db)['complete'] is False


_REAL_TIME = time.time
_REAL_SLEEP = time.sleep
_REAL_MONOTONIC = time.monotonic
_REAL_COND_WAIT = threading.Condition.wait
_SCOPED_CLOCK_LOCK = threading.Lock()


class _ThreadClockMap(dict):
    def __init__(self, attr, real, dispatch, owner=time):
        super().__init__()
        self._owner = owner
        self._attr = attr
        self._real = real
        self._dispatch = dispatch

    def __setitem__(self, thread, fn):
        with _SCOPED_CLOCK_LOCK:
            if not self:
                assert getattr(self._owner, self._attr) is self._real, (
                    f'{self._attr} already replaced: {getattr(self._owner, self._attr)!r}'
                )
                setattr(self._owner, self._attr, self._dispatch)
            else:
                assert getattr(self._owner, self._attr) is self._dispatch
            super().__setitem__(thread, fn)

    def __delitem__(self, thread):
        with _SCOPED_CLOCK_LOCK:
            super().__delitem__(thread)
            if not self:
                setattr(self._owner, self._attr, self._real)


def _dispatch_wall():
    fn = _SCOPED_WALL.get(threading.current_thread())
    return fn() if fn is not None else _REAL_TIME()


def _dispatch_monotonic():
    fn = _SCOPED_MONOTONIC.get(threading.current_thread())
    return fn() if fn is not None else _REAL_MONOTONIC()


def _dispatch_sleep(seconds):
    fn = _SCOPED_SLEEP.get(threading.current_thread())
    if fn is None:
        _REAL_SLEEP(seconds)
    else:
        fn(seconds)


_SCOPED_WALL = _ThreadClockMap('time', _REAL_TIME, _dispatch_wall)
_SCOPED_MONOTONIC = _ThreadClockMap('monotonic', _REAL_MONOTONIC, _dispatch_monotonic)
# A timed semaphore and a timed queue read the clock by names of their own.
_SCOPED_THREADING = _ThreadClockMap('_time', _REAL_MONOTONIC, _dispatch_monotonic, threading)
_SCOPED_QUEUE = _ThreadClockMap('time', _REAL_MONOTONIC, _dispatch_monotonic, queue)
_SCOPED_SLEEP = _ThreadClockMap('sleep', _REAL_SLEEP, _dispatch_sleep)


def _dispatch_cond_wait(self, timeout=None):
    fn = _SCOPED_WAIT.get(threading.current_thread())
    if fn is None or timeout is None:
        return _REAL_COND_WAIT(self, timeout)
    fn(max(0, timeout))
    return False


_SCOPED_WAIT = _ThreadClockMap('wait', _REAL_COND_WAIT, _dispatch_cond_wait, threading.Condition)


def _frozen_dt_module(fixed_dt):
    class _FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_dt.astimezone(tz) if tz is not None else fixed_dt.replace(tzinfo=None)

    return SimpleNamespace(**{**vars(dt), 'datetime': _FrozenDateTime})


def _freeze_health_wall(monkeypatch, wall_dt=None):
    """Pin storage_gcp_async_admission's wall and monotonic clocks and the
    outbox park clock for the calling thread. A sleep or a timed wait (an
    event's, a condition's) on that thread spends the fake clock, and the
    wall clock moves with it, so a check made after a publish
    (time.monotonic(), time.time() on the calling thread) sees any time the
    publish spent on one. So does one that the code has by another name (`from
    time import sleep`), which is real: FakeClock counts it."""
    from trusted_router import storage_gcp_async_admission as adapter
    from trusted_router import storage_gcp_io
    from trusted_router import storage_gcp_settle_outbox as outbox

    wall_dt = wall_dt or dt.datetime.now(dt.UTC)
    wall = wall_dt.timestamp()
    wall_iso = wall_dt.astimezone(dt.UTC).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    clock = FakeClock(1000.375)
    started = clock.monotonic()

    def wall_now():
        return wall + (clock.monotonic() - started)

    owner = threading.current_thread()
    # publish_health executes a local `import time` and reads `time.time()` / `time.monotonic()`.
    # Scope the replacement to the calling thread so unrelated threads keep the real clocks.
    monkeypatch.setitem(_SCOPED_WALL, owner, wall_now)
    for scoped in (_SCOPED_MONOTONIC, _SCOPED_THREADING, _SCOPED_QUEUE):
        monkeypatch.setitem(scoped, owner, clock.monotonic)
    monkeypatch.setitem(_SCOPED_SLEEP, owner, clock.sleep)
    monkeypatch.setitem(_SCOPED_WAIT, owner, clock.sleep)
    monkeypatch.setattr(adapter, 'time', SimpleNamespace(time=wall_now, monotonic=clock.monotonic))
    monkeypatch.setattr(storage_gcp_io, 'time', clock)
    monkeypatch.setattr(outbox, '_iso_now', lambda: wall_iso)
    return clock.monotonic(), wall


def _freeze_worker_time(monkeypatch):
    from trusted_router import storage_gcp_io
    from trusted_router import storage_gcp_settle_outbox as outbox

    clock = FakeClock(1000.375)
    fixed_dt = dt.datetime(2026, 10, 6, 1, 0, 0, tzinfo=dt.UTC)
    fixed_wall = fixed_dt.timestamp()
    fixed_iso = fixed_dt.isoformat().replace('+00:00', 'Z')
    frozen_dt = _frozen_dt_module(fixed_dt)
    monkeypatch.setattr(
        worker,
        'time',
        SimpleNamespace(
            monotonic=clock.monotonic,
            time=lambda: fixed_wall + clock.monotonic() - 1000.375,
            sleep=lambda s: time.sleep(s),
        ),
    )
    monkeypatch.setattr(worker, 'dt', frozen_dt)
    monkeypatch.setattr(drain, 'dt', frozen_dt)
    monkeypatch.setattr(
        storage_gcp_io,
        'time',
        SimpleNamespace(
            monotonic=clock.monotonic,
            perf_counter=clock.perf_counter,
            sleep=lambda s: time.sleep(s),
        ),
    )
    monkeypatch.setattr(outbox, '_iso_now', lambda: fixed_iso)
    return clock


def test_publish_empty_has_heartbeat(fake_store, monkeypatch):
    now, wall = _freeze_health_wall(monkeypatch)
    value = publish_health(fake_store[1])
    assert fake_store[1].last_timeout_secs == .5
    assert 'worker_heartbeat' in value
    assert value['worker_heartbeat'] >= value['observed_at']
    assert value['sample_count'] == value['backlog_count'] == value['frozen_micro'] == 0
    assert value['complete']
    assert decode_health(read_health(fake_store[1]), now=time.monotonic(), wall=time.time())


def test_a_timed_wait_on_the_frozen_health_clock_takes_what_it_asks_for(monkeypatch):
    began, _wall = _freeze_health_wall(monkeypatch)
    assert not threading.Semaphore(0).acquire(timeout=.25)
    with pytest.raises(queue.Empty):
        queue.Queue().get(timeout=.5)
    assert time.monotonic() - began == .75


def test_publish_backlog_read_has_its_own_deadline_and_tag(fake_store, monkeypatch):
    """The unresolved-index read steps over every delete the database still
    retains (its retention period of resolved settles in production), so the 500 ms money
    cut timed it out. It gets 1.5 s and a request tag; the grace read and every
    other read keep 500 ms. The budget plus the warm drain's two-second publish
    interval must stay inside the health freshness window."""
    from trusted_router import storage_gcp_async_admission as adapter
    from trusted_router.services.async_settle import CACHE_SECONDS
    store, db = fake_store
    seed(store, 2)
    now = dt.datetime.now(dt.UTC)
    _freeze_health_wall(monkeypatch, now)
    for record in db.settle_outbox.values():
        # In the inline-grace range, so publish also issues the grace read.
        record['created_at'] = (now - dt.timedelta(seconds=10)).isoformat()
    calls = []
    original = _FakeSnapshot.execute_sql
    def spy(self, sql, **kwargs):
        calls.append((sql, kwargs))
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', spy)
    assert publish_health(db)['backlog_count'] == 2
    backlog_sql = adapter.unresolved_statement()[0]
    [backlog] = [options for sql, options in calls if sql == backlog_sql]
    assert backlog['timeout'] == adapter.HEALTH_BACKLOG_READ_SECONDS == 1.5
    assert backlog['request_options'] == {'priority': 'PRIORITY_LOW', 'request_tag': 'tr_async_drain_backlog'}
    others = [options for sql, options in calls if sql != backlog_sql]
    assert [sql for sql, _ in calls].count(adapter.grace_statement('', '')[0]) == 1
    assert others and all(o['timeout'] == adapter.READ_DEADLINE_SECONDS == .5 for o in others)
    assert all(o['request_options'] == {'priority': 'PRIORITY_LOW'} for o in others)
    assert adapter.HEALTH_BACKLOG_READ_SECONDS + 2 < CACHE_SECONDS


@pytest.mark.parametrize('claim', [claim_housekeeping, lambda db: claim_health_publish(db, 2)])
def test_control_claim_transaction_deadline(fake_store, claim):
    db = fake_store[1]
    assert claim(db)
    assert db.last_timeout_secs == .5


class _SdkDatabase:
    """Runs callbacks through the real google-cloud-spanner
    Session.run_in_transaction over a mocked API. A GoogleAPICallError from the
    callback or from Commit is re-raised WITHOUT rollback. The test fake rolls
    back on every error and needs no transaction ID, which hid all of this: the
    SDK skips rollback, Transaction.rollback() sends nothing until the first
    response carries an ID, and a commit that times out is simply dropped. By
    default every statement times out; ``api`` replaces the mocked API.
    Snapshots delegate to the fake store so publish_health reaches its
    transaction."""

    def __init__(self, db, api=None):
        from unittest import mock

        from google.api_core.exceptions import DeadlineExceeded
        from google.cloud.spanner_v1 import DefaultTransactionOptions, ExecuteSqlRequest
        from google.cloud.spanner_v1 import Transaction as TransactionPB
        from google.cloud.spanner_v1.session import Session

        self._db = db
        self.tags = []
        self.lock_modes = []
        if api is None:
            api = mock.MagicMock()
            api.execute_streaming_sql.side_effect = DeadlineExceeded('read deadline')
            api.begin_transaction.return_value = TransactionPB(id=b'txn-1')
        self.api = api
        database = mock.MagicMock()
        database.name = 'projects/p/instances/i/databases/d'
        database.spanner_api = self.api
        database._route_to_leader_enabled = False
        database.observability_options = None
        database.log_commit_stats = False
        database.metadata_and_request_id.return_value = ([], 'request')
        database.with_error_augmentation.return_value = ([], mock.MagicMock())
        database._instance._client._query_options = ExecuteSqlRequest.QueryOptions()
        database._instance._client._client_context = None
        database._directed_read_options = None
        database.default_transaction_options = DefaultTransactionOptions()
        self._session = Session(database)
        self._session._session_id = 'session-1'
        self._session._is_multiplexed = True

        # Production wraps the store's database (storage_gcp.py); route through
        # the same wrapper so the test sees each RPC's real timeout.
        from trusted_router.storage_gcp_io import configure_spanner_rpc_deadlines
        self.rpc = {name: getattr(self.api, name)
                    for name in ('begin_transaction', 'execute_streaming_sql', 'commit', 'rollback')}
        self.spanner_api = self.api
        configure_spanner_rpc_deadlines(self)

    def snapshot(self, **kwargs):
        return self._db.snapshot(**kwargs)

    def run_in_transaction(self, func, **kwargs):
        self.tags.append(kwargs.get('transaction_tag'))
        self.lock_modes.append(kwargs.get('read_lock_mode'))
        return self._session.run_in_transaction(func, **kwargs)


def _freeze_rpc_clocks(monkeypatch):
    """Freeze the store wrapper's monotonic clock and the SDK's retry clock.

    The 0.5 s transaction deadline is wall time, and a loaded CI runner (price
    refresh run 42864346256) spent it before begin, so the wrapper raised
    DeadlineExceeded without sending any RPC. The RPCs here succeed or fail by
    themselves, so no part of these tests needs time to pass.
    """
    import types

    from google.cloud.spanner_v1 import _helpers as sdk_helpers
    from google.cloud.spanner_v1 import session as sdk_session

    from trusted_router import storage_gcp_io
    frozen = types.SimpleNamespace(**vars(storage_gcp_io.time))
    frozen.monotonic = lambda: 1000.0
    monkeypatch.setattr(storage_gcp_io, 'time', frozen)
    wall_now = [2_000_000_000.375]
    for module in (sdk_session, sdk_helpers):
        wall = types.SimpleNamespace(**vars(module.time))
        wall.time = lambda: wall_now[0]
        wall.sleep = lambda seconds: wall_now.__setitem__(0, wall_now[0] + seconds)
        monkeypatch.setattr(module, 'time', wall)


def _control_rows(*bodies):
    """One streamed result of ``SELECT body``, the shape the SDK decodes."""
    from google.cloud.spanner_v1 import (
        PartialResultSet,
        ResultSetMetadata,
        StructType,
        Type,
        TypeCode,
    )

    result = PartialResultSet(metadata=ResultSetMetadata(row_type=StructType(
        fields=[StructType.Field(name='body', type_=Type(code=TypeCode.STRING))])))
    result.values.extend(bodies)  # the constructor refuses a list of Values
    return iter([result])


def _aborted():
    """Aborted as Spanner sends it: RetryInfo asks for a 1 ms backoff."""
    from google.api_core.exceptions import Aborted
    from google.protobuf import duration_pb2
    from google.rpc import error_details_pb2

    info = error_details_pb2.RetryInfo(retry_delay=duration_pb2.Duration(nanos=1_000_000))
    cause = SimpleNamespace(trailing_metadata=lambda: [('google.rpc.retryinfo-bin', info.SerializeToString())])
    return Aborted('validation failed', errors=[cause])


class _ControlRowSpanner:
    """Spanner's locking on the control rows, reduced to what the 2026-11-13
    pileup needs. A pessimistic read holds ReaderShared on its row until its
    transaction ends; an optimistic read holds nothing and is checked at commit.
    A commit whose row another live transaction holds a read lock on waits, as
    the younger transaction under wound-wait, until the client's deadline; the
    SDK then drops it, still live and holding its own lock, until a rollback or
    Spanner's idle reaper ends it (``reap``). ``slow_commits`` makes the next
    commits time out the same way without a blocker: the transient Spanner
    stall that starts it. ``on_read`` runs once, after a read and before its
    rows reach the client."""

    def __init__(self):
        self.live = {}
        self.rows = {}
        self.ids = 0
        self.begun_modes = []
        self.slow_commits = 0
        self.lose_rollbacks = False
        self.rollbacks = []
        self.rollback_timeouts = []
        self.commits = []
        self.aborted = []
        self.on_read = None

    def api(self):
        # One per client database: the store wrapper rebinds methods on its api.
        return SimpleNamespace(begin_transaction=self.begin_transaction,
                               execute_streaming_sql=self.execute_streaming_sql,
                               commit=self.commit, rollback=self.rollback)

    def begin_transaction(self, request, **_):
        from google.cloud.spanner_v1 import Transaction as TransactionPB
        from google.cloud.spanner_v1 import TransactionOptions

        self.ids += 1
        txn = b'txn-%d' % self.ids
        self.begun_modes.append(request.options.read_write.read_lock_mode)
        optimistic = (request.options.read_write.read_lock_mode
                      == TransactionOptions.ReadWrite.ReadLockMode.OPTIMISTIC)
        self.live[txn] = dict(optimistic=optimistic, locks=set(), reads={})
        return TransactionPB(id=txn)

    def execute_streaming_sql(self, request, **_):
        txn = self.live[request.transaction.id]
        key = (request.params['kind'], request.params['id'])
        if not txn['optimistic']:
            txn['locks'].add(key)
        body, version = self.rows.get(key, (None, 0))
        txn['reads'][key] = version
        if self.on_read is not None:
            hook, self.on_read = self.on_read, None
            hook()
        return _control_rows(*([] if body is None else [body]))

    def commit(self, request, **_):
        from google.api_core.exceptions import DeadlineExceeded
        from google.cloud.spanner_v1 import CommitResponse

        txn = self.live[request.transaction_id]
        writes = {(m.insert_or_update.values[0][0], m.insert_or_update.values[0][1]):
                  m.insert_or_update.values[0][2] for m in request.mutations}
        if self.slow_commits:
            self.slow_commits -= 1
            raise DeadlineExceeded('commit deadline')
        if any(writes.keys() & other['locks'] for name, other in self.live.items()
               if name != request.transaction_id):
            raise DeadlineExceeded('commit deadline')
        del self.live[request.transaction_id]
        if txn['optimistic'] and any(self.rows.get(key, (None, 0))[1] != version
                                     for key, version in txn['reads'].items()):
            self.aborted.append(request.transaction_id)
            raise _aborted()
        for key, body in writes.items():
            self.rows[key] = (body, self.rows.get(key, (None, 0))[1] + 1)
        self.commits.append(request.transaction_id)
        return CommitResponse(commit_timestamp=dt.datetime.now(dt.UTC))

    def rollback(self, transaction_id, **kwargs):
        from google.api_core.exceptions import DeadlineExceeded

        self.rollbacks.append(transaction_id)
        self.rollback_timeouts.append(kwargs.get('timeout'))
        if self.lose_rollbacks:
            raise DeadlineExceeded('rollback deadline')
        self.live.pop(transaction_id, None)

    def lock_holders(self):
        return sorted(name for name, txn in self.live.items() if txn['locks'])

    def reap(self):
        self.live.clear()

    def body(self, identity):
        return json.loads(self.rows[(HEALTH_KIND, identity)][0])


@pytest.mark.parametrize('operation, tag', [
    (claim_housekeeping, 'tr_drain_control_claim'),
    (lambda db: claim_health_publish(db, 2), 'tr_drain_control_claim'),
    (publish_health, 'tr_drain_health_publish'),
])
def test_timed_out_control_read_rolls_back_its_transaction(fake_store, monkeypatch, operation, tag):
    # A timed-out read must end the transaction on the server, or it lives on
    # until Spanner reaps it (2026-11-09, when that read still held a lock).
    from google.api_core.exceptions import DeadlineExceeded

    _freeze_rpc_clocks(monkeypatch)
    db = _SdkDatabase(fake_store[1])
    with pytest.raises(DeadlineExceeded):
        operation(db)
    assert db.rpc['begin_transaction'].call_count == 1
    assert db.rpc['execute_streaming_sql'].call_count >= 1
    [call] = db.rpc['rollback'].call_args_list
    assert call.kwargs['transaction_id'] == b'txn-1'
    # begin shares the transaction's 0.5 s deadline (a slow Spanner cannot
    # hold the drain thread on it); the rollback gets its own floor.
    [begin] = db.rpc['begin_transaction'].call_args_list
    assert 0 < begin.kwargs['timeout'] <= .5
    assert call.kwargs['timeout'] > 1
    assert db.tags == [tag]


_CONTROL_OPERATIONS = [
    pytest.param(claim_housekeeping, 'housekeeping-v1', id='housekeeping'),
    pytest.param(lambda db: claim_health_publish(db, 2), HEALTH_PUBLISH_ID, id='health-claim'),
    pytest.param(publish_health, HEALTH_ID, id='health-publish'),
]


@pytest.mark.parametrize('operation, identity', _CONTROL_OPERATIONS)
def test_control_transactions_read_without_locks(fake_store, monkeypatch, operation, identity):
    from google.cloud.spanner_v1 import TransactionOptions

    from trusted_router.storage_gcp_async_admission import CONTROL_READ_LOCK_MODE

    assert CONTROL_READ_LOCK_MODE == TransactionOptions.ReadWrite.ReadLockMode.OPTIMISTIC
    _freeze_rpc_clocks(monkeypatch)
    spanner = _ControlRowSpanner()
    db = _SdkDatabase(fake_store[1], api=spanner.api())
    operation(db)
    assert db.lock_modes == [CONTROL_READ_LOCK_MODE]
    # The option reaches BeginTransaction, where Spanner reads it.
    assert spanner.begun_modes == [CONTROL_READ_LOCK_MODE]
    assert spanner.commits == [b'txn-1'] and spanner.live == {} and spanner.rollbacks == []
    assert spanner.body(identity)['observed_at'] > 0
    operation(fake_store[1])
    assert fake_store[1].last_read_lock_mode == CONTROL_READ_LOCK_MODE


@pytest.mark.parametrize('operation, identity', _CONTROL_OPERATIONS)
def test_timed_out_control_commit_rolls_back_its_transaction(fake_store, monkeypatch, operation, identity):
    # Session.run_in_transaction re-raises a commit's DeadlineExceeded without
    # a rollback; the server would keep the transaction until it reaps it.
    from google.api_core.exceptions import DeadlineExceeded

    _freeze_rpc_clocks(monkeypatch)
    spanner = _ControlRowSpanner()
    spanner.slow_commits = 1
    db = _SdkDatabase(fake_store[1], api=spanner.api())
    with pytest.raises(DeadlineExceeded):
        operation(db)
    assert spanner.rollbacks == [b'txn-1'] and spanner.live == {}
    # Bounded by the store's rollback floor, not its 20 s transaction budget.
    [timeout] = spanner.rollback_timeouts
    assert 1 < timeout <= 2
    assert (HEALTH_KIND, identity) not in spanner.rows


@pytest.mark.parametrize('optimistic, dispose, lose_rollbacks, piles_up', [
    pytest.param(True, True, False, False, id='fixed'),
    pytest.param(True, True, True, False, id='fixed-rollbacks-lost'),
    pytest.param(True, False, True, False, id='optimistic-alone'),
    pytest.param(False, True, False, False, id='rollback-alone'),
    pytest.param(False, True, True, True, id='rollback-alone-lost'),
    pytest.param(False, False, False, True, id='before-the-fix'),
])
def test_one_slow_commit_does_not_pile_up(fake_store, monkeypatch, optimistic, dispose, lose_rollbacks,
                                          piles_up):
    """The 2026-11-13 22:08Z pileup: one drain publishing about once a second.

    One commit times out on the client (a transient Spanner stall). Before the
    fix, its transaction stayed live holding ReaderShared on the health row, so
    each later publish waited behind it, timed out, and left its own lock,
    until Spanner's idle reaper ended them. The model reproduces that with both
    protections removed. Optimistic reads alone end it (an orphan holds no
    lock), and so does the rollback while it reaches the server.
    """
    from google.api_core.exceptions import DeadlineExceeded
    from google.cloud.spanner_v1 import TransactionOptions

    from trusted_router import storage_gcp_async_admission as admission

    _freeze_rpc_clocks(monkeypatch)
    if not optimistic:
        monkeypatch.setattr(admission, 'CONTROL_READ_LOCK_MODE',
                            TransactionOptions.ReadWrite.ReadLockMode.PESSIMISTIC)
    if not dispose:
        monkeypatch.setattr(admission, '_dispose_attempt', lambda opened: None)
    spanner = _ControlRowSpanner()
    spanner.lose_rollbacks = lose_rollbacks
    db = _SdkDatabase(fake_store[1], api=spanner.api())
    publish_health(db)
    spanner.slow_commits = 1
    with pytest.raises(DeadlineExceeded):
        publish_health(db)
    outcomes = []
    for _tick in range(5):
        try:
            outcomes.append(publish_health(db)['observed_at'])
        except DeadlineExceeded:
            outcomes.append('timeout')
    if piles_up:
        assert outcomes == ['timeout'] * 5
        assert len(spanner.lock_holders()) == 6  # the stalled commit and every tick after it
        spanner.reap()
        assert publish_health(db)['observed_at'] == spanner.body(HEALTH_ID)['observed_at']
    else:
        assert 'timeout' not in outcomes and outcomes == sorted(outcomes)
        assert spanner.body(HEALTH_ID)['observed_at'] == outcomes[-1]
        assert spanner.lock_holders() == []


def test_concurrent_publish_cannot_overwrite_a_newer_record(fake_store, monkeypatch):
    # Two drains: the newer observation commits between the older one's read
    # and its commit. Without a read lock, Spanner's commit check aborts the
    # older writer, and its retry reads the newer record and leaves it.
    _freeze_rpc_clocks(monkeypatch)
    spanner = _ControlRowSpanner()
    older, newer = (_SdkDatabase(fake_store[1], api=spanner.api()) for _ in range(2))
    published = {}
    spanner.on_read = lambda: published.setdefault('newer', publish_health(newer))
    published['older'] = publish_health(older)
    assert published['older']['observed_at'] < published['newer']['observed_at']
    assert spanner.body(HEALTH_ID) == published['newer']
    # txn-1 (older) read no record and aborted at commit; txn-2 (newer)
    # committed; txn-3 is the older drain's retry, which wrote nothing.
    assert spanner.aborted == [b'txn-1']
    assert spanner.commits == [b'txn-2', b'txn-3'] and spanner.live == {}


def test_concurrent_drains_claim_one_publication_per_interval(fake_store, monkeypatch):
    _freeze_rpc_clocks(monkeypatch)
    spanner = _ControlRowSpanner()
    first, second = (_SdkDatabase(fake_store[1], api=spanner.api()) for _ in range(2))
    claims = []
    spanner.on_read = lambda: claims.append(('second', claim_health_publish(second, 2)))
    claims.append(('first', claim_health_publish(first, 2)))
    # Both read a free claim; the first drain's commit is the later one, so it
    # aborts, and its retry reads the second drain's claim.
    assert claims == [('second', True), ('first', False)]
    assert spanner.aborted == [b'txn-1'] and spanner.live == {}


def test_housekeeping_only_on_legacy_watchdog(fake_store, monkeypatch):
    counts = []
    clock = [1000.]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    from trusted_router.storage_gcp_authorize import ReapPassResult
    reaps = []
    monkeypatch.setattr(SpannerSettleOutbox, 'purge_done', lambda *a: counts.append(clock[0]) or 0)
    def reap(*a, **kw):
        reaps.append(clock[0])
        assert kw['limit'] == 200
        return ReapPassResult(count=0)
    monkeypatch.setattr(type(fake_store[0]), 'reap_expired_reservations_result', reap)
    for poll in range(31):
        clock[0] = 1000 + poll * 10
        worker.drain_pass(1, settings=settings())
    assert counts == reaps == []
    # The scheduler's unchanged legacy pass owns purge/reap, bounded to 200.
    for now in (1300, 1600):
        clock[0] = now
        drain.drain_settle_outbox(1)
    assert counts == reaps == [1300, 1600]
    # Independent replicas race on the same complete PK; only one wins.
    clock[0] = 1600
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: claim_housekeeping(fake_store[1]), range(6)))
    assert sum(results) == 1


def test_concurrent_claims_and_owner_crash_fences(fake_store, monkeypatch):
    from trusted_router import storage_gcp_settle_outbox as module
    store, db = fake_store
    box = seed(store, 16)
    stamp = ['2026-10-06T01:00:00+00:00']
    for row in db.settle_outbox.values():
        row['next_attempt_at'] = '2026-10-05T00:00:00+00:00'
    monkeypatch.setattr(module, '_iso_now', lambda: stamp[0])
    lease = '2026-10-06T01:00:10+00:00'
    candidate = box.due(limit=1)[0]
    barrier = threading.Barrier(6)
    def claim(i):
        barrier.wait()
        return box._claim_one(replace(candidate), owner=f'owner-{i}', lease_until=lease)
    with ThreadPoolExecutor(max_workers=6) as pool:
        winners = list(pool.map(claim, range(6)))
    assert sum(winners) == 1
    owner = f'owner-{winners.index(True)}'
    assert not box._claim_one(candidate, owner='takeover', lease_until=lease)
    assert box.mark(candidate.authorization_id, 'settle', done=True, lease_owner='wrong') is None
    assert not box.park(candidate.authorization_id, 'settle', lease_owner='wrong')
    stamp[0] = lease  # strict less-than, not <=
    assert not box._claim_one(candidate, owner='takeover', lease_until=lease)
    stamp[0] = '2026-10-06T01:00:11+00:00'
    assert box._claim_one(candidate, owner='takeover', lease_until='2026-10-06T01:01:00+00:00')
    assert box.mark(candidate.authorization_id, 'settle', done=True, lease_owner=owner) is None
    assert not box.park(candidate.authorization_id, 'settle', lease_owner=owner)
    assert box.mark(candidate.authorization_id, 'settle', done=True, lease_owner='takeover') == 'done'


def test_claims_never_exceed_running_slots(fake_store, monkeypatch):
    store, db = fake_store
    _freeze_worker_time(monkeypatch)
    seed(store, 24)
    changed = threading.Condition()
    active, unfinished, seen, applied, errors = set(), set(), [], [], []
    peak = applying = 0
    submitted = False
    original = SpannerSettleOutbox.claim_candidates
    def finished(future):
        with changed:
            unfinished.discard(future)
            changed.notify_all()
    class Pool(ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            with changed:
                unfinished.add(future)
            future.add_done_callback(finished)
            return future
    def as_completed(futures):
        nonlocal submitted
        with changed:
            submitted = True
            changed.notify_all()
        yield from worker_as_completed(futures)
        submitted = False
    def claim(self, candidates, **kwargs):
        nonlocal peak
        # Account claims, not only applies: executor-queued leases count too.
        with changed:
            rows = original(self, candidates, **kwargs)
            for row in rows:
                if row.authorization_id in seen:
                    errors.append(f'duplicate claim {row.authorization_id}')
                seen.append(row.authorization_id)
                active.add(row.authorization_id)
            peak = max(peak, len(active))
            return rows
    def apply(row):
        # No apply ends before every slot that can run has its claim.
        nonlocal applying
        with changed:
            applied.append(row.authorization_id)
            applying += 1
            changed.notify_all()
            try:
                ok = changed.wait_for(
                    lambda: bool(errors) or (
                        submitted and applying >= min(len(unfinished), pools[-1]._max_workers)
                    ),
                    GUARD,
                )
                if not ok:
                    errors.append(f'apply timed out waiting for slots on {row.authorization_id}')
            finally:
                applying -= 1
                active.discard(row.authorization_id)
                changed.notify_all()
        return ApplyOutcome.SETTLED_NOW
    pools = []
    def pool(**kwargs):
        pools.append(Pool(**kwargs))
        return pools[-1]
    worker_as_completed = worker.as_completed
    monkeypatch.setattr(worker, 'as_completed', as_completed)
    monkeypatch.setattr(worker, 'ThreadPoolExecutor', pool)
    monkeypatch.setattr(SpannerSettleOutbox, 'claim_candidates', claim)
    monkeypatch.setattr(drain, 'apply_frozen_settle', apply)
    result = worker.drain_pass(24, settings=settings(settle_outbox_worker_concurrency=3))
    assert errors == []
    assert peak == 3
    assert result['claimed'] == len(seen) == 24
    assert Counter(applied) == Counter(seen) == Counter(f'fast-{i}' for i in range(24))
    assert not active
    assert all(r['status'] == 'done' for r in db.settle_outbox.values())
    shards = {p['shard'] for p in db.snapshot_sql_params if 'shard' in p}
    assert shards == set(range(16))


@pytest.mark.parametrize('expired', ['lease', 'budget'])
def test_batch_tail_expired_claim_never_applied(monkeypatch, expired):
    row = _row(_bare_authorization('tail'))
    row.leased_until = '2000-01-01T00:00:00Z' if expired == 'lease' else '2099-01-01T00:00:00Z'
    clock = iter([0., 2.])
    monkeypatch.setattr(worker.time, 'monotonic', lambda: next(clock, 2.))
    calls = []
    monkeypatch.setattr(drain, 'apply_frozen_settle', lambda row: calls.append(row) or ApplyOutcome.SETTLED_NOW)
    monkeypatch.setattr(drain, '_resolve_row', lambda *args, **kw: None)
    released = []
    box = SimpleNamespace(due_shard=lambda **kw: [row], claim_candidates=lambda rows, **kw: rows,
                          release_claim=lambda value: released.append(value) or True,
                          _database=None, _pt=None, _async_fence=False)
    assert worker._apply_slot(box, 0, 30, 1. if expired == 'budget' else 10.) == (1, 'deferred', 0)
    assert calls == []
    # A claim past the budget is handed back; an expired lease has nothing to free.
    assert released == ([row] if expired == 'budget' else [])


def test_settings_and_loop_stop(fake_store, monkeypatch):
    defaults = Settings(environment='test')
    expected = dict(settle_outbox_fast_drain_enabled=False, settle_outbox_poll_interval_seconds=300,
                    settle_outbox_health_publish_interval_seconds=2,
                    settle_outbox_claim_batch=500, settle_outbox_worker_concurrency=1,
                    settle_outbox_lease_seconds=300, settle_outbox_pass_budget_seconds=240)
    assert {k: getattr(defaults, k) for k in expected} == expected
    for kwargs in [dict(settle_outbox_worker_concurrency=33), dict(settle_outbox_claim_batch=0),
                   dict(settle_outbox_health_publish_interval_seconds=0),
                   dict(settle_outbox_health_publish_interval_seconds=5.01),
                   dict(settle_outbox_health_publish_interval_seconds=float('nan')),
                   dict(settle_outbox_lease_seconds=30, settle_outbox_pass_budget_seconds=30)]:
        with pytest.raises(ValueError):
            settings(**kwargs)
    worker.run_worker(defaults, threading.Event())
    calls = []
    class Stop:
        def is_set(self):
            return len(calls) == 3
        def wait(self, interval):
            assert 0 <= interval <= .01
    monkeypatch.setattr(worker, 'drain_pass', lambda *a, **kw: calls.append(kw['start_shard']))
    worker.run_worker(settings(settle_outbox_poll_interval_seconds=.01), Stop())
    assert calls == [0, 1, 2]


def test_docs_literal_is_builder_fixture():
    import re
    from pathlib import Path
    root = Path(__file__).parents[1]
    doc = (root/'docs/design/async-settle-outbox-v1.md').read_text().split('### 3.1')[1].split('### 3.2')[0]
    fixture = json.loads((root/'tests/fixtures/async_settlement/authorize_v1_builder.json').read_text())
    blocks = [json.loads(block) for block in re.findall(r'```json\n(.*?)\n```', doc, re.S)]
    assert blocks == [fixture['claims'], fixture['response']]


@pytest.mark.parametrize('replicas,polls,poll,interval', [(1, 9, 1., 2.), (6, 17, .25, 2.), (4, 21, .5, 5.)])
def test_health_publish_cadence_across_workers(fake_store, monkeypatch, replicas, polls, poll, interval):
    db = fake_store[1]
    clock = [1000.]
    observations = []
    lock = threading.Lock()
    original = _FakeSnapshot.execute_sql
    def query(self, sql, **kwargs):
        if 'FORCE_INDEX=tr_settle_outbox_unresolved' in sql:
            with lock:
                observations.append(clock[0])
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', query)
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    cfg = settings(settle_outbox_health_publish_interval_seconds=interval)
    with ThreadPoolExecutor(max_workers=replicas) as pool:
        for tick in range(polls):
            clock[0] = 1000. + tick * poll
            barrier = threading.Barrier(replicas)
            def run(_, barrier=barrier):
                barrier.wait()
                return worker.drain_pass(1, settings=cfg)
            assert all(result['claimed'] == 0 for result in pool.map(run, range(replicas)))
    assert len(observations) == math.ceil(polls * poll / interval)
    assert all(b - a >= interval for a, b in zip(observations[:-1], observations[1:], strict=True))
    assert read_health(db)['observed_at'] == observations[-1]
    claim = json.loads(db.rows[(HEALTH_KIND, HEALTH_PUBLISH_ID)].body)
    assert claim['observed_at'] == observations[-1]


@pytest.mark.parametrize('failure', [False, True])
def test_health_claim_loss_or_failure_preserves_apply(fake_store, monkeypatch, failure):
    _freeze_worker_time(monkeypatch)
    monkeypatch.setattr(time, 'time', lambda: 1000.)
    store, db = fake_store
    seed(store, 1)
    assert claim_health_publish(db, 2)
    assert not claim_health_publish(db, 2)
    if failure:
        def fail(*args):
            raise TimeoutError
        monkeypatch.setattr(worker, 'claim_health_publish', fail)
    publications = []
    monkeypatch.setattr(worker, 'publish_health', lambda db: publications.append(1))
    monkeypatch.setattr(drain, 'apply_frozen_settle', lambda row: ApplyOutcome.SETTLED_NOW)
    result = worker.drain_pass(1, settings=settings())
    assert result['claimed'] == 1 and result['outcomes'] == {ApplyOutcome.SETTLED_NOW: 1}
    assert db.settle_outbox[('fast-0', 'settle')]['status'] == 'done'
    assert publications == []


def test_newer_health_observation_wins(fake_store, monkeypatch):
    db = fake_store[1]
    clock = [1000.]
    entered, release = threading.Event(), threading.Event()
    original = _FakeSnapshot.execute_sql
    def query(self, sql, **kwargs):
        if 'FORCE_INDEX=tr_settle_outbox_unresolved' in sql and clock[0] == 1000.:
            entered.set()
            assert release.wait(GUARD)
        return original(self, sql, **kwargs)
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', query)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(publish_health, db)
        try:
            assert entered.wait(GUARD)
            clock[0] = 1002.
            newer = publish_health(db)
        finally:
            release.set()
        assert old.result()['observed_at'] == 1000.
    assert read_health(db) == newer


def test_sparse_health_query_orders_before_limit_and_tracks_status(fake_store):
    store, db = fake_store
    box = seed(store, 4)
    for i, row in enumerate(db.settle_outbox.values()):
        row['created_at'] = f'2026-01-01T00:00:0{i}+00:00'
    assert box.mark('fast-0', 'settle', done=True) == 'done'
    assert box.mark('fast-2', 'settle', done=False, force_dead=True) == 'dead'
    sql, params, types = unresolved_statement()
    assert sql == ('SELECT unresolved_at, actual_cost_micro, status FROM tr_settle_outbox'
                   '@{FORCE_INDEX=tr_settle_outbox_unresolved} '
                   'WHERE unresolved_at IS NOT NULL ORDER BY unresolved_at LIMIT @limit')
    assert params == {'limit': 10001}
    with db.snapshot() as snapshot:
        rows = list(snapshot.execute_sql(sql, params={'limit': 2}, param_types=types))
    assert rows == [['2026-01-01T00:00:01+00:00', 777777, 'pending'],
                    ['2026-01-01T00:00:02+00:00', 777777, 'dead']]


def grace_rows(fake_store, *specs, frozen, now=None):
    """One row per (age, due, attempts, async_version, status[, last_error]): created
    `age` seconds ago, next_attempt_at `due` seconds after creation (None: NULL). The
    publisher's clocks are pinned to that now with `frozen`, the test's monkeypatch."""
    store, db = fake_store
    seed(store, len(specs))
    now = now or dt.datetime.now(dt.UTC)
    _freeze_health_wall(frozen, now)
    for i, (age, due, attempts, version, status, *note) in enumerate(specs):
        created = now - dt.timedelta(seconds=age)
        db.settle_outbox[(f'fast-{i}', 'settle')].update(
            created_at=created.isoformat(), attempts=attempts, async_version=version, status=status,
            last_error=note[0] if note else None,
            next_attempt_at=None if due is None else (created + dt.timedelta(seconds=due)).isoformat())
    return db


PARKED = 'typed store unavailable'  # park's note: a park keeps attempts and moves next_attempt_at


@pytest.mark.parametrize('spec, closed', [
    ((30, 60, 0, None, 'pending'), False),     # in its inline grace
    ((5.5, 60, 0, None, 'pending'), False),    # just past 5 s: the first age the read recounts
    ((63, 60, 0, None, 'pending'), False),     # due 3 s ago
    ((65.5, 60, 0, None, 'pending'), True),    # due 5.5 s ago
    ((90, 60, 0, None, 'pending'), True),      # past the read range
    ((20, 0, 0, None, 'pending'), True),       # due at once (a contended one-commit)
    ((20, 60, 1, None, 'pending'), True),      # attempted: retries are lag
    ((20, 60, 0, 1, 'pending'), True),         # an async row
    ((20, None, 0, None, 'dead'), True),
    ((10, 70, 0, None, 'pending', PARKED), True),    # due at once, claimed, then parked for 60 s
    ((30, 3600, 0, None, 'pending', PARKED), True),  # parked for an hour: drain lag, not grace
    ((30, 3600, 0, None, 'pending'), False),   # written due later than 60 s: in grace until 60 s
    ((65.5, 3600, 0, None, 'pending'), True),  # ... and counted from 60 s at the latest
    ((20, None, 0, None, 'pending'), True),    # no due time to read
    ((20, -10, 0, None, 'pending'), True),     # due before it was written: counts from creation
], ids=['grace', 'grace-past-5s', 'just-due', 'overdue', 'old', 'due-at-once', 'attempted', 'async', 'dead',
        'parked-contended', 'parked', 'due-late', 'due-late-past-grace', 'no-due-time', 'due-before-creation'])
def test_inline_grace_counts_from_due_time(fake_store, monkeypatch, spec, closed):
    wall_dt = dt.datetime(2026, 10, 6, 1, 0, 0, tzinfo=dt.UTC)
    wall = wall_dt.timestamp()
    db = grace_rows(fake_store, spec, frozen=monkeypatch, now=wall_dt)
    value = publish_health(db)
    assert value['worker_heartbeat'] == wall
    assert (value['p95_age_seconds'] > 5) is closed
    assert value['oldest_unresolved_age_seconds'] >= spec[0]  # creation age, every row
    # By the clocks as they stand after the publication, so its time counts.
    assert (decode_health(read_health(db), now=time.monotonic(), wall=time.time()) is None) is closed


def test_inline_grace_recounts_only_its_share_of_equal_ages(fake_store, monkeypatch):
    # Written in the same second as an async row: only the grace row's age is recounted.
    value = publish_health(grace_rows(fake_store, (30, 60, 0, None, 'pending'), (30, 0, 0, 1, 'pending'), frozen=monkeypatch))
    assert value['p50_age_seconds'] == 0 and value['p95_age_seconds'] >= 30


def test_inline_grace_not_read_past_the_row_bound(fake_store, monkeypatch):
    from trusted_router import storage_gcp_async_admission as adapter
    db = grace_rows(fake_store, (31, 60, 0, None, 'pending'), (30, 60, 0, None, 'pending'), frozen=monkeypatch)
    assert publish_health(db)['p95_age_seconds'] == 0
    reads = []
    original = _FakeSnapshot.execute_sql
    def spy(self, sql, **kwargs):
        reads.append(sql)
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', spy)
    monkeypatch.setattr(adapter, 'GRACE_ROW_LIMIT', 2)
    assert publish_health(db)['p95_age_seconds'] == 0  # exactly at the bound: read
    assert len(reads) == 2
    reads.clear()
    monkeypatch.setattr(adapter, 'GRACE_ROW_LIMIT', 1)
    value = publish_health(db)  # two rows in range, bound one: no grace rows read, creation ages stand
    # The gate is then closed, so the rows parked for the fast path are looked for (none here).
    assert [sql.split(' FROM ')[0] for sql in reads] == [
        'SELECT unresolved_at, actual_cost_micro, status', 'SELECT next_attempt_at, unresolved_at']
    assert value['p95_age_seconds'] >= 31


def test_inline_grace_not_read_from_a_truncated_backlog(fake_store, monkeypatch, caplog):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter
    db = grace_rows(fake_store, (90, 60, 0, None, 'pending'), (30, 60, 0, None, 'pending'), frozen=monkeypatch)
    reads = []
    original = _FakeSnapshot.execute_sql
    def spy(self, sql, **kwargs):
        reads.append(sql)
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', spy)
    monkeypatch.setattr(adapter, 'HEALTH_ROW_LIMIT', 2)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)  # exactly at the bound and complete: read, and the grace row recounted
    # The 90-s row keeps the gate closed, so the rows parked for the fast path are looked for too.
    # The alert makes no database read of its own, so the 90-s row (in 66..121 s, outside
    # admission's 5-to-66 s grace lookup) is inconclusive rather than overdue.
    assert [sql.split(' FROM ')[0] for sql in reads] == [
        'SELECT unresolved_at, actual_cost_micro, status', 'SELECT unresolved_at, next_attempt_at',
        'SELECT next_attempt_at, unresolved_at']
    assert value['complete'] is True and value['p50_age_seconds'] == 0
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=2']
    reads.clear()
    caplog.clear()
    monkeypatch.setattr(adapter, 'HEALTH_ROW_LIMIT', 1)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)  # the covering read is truncated: its count of the range proves nothing
    assert len(reads) == 1 and value['complete'] is False
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=2']


def test_inline_grace_read_failure_publishes_creation_ages(fake_store, monkeypatch, caplog):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter
    db = grace_rows(fake_store, (30, 60, 0, None, 'pending'), frozen=monkeypatch)
    original = _FakeSnapshot.execute_sql
    def failing(self, sql, **kwargs):
        if sql.startswith('SELECT unresolved_at, next_attempt_at'):
            raise RuntimeError('grace read failed')
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', failing)
    monkeypatch.setattr(adapter, '_read_failure_logs', {})
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['p95_age_seconds'] >= 30 and read_health(db) == value  # a record still goes out
    assert [r.getMessage().split(' elapsed_ms=')[0] for r in caplog.records] == [
        'async admission read failed operation=drain_grace reason=other']


def test_inline_grace_read_only_when_a_row_could_turn_the_gate(fake_store, monkeypatch):
    db = grace_rows(fake_store, (2, 60, 0, None, 'pending'), (150, 60, 0, None, 'pending'), frozen=monkeypatch)
    reads = []
    original = _FakeSnapshot.execute_sql
    def spy(self, sql, **kwargs):
        reads.append((self, sql, kwargs.get('params')))
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', spy)
    publish_health(db)
    # No row between 5 s and 66 s: no grace read. The alert makes no read of its own.
    # The 150-s row closes the gate, so the rows parked for the fast path are looked for.
    assert [sql.split(' FROM ')[0] for _, sql, _ in reads] == [
        'SELECT unresolved_at, actual_cost_micro, status', 'SELECT next_attempt_at, unresolved_at']
    reads.clear()
    created = dt.datetime.fromtimestamp(time.time(), dt.UTC) - dt.timedelta(seconds=30)
    db.settle_outbox[('fast-0', 'settle')].update(
        created_at=created.isoformat(), next_attempt_at=(created + dt.timedelta(seconds=60)).isoformat())
    value = publish_health(db)
    assert len(reads) == 3 and reads[0][0] is reads[1][0] is reads[2][0]  # one snapshot for every read
    assert reads[1][1].startswith('SELECT unresolved_at, next_attempt_at FROM tr_settle_outbox')
    since, until = (dt.datetime.fromisoformat(reads[1][2][k].replace('Z', '+00:00')).timestamp()
                    for k in ('since', 'until'))
    assert (since, until) == pytest.approx((value['observed_at'] - 66, value['observed_at'] - 5), abs=1e-3)
    assert value['p50_age_seconds'] == 0 and value['p95_age_seconds'] >= 150  # the 150-s row still counts

    # A 90-s row is past admission's 5-to-66 s grace range; the alert makes no read of its own,
    # so only admission's three reads (backlog, 5-to-66 s grace, leased-wait) run on the snapshot.
    reads.clear()
    created_90 = dt.datetime.fromtimestamp(time.time(), dt.UTC) - dt.timedelta(seconds=90)
    db.settle_outbox[('fast-1', 'settle')].update(
        created_at=created_90.isoformat(), next_attempt_at=(created_90 + dt.timedelta(seconds=60)).isoformat())
    value_90 = publish_health(db)
    assert len(reads) == 3 and reads[0][0] is reads[1][0] is reads[2][0]
    assert [sql.split(' FROM ')[0] for _, sql, _ in reads] == [
        'SELECT unresolved_at, actual_cost_micro, status',
        'SELECT unresolved_at, next_attempt_at',
        'SELECT next_attempt_at, unresolved_at',
    ]
    adm_since, adm_until = (dt.datetime.fromisoformat(reads[1][2][k].replace('Z', '+00:00')).timestamp()
                            for k in ('since', 'until'))
    assert (adm_since, adm_until) == pytest.approx((value_90['observed_at'] - 66, value_90['observed_at'] - 5), abs=1e-3)
    assert value_90['p50_age_seconds'] == 0 and value_90['p95_age_seconds'] >= 90


WAITING = 'fast path undecided'  # the drain's note on a leased intent the fast path has not decided
BACKLOG_READ, GRACE_READ, WAIT_READ = ('SELECT unresolved_at, actual_cost_micro, status',
                                       'SELECT unresolved_at, next_attempt_at',
                                       'SELECT next_attempt_at, unresolved_at')


def wait_rows(fake_store, *specs, frozen, now=None):
    """One row per (age, due_in, note[, status[, async_version]]): created `age` seconds ago,
    next_attempt_at `due_in` seconds from now (None: NULL), last_error `note`. The
    publisher's clocks are pinned to that now with `frozen`, the test's monkeypatch."""
    store, db = fake_store
    seed(store, len(specs))
    now = now or dt.datetime.now(dt.UTC)
    _freeze_health_wall(frozen, now)
    for i, (age, due_in, note, *rest) in enumerate(specs):
        status, version = rest[0] if rest else 'pending', rest[1] if len(rest) > 1 else 1
        db.settle_outbox[(f'fast-{i}', 'settle')].update(
            created_at=(now - dt.timedelta(seconds=age)).isoformat(), attempts=0, async_version=version,
            status=status, last_error=note,
            next_attempt_at=None if due_in is None else (now + dt.timedelta(seconds=due_in)).isoformat())
    return db


def read_spy(monkeypatch):
    reads = []
    original = _FakeSnapshot.execute_sql
    def spy(self, sql, **kwargs):
        reads.append((sql.split(' FROM ')[0], kwargs.get('params')))
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', spy)
    return reads


@pytest.mark.parametrize('spec, closed', [
    ((30, 200, WAITING), False),             # parked, not yet due: the fast path's time
    ((3600, 250, WAITING), False),           # an owner gone for an hour
    ((3 * 3600 + 200, 100, WAITING), False), # parked just before three hours old, mid-park
    ((3 * 3600 + 302, 10, WAITING), True),   # older than the drain still parks
    ((30, -2, WAITING), False),              # due 2 s ago: the drain's lag in asking again
    ((30, -6, WAITING), True),               # due 6 s ago: drain lag over the limit
    ((30, 400, WAITING), True),              # parked for longer than the drain parks such a row
    ((30, -40, WAITING), True),              # due before it was written
    ((30, None, WAITING), True),             # no due time to read
    ((30, 200, WAITING, 'dead'), True),
    ((30, 200, PARKED), True),               # any other park is drain lag, as before
    ((30, 200, None), True),                 # not parked at all
    ((30, 200, WAITING + ' '), True),        # the note exactly
], ids=['parked', 'owner-gone', 'near-three-hours', 'past-three-hours', 'just-due', 'overdue', 'parked-too-long',
        'due-before-creation', 'no-due-time', 'dead', 'other-park', 'no-note', 'other-note'])
def test_leased_wait_is_left_out_until_its_park_falls_due(fake_store, monkeypatch, spec, closed):
    wall_dt = dt.datetime(2026, 10, 6, 1, 0, 0, tzinfo=dt.UTC)
    wall = wall_dt.timestamp()
    db = wait_rows(fake_store, spec, frozen=monkeypatch, now=wall_dt)
    value = publish_health(db)
    assert value['worker_heartbeat'] == wall
    assert (value['p95_age_seconds'] > 5) is closed
    # Left out of the percentiles only: the row is still counted, and its creation age is the oldest.
    assert value['backlog_count'] == value['sample_count'] == 1 and value['frozen_micro'] > 0
    assert value['oldest_unresolved_age_seconds'] >= spec[0]
    # By the clocks as they stand after the publication, so its time counts.
    assert (decode_health(read_health(db), now=time.monotonic(), wall=time.time()) is None) is closed


def test_leased_wait_cannot_lower_the_percentile_other_rows_set(fake_store, monkeypatch):
    # Nineteen parked rows and one lagging async row. Counted as zero, the nineteen would put
    # both percentiles at zero; left out, the lagging row sets them.
    wall_dt = dt.datetime(2026, 10, 6, 1, 0, 0, tzinfo=dt.UTC)
    wall = wall_dt.timestamp()
    db = wait_rows(fake_store, *[(30, 200, WAITING)] * 19, (20, 0, None), frozen=monkeypatch, now=wall_dt)
    value = publish_health(db)
    assert value['worker_heartbeat'] == wall
    assert value['p50_age_seconds'] >= 20 and value['p95_age_seconds'] >= 20
    assert value['backlog_count'] == 20
    assert decode_health(read_health(db), now=1000.375, wall=wall) is None


def test_leased_wait_counts_from_when_its_park_fell_due(fake_store, monkeypatch):
    value = publish_health(wait_rows(fake_store, (600, -3, WAITING), (1, 0, None), frozen=monkeypatch))
    assert value['p95_age_seconds'] == pytest.approx(3) and value['p50_age_seconds'] == pytest.approx(1)
    assert value['oldest_unresolved_age_seconds'] == pytest.approx(600)


def test_leased_wait_takes_only_its_share_of_equal_ages(fake_store, monkeypatch):
    # Written in the same instant as an async row: only the parked row is left out.
    store, db = fake_store
    wait_rows(fake_store, (30, 200, WAITING), (30, 0, None), frozen=monkeypatch)
    same = db.settle_outbox[('fast-0', 'settle')]['created_at']
    db.settle_outbox[('fast-1', 'settle')]['created_at'] = same
    value = publish_health(db)
    assert value['p50_age_seconds'] >= 30 and value['p95_age_seconds'] >= 30
    # ... and beside a row in its inline grace written in that instant, each is recounted once.
    db.settle_outbox[('fast-1', 'settle')].update(
        async_version=None, next_attempt_at=(dt.datetime.fromisoformat(same) + dt.timedelta(seconds=60)).isoformat())
    assert publish_health(db)['p95_age_seconds'] == 0


def test_leased_wait_not_read_past_the_row_bound(fake_store, monkeypatch, caplog):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter
    db = wait_rows(fake_store, (31, 200, WAITING), (30, 200, WAITING), frozen=monkeypatch)
    reads = read_spy(monkeypatch)
    monkeypatch.setattr(adapter, 'LEASED_WAIT_ROW_LIMIT', 2)
    with caplog.at_level(logging.WARNING):
        assert publish_health(db)['p95_age_seconds'] == 0  # exactly at the bound: read
    assert [sql for sql, _ in reads] == [BACKLOG_READ, GRACE_READ, WAIT_READ] and reads[2][1]['limit'] == 2
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []
    reads.clear()
    caplog.clear()
    monkeypatch.setattr(adapter, 'LEASED_WAIT_ROW_LIMIT', 1)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)  # two rows in range, bound one: not read, every age stands
    assert [sql for sql, _ in reads] == [BACKLOG_READ, GRACE_READ] and value['p95_age_seconds'] >= 31
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


def test_leased_wait_bound_counts_every_row_in_the_range(fake_store, monkeypatch, caplog):
    import logging

    # The bound is on the backlog's rows in the range, whatever they are: with a fast path
    # deciding nothing beside other work, every age stands.
    from trusted_router import storage_gcp_async_admission as adapter
    db = wait_rows(fake_store, (30, 200, WAITING), (3600, 0, None), (7200, 0, None), frozen=monkeypatch)
    monkeypatch.setattr(adapter, 'LEASED_WAIT_ROW_LIMIT', 2)
    reads = read_spy(monkeypatch)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert WAIT_READ not in [sql for sql, _ in reads] and value['p50_age_seconds'] >= 3600
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=3']


def test_leased_wait_not_read_from_a_truncated_backlog(fake_store, monkeypatch, caplog):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter
    db = wait_rows(fake_store, (90, 200, WAITING), (30, 200, WAITING), frozen=monkeypatch)
    reads = read_spy(monkeypatch)
    monkeypatch.setattr(adapter, 'HEALTH_ROW_LIMIT', 2)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)  # exactly at the bound and complete: read
    assert WAIT_READ in [sql for sql, _ in reads] and value['complete'] is True and value['p95_age_seconds'] == 0
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []
    reads.clear()
    caplog.clear()
    monkeypatch.setattr(adapter, 'HEALTH_ROW_LIMIT', 1)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)  # the covering read is truncated: its count of the range proves nothing
    assert [sql for sql, _ in reads] == [BACKLOG_READ] and value['complete'] is False
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=2']


def test_leased_wait_read_failure_publishes_the_ages_as_counted(fake_store, monkeypatch, caplog):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter
    db = wait_rows(fake_store, (30, 200, WAITING), frozen=monkeypatch)
    original = _FakeSnapshot.execute_sql
    def failing(self, sql, **kwargs):
        if sql.startswith(WAIT_READ):
            raise RuntimeError('leased wait read failed')
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', failing)
    monkeypatch.setattr(adapter, '_read_failure_logs', {})
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['p95_age_seconds'] >= 30 and read_health(db) == value  # a record still goes out
    assert [r.getMessage().split(' elapsed_ms=')[0] for r in caplog.records] == [
        'async admission read failed operation=drain_leased_wait reason=other']


def test_leased_wait_read_only_when_the_gate_is_closed_without_it(fake_store, monkeypatch):
    from trusted_router import storage_gcp_async_admission as adapter
    # A young row and a row in its inline grace: the gate is open, nothing more is read.
    db = wait_rows(fake_store, (2, 0, None), (30, 30, None, 'pending', None), frozen=monkeypatch)
    reads = read_spy(monkeypatch)
    assert publish_health(db)['p95_age_seconds'] == pytest.approx(2)
    assert [sql for sql, _ in reads] == [BACKLOG_READ, GRACE_READ]
    reads.clear()
    # The young row is parked for the fast path and ages: now the gate would close.
    now = dt.datetime.fromtimestamp(time.time(), dt.UTC)  # the frozen clock
    db.settle_outbox[('fast-0', 'settle')].update(
        created_at=(now - dt.timedelta(seconds=40)).isoformat(), last_error=WAITING,
        next_attempt_at=(now + dt.timedelta(seconds=20)).isoformat())
    value = publish_health(db)
    assert [sql for sql, _ in reads] == [BACKLOG_READ, GRACE_READ, WAIT_READ]
    params = reads[2][1]
    since, until = (dt.datetime.fromisoformat(params[k].replace('Z', '+00:00')).timestamp()
                    for k in ('since', 'until'))
    span = adapter.LEASED_WAIT_MAX_AGE_SECONDS + adapter.LEASED_WAIT_PARK_SECONDS + 1
    assert (since, until) == pytest.approx((value['observed_at'] - span, value['observed_at'] - 5), abs=1e-3)
    assert params['note'] == WAITING and params['limit'] == adapter.LEASED_WAIT_ROW_LIMIT
    assert value['p95_age_seconds'] == 0 and value['oldest_unresolved_age_seconds'] == pytest.approx(40)


def test_leased_wait_bound_counts_creation_ages_in_the_range_only(fake_store, monkeypatch):
    from trusted_router import storage_gcp_async_admission as adapter
    monkeypatch.setattr(adapter, 'LEASED_WAIT_ROW_LIMIT', 1)
    # Rows younger than the limit are outside the range and do not count toward the bound:
    # one parked row and two young ones are read, and the parked row is left out.
    db = wait_rows(fake_store, (30, 200, WAITING), (1, 0, None), (2, 0, None), frozen=monkeypatch)
    reads = read_spy(monkeypatch)
    value = publish_health(db)
    assert WAIT_READ in [sql for sql, _ in reads] and value['p95_age_seconds'] == pytest.approx(2)
    # A row in its inline grace is in the range by its creation age, though it counts as zero:
    # with the parked row that is two, over the bound of one, so every age stands.
    db.settle_outbox[('fast-1', 'settle')].update(
        created_at=(dt.datetime.fromtimestamp(time.time(), dt.UTC) - dt.timedelta(seconds=20)).isoformat(),
        async_version=None,
        next_attempt_at=(dt.datetime.fromtimestamp(time.time(), dt.UTC) + dt.timedelta(seconds=40)).isoformat())
    reads.clear()
    value = publish_health(db)
    assert WAIT_READ not in [sql for sql, _ in reads] and value['p95_age_seconds'] == pytest.approx(30)


def test_leased_wait_reads_what_the_drain_parks(fake_store, monkeypatch):
    """The note and the bounds are the drain's own, and a row parked by the real park is found."""
    from trusted_router import storage_gcp_async_admission as adapter
    from trusted_router.services import settle_outbox_apply
    assert adapter.LEASED_WAIT_NOTE == drain._LEASED_UNDECIDED_PARK_NOTE == WAITING
    assert adapter.LEASED_WAIT_MAX_AGE_SECONDS == settle_outbox_apply._LEASED_UNDECIDED_MAX_AGE_SECONDS
    assert adapter.LEASED_WAIT_PARK_SECONDS == drain._LEASED_UNDECIDED_PARK_SECONDS
    store, db = fake_store
    now, wall = _freeze_health_wall(monkeypatch, dt.datetime(2026, 10, 6, 1, 0, 0, tzinfo=dt.UTC))
    box = seed(store, 1)
    row = db.settle_outbox[('fast-0', 'settle')]
    row['created_at'] = (dt.datetime.fromtimestamp(wall, dt.UTC) - dt.timedelta(seconds=3600)).isoformat()
    assert publish_health(db)['p95_age_seconds'] >= 3600
    assert box.park('fast-0', 'settle', lease_owner=None,
                    retry_after_seconds=drain._LEASED_UNDECIDED_PARK_SECONDS, note=drain._LEASED_UNDECIDED_PARK_NOTE)
    value = publish_health(db)
    assert value['p95_age_seconds'] == 0 and value['oldest_unresolved_age_seconds'] >= 3600
    assert decode_health(read_health(db), now=time.monotonic(), wall=time.time()) is not None
    # Parked again for another reason, its age stands.
    assert box.park('fast-0', 'settle', lease_owner=None, retry_after_seconds=300)
    assert publish_health(db)['p95_age_seconds'] >= 3600


def test_admission_read_emits_no_workspace_diagnostic(monkeypatch, caplog):
    import logging
    from contextlib import nullcontext

    from trusted_router.storage_gcp_async_admission import read_admission
    db = SimpleNamespace(snapshot=lambda: nullcontext(SimpleNamespace(execute_sql=lambda *a, **kw: [[1, 42, 2]])))
    # Only this thread's lines from here on: the read runs here, and a line
    # another test's leftover thread writes is not its diagnostic.
    # DEBUG on trusted_router too: its own level would drop a debug line
    # before the root's handlers see it.
    with (family_logs(caplog.handler), caplog.at_level(logging.DEBUG),
          caplog.at_level(logging.DEBUG, logger='trusted_router')):
        caplog.clear()
        assert read_admission(db, 'private-workspace-id') == Admission(42, 2)
        assert caplog.records == []


@pytest.mark.parametrize('status', ['pending', 'dead'])
def test_null_created_at_is_visible_and_unhealthy(fake_store, monkeypatch, status):
    store, db = fake_store
    now, wall = _freeze_health_wall(monkeypatch)
    seed(store, 1)
    row = db.settle_outbox[('fast-0', 'settle')]
    row.update(created_at=None, status=status)
    value = publish_health(db)
    assert value['sample_count'] == value['backlog_count'] == 1
    assert value['frozen_micro'] == 777777
    assert value['dead_count'] == (status == 'dead')
    assert value['oldest_unresolved_age_seconds'] >= value['observed_at']
    assert value['complete'] is False
    assert decode_health(read_health(db), now=now, wall=wall) is None


def test_inserted_done_has_no_unresolved_index_entry(fake_store, monkeypatch):
    store, db = fake_store
    now, wall = _freeze_health_wall(monkeypatch)
    from trusted_router.storage_gcp_settle_outbox import intent_insert_statements
    box = _outbox(store)
    statements = intent_insert_statements(box._pt, _row(_bare_authorization('inline-done')),
        now=dt.datetime.fromtimestamp(wall, dt.UTC).isoformat(), next_attempt_at=None, resolved=True)
    def insert(transaction):
        for sql, params, types in statements:
            transaction.execute_update(sql, params=params, param_types=types)
    db.run_in_transaction(insert)
    assert db.settle_outbox[('inline-done', 'settle')]['status'] == 'done'
    sql, params, types = unresolved_statement()
    with db.snapshot() as snapshot:
        assert list(snapshot.execute_sql(sql, params=params, param_types=types)) == []
    value = publish_health(db)
    assert value['backlog_count'] == value['sample_count'] == value['frozen_micro'] == 0
    assert decode_health(value, now=time.monotonic(), wall=time.time()) is not None


def _observed_pass(drain_pass, errors, state_lock):
    def run(*args, **kwargs):
        try:
            return drain_pass(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - asserted on the test thread
            with state_lock:
                errors.append(exc)
            raise
    return run


def _watched_pool_factory(waits, errors, state_lock):
    class _WatchedPool(ThreadPoolExecutor):
        def submit(self, fn, *args, **kwargs):
            def run():
                with waits.watch_current():
                    try:
                        return fn(*args, **kwargs)
                    except BaseException as exc:  # noqa: BLE001 - asserted on the test thread
                        with state_lock:
                            errors.append(exc)
                        raise
            return super().submit(run)
    return _WatchedPool


@pytest.mark.parametrize('concurrency', [1, 4])
def test_shutdown_after_claim_leaves_row_leased(fake_store, monkeypatch, concurrency):
    store, db = fake_store
    clock = _freeze_worker_time(monkeypatch)
    seed(store, 16)
    # Ensure the first slot has work; the other 15 records must remain byte-identical.
    for i, row in enumerate(db.settle_outbox.values()):
        row['queue_shard'] = i
    before = {key: dict(row) for key, row in db.settle_outbox.items()}
    stop = threading.Event()
    original = SpannerSettleOutbox.claim_candidates
    original_slot = worker._apply_slot
    state_lock = threading.Lock()
    claim_attempts, claims, applies, errors = [], [], [], []
    with record_waits(clock=clock) as waits, pytest.MonkeyPatch.context() as mp:
        def slot(outbox, shard, lease, deadline, event, workspace_slots=1, surface=''):
            try:
                # Hold other slots at their entry until the first claim sets stop.
                if shard != 0:
                    with waits.unwatched():
                        if not stop.wait(GUARD):
                            with state_lock:
                                errors.append(f'shard {shard} timed out waiting for stop')
                            return 0, '', 0
                return original_slot(outbox, shard, lease, deadline, event, workspace_slots, surface)
            finally:
                if shard == 0:
                    stop.set()
        def claim(self, candidates, **kw):
            with state_lock:
                claim_attempts.append((stop.is_set(), [c.authorization_id for c in candidates]))
            result = original(self, candidates, **kw)
            with state_lock:
                claims.extend(result)
            stop.set()
            return result
        def record_apply(row):
            with state_lock:
                applies.append(row)
            return ApplyOutcome.SETTLED_NOW
        mp.setattr(worker, 'ThreadPoolExecutor', _watched_pool_factory(waits, errors, state_lock))
        mp.setattr(worker, '_apply_slot', slot)
        mp.setattr(SpannerSettleOutbox, 'claim_candidates', claim)
        mp.setattr(drain, 'apply_frozen_settle', record_apply)
        mp.setattr(worker, 'claim_health_publish', lambda *args: False)
        # run_worker logs and carries on after a failed pass; the whole pass,
        # not only its slots, must end without one.
        mp.setattr(worker, 'drain_pass', _observed_pass(worker.drain_pass, errors, state_lock))
        worker.run_worker(settings(settle_outbox_worker_concurrency=concurrency), stop)
    assert errors == []
    assert waits.waits == []
    assert sum(waits.waits) == 0
    assert stop.is_set()
    assert claim_attempts == [(False, ['fast-0'])]
    assert len(claims) == 1 and applies == []
    record = db.settle_outbox[('fast-0', 'settle')]
    assert record['status'] == 'pending'
    assert record['leased_until'] == claims[0].leased_until
    assert record['lease_owner'] == claims[0].lease_owner
    assert {key: row for key, row in db.settle_outbox.items() if key != ('fast-0', 'settle')} == {
        key: row for key, row in before.items() if key != ('fast-0', 'settle')}


# Exercise the direct decoder AND the durable reader/cache boundary.
_BAD_HEALTH = [
    ('incomplete', {'complete': False}),
    ('stale-heartbeat', {'worker_heartbeat': 94.}),
    ('observed-after-heartbeat', {'worker_heartbeat': 99.}),
    ('over-p95', {'p95_age_seconds': 5.0001, 'oldest_unresolved_age_seconds': 6.}),
    ('empty-with-money', {'backlog_count': 0, 'sample_count': 0}),
    ('count-mismatch', {'sample_count': 0}),
    ('dead-over-backlog', {'dead_count': 2}),
    ('percentile-order', {'p50_age_seconds': 1.5}),
    ('oldest-order', {'oldest_unresolved_age_seconds': .9}),
    ('wrong-authority', {'authority': 'remote'}),
    ('extra-key', {'extra': 0}),
    ('huge-json', {'authority': 'x' * 5000}),
    ('huge-integer-json', {'frozen_micro': 10 ** 4100}),
    ('wrong-version', {'v': 2}),
    ('bool-version', {'v': True}),
    ('wrong-complete', {'complete': 1}),
]
for _field in ('sample_count', 'backlog_count', 'dead_count', 'frozen_micro'):
    for _label, _bad in [('negative', -1), ('bool', True), ('float', 1.), ('string', '1'), ('null', None)]:
        _BAD_HEALTH.append((f'{_field}-{_label}', {_field: _bad}))
for _field in ('observed_at', 'worker_heartbeat', 'p50_age_seconds', 'p95_age_seconds',
               'oldest_unresolved_age_seconds'):
    for _label, _bad in [('negative', -1.), ('nan', float('nan')), ('inf', float('inf')),
                         ('negative-inf', float('-inf')), ('bool', True), ('string', '1'), ('null', None)]:
        _BAD_HEALTH.append((f'{_field}-{_label}', {_field: _bad}))


@pytest.mark.parametrize('case,overrides', _BAD_HEALTH, ids=[case for case, _ in _BAD_HEALTH])
def test_adversarial_health_is_ineligible(fake_store, case, overrides):
    db = fake_store[1]
    publish_health(db)
    value = healthy(**overrides)
    db.rows[(HEALTH_KIND, HEALTH_ID)].body = json.dumps(value)
    assert decode_health(value, now=40., wall=100.) is None
    assert decode_health(read_health(db), now=40., wall=100.) is None
    cache = AdmissionCache(lambda ws: Admission(0, 2), clock=lambda: 40.,
                           wall_clock=lambda: 100., health_read=lambda: read_health(db))
    assert not cache.eligible('ws', 0)


@pytest.mark.parametrize('field', list(healthy()))
def test_every_health_field_is_required(fake_store, field):
    db = fake_store[1]
    publish_health(db)
    value = healthy()
    del value[field]
    db.rows[(HEALTH_KIND, HEALTH_ID)].body = json.dumps(value)
    assert read_health(db) is None
    assert decode_health(value, now=40., wall=100.) is None


@pytest.mark.parametrize('case', ['wrong-kind', 'wrong-id', 'missing', 'huge-json', 'broken-json', 'duplicate-key'])
def test_health_wire_evidence_fails_closed(fake_store, case):
    db = fake_store[1]
    publish_health(db)
    row = db.rows.pop((HEALTH_KIND, HEALTH_ID))
    if case == 'wrong-kind':
        db.rows[('wrong-kind', HEALTH_ID)] = row
    elif case == 'wrong-id':
        db.rows[(HEALTH_KIND, 'wrong-id')] = row
    elif case != 'missing':
        row.body = {'huge-json': ' ' * 5000 + json.dumps(healthy()), 'broken-json': '{',
                    'duplicate-key': json.dumps(healthy())[:-1] + ', "v": 1}'}[case]
        db.rows[(HEALTH_KIND, HEALTH_ID)] = row
    assert read_health(db) is None
    assert decode_health(read_health(db), now=40., wall=100.) is None


@pytest.mark.parametrize('column,bad', [('status', 'done'), ('status', None), ('actual_cost_micro', True),
    ('actual_cost_micro', -1), ('actual_cost_micro', float('nan')), ('created_at', None),
    ('created_at', 'bad'), ('created_at', '2999-01-01T00:00:00Z')])
def test_publisher_rejects_invalid_observation(fake_store, monkeypatch, column, bad):
    record = dict(created_at=dt.datetime.now(dt.UTC), actual_cost_micro=7, status='pending')
    record[column] = bad
    original = _FakeSnapshot.execute_sql
    def query(self, sql, **kwargs):
        if 'FORCE_INDEX=tr_settle_outbox_unresolved' in sql:
            return [[record[k] for k in ('created_at', 'actual_cost_micro', 'status')]]
        return original(self, sql, **kwargs)
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', query)
    now, wall = _freeze_health_wall(monkeypatch)
    value = publish_health(fake_store[1])
    assert value['complete'] is False
    assert decode_health(value, now=now, wall=wall) is None


@pytest.mark.parametrize('overrides', [dict(authority='remote'), dict(extra=0), dict(dead_count=2),
    dict(p50_age_seconds=3.), dict(complete=1), dict(sample_count=0), dict(frozen_micro=-1), dict(v=True)])
def test_publisher_validates_previous_health(fake_store, monkeypatch, overrides):
    db = fake_store[1]
    publish_health(db)
    # Malformed future records must not pin publication via their timestamps.
    previous = healthy(observed_at=1001., worker_heartbeat=1001., **overrides)
    db.rows[(HEALTH_KIND, HEALTH_ID)].body = json.dumps(previous)
    monkeypatch.setattr(time, 'time', lambda: 1000.)
    value = publish_health(db)
    assert read_health(db) == value


def test_shutdown_finishes_all_four_inflight_applies(fake_store, monkeypatch):
    store, db = fake_store
    clock = _freeze_worker_time(monkeypatch)
    seed(store, 16)
    for i, row in enumerate(db.settle_outbox.values()):
        row['queue_shard'] = i
    stop = threading.Event()
    first_cycle_done = threading.Event()
    ready = threading.Barrier(4, action=first_cycle_done.set)
    state_lock = threading.Lock()
    seen_applied, applied, errors = set(), [], []
    with record_waits(clock=clock) as waits, pytest.MonkeyPatch.context() as mp:
        def apply(row):
            try:
                with state_lock:
                    applied.append(row.authorization_id)
                    first = row.authorization_id not in seen_applied
                    if first:
                        seen_applied.add(row.authorization_id)
                if first and not first_cycle_done.is_set():
                    with waits.unwatched():
                        ready.wait(timeout=GUARD)
                stop.set()
                return ApplyOutcome.SETTLED_NOW
            except BaseException:
                ready.abort()
                stop.set()
                raise
        mp.setattr(worker, 'ThreadPoolExecutor', _watched_pool_factory(waits, errors, state_lock))
        mp.setattr(drain, 'apply_frozen_settle', apply)
        mp.setattr(worker, 'claim_health_publish', lambda *args: False)
        mp.setattr(worker, 'drain_pass', _observed_pass(worker.drain_pass, errors, state_lock))
        worker.run_worker(settings(settle_outbox_worker_concurrency=4), stop)
    assert errors == []
    assert waits.waits == []
    assert sum(waits.waits) == 0
    assert Counter(applied) == Counter(f'fast-{i}' for i in range(4))
    assert sum(row['status'] == 'done' for row in db.settle_outbox.values()) == 4
    assert all(row['lease_owner'] is None for row in list(db.settle_outbox.values())[4:])


def _age_metric_messages(caplog, metric):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == 'trusted_router.storage_gcp_async_admission'
        and getattr(record, 'metric', None) == metric
    ]


def test_unresolved_age_emits_stateless_overdue_line_per_committed_publication(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = wait_rows(fake_store, (61, 60, PARKED), frozen=monkeypatch)

    with caplog.at_level(logging.WARNING):
        publish_health(db)
        publish_health(db)

    overdue = _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC)
    assert overdue == [
        f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=61 backlog=1',
        f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=61 backlog=1',
    ]
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []
    assert all('fast-0' not in msg and 'ws-' not in msg for msg in overdue)

    caplog.clear()
    db.settle_outbox[('fast-0', 'settle')]['status'] = 'done'
    with caplog.at_level(logging.WARNING):
        publish_health(db)
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


def test_unresolved_age_threshold_boundary_strictly_above_60s(fake_store, monkeypatch, caplog):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = wait_rows(fake_store, (60.0, 60, PARKED), frozen=monkeypatch)

    with caplog.at_level(logging.WARNING):
        publish_health(db)
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []

    now = dt.datetime.fromtimestamp(time.time(), dt.UTC)
    db.settle_outbox[('fast-0', 'settle')]['created_at'] = (now - dt.timedelta(seconds=60.1)).isoformat()
    with caplog.at_level(logging.WARNING):
        publish_health(db)
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == [
        f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=60 backlog=1'
    ]


@pytest.mark.parametrize('fresh_rows', [0, 19])
def test_unresolved_age_excludes_legitimate_leased_wait(fake_store, monkeypatch, caplog, fresh_rows):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    specs = [(3600, 200, WAITING), *[(1, 0, None)] * fresh_rows]
    db = wait_rows(fake_store, *specs, frozen=monkeypatch)

    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['p95_age_seconds'] <= 5
    assert value['oldest_unresolved_age_seconds'] >= 3600
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    if fresh_rows == 0:
        assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []
    else:
        # With p95 <= 5, admission skips the leased-wait read and the alert makes no read of its own.
        assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
            f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog={1 + fresh_rows}'
        ]

    # Switching that same old row from leased wait to typed-unavailable parking emits overdue when
    # admission checked leased waits (fresh_rows == 0), and stays inconclusive when fresh_rows == 19
    # keeps p95 <= 5 until the row crosses the 11,101 s leased-wait span.
    caplog.clear()
    db.settle_outbox[('fast-0', 'settle')]['last_error'] = PARKED
    with caplog.at_level(logging.WARNING):
        value_after = publish_health(db)
    assert (value_after['p95_age_seconds'] <= 5) is (fresh_rows == 19)
    if fresh_rows == 0:
        assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == [
            f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=3600 backlog=1'
        ]
        assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []
    else:
        assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
        assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
            f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog={1 + fresh_rows}'
        ]
        caplog.clear()
        now = dt.datetime.fromtimestamp(time.time(), dt.UTC)
        db.settle_outbox[('fast-0', 'settle')]['created_at'] = (
            now - dt.timedelta(seconds=11_102)
        ).isoformat()
        with caplog.at_level(logging.WARNING):
            value_past_span = publish_health(db)
        assert value_past_span['p95_age_seconds'] <= 5
        assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == [
            f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=11102 backlog={1 + fresh_rows}'
        ]
        assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


def test_unresolved_age_excludes_inline_grace_row_past_60s_creation(fake_store, monkeypatch, caplog):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = grace_rows(fake_store, (62, 60, 0, None, 'pending'), frozen=monkeypatch)

    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['oldest_unresolved_age_seconds'] >= 62
    assert value['p95_age_seconds'] <= 5
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []

    # Leaving inline grace (parked) makes the same 62 s row emit overdue.
    db.settle_outbox[('fast-0', 'settle')]['last_error'] = PARKED
    with caplog.at_level(logging.WARNING):
        publish_health(db)
    overdue = _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC)
    assert len(overdue) == 1
    assert overdue[0].startswith(f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=62 backlog=1')


@pytest.mark.parametrize(
    'case',
    ['refund_parked', 'refund_parked_75s_inconclusive', 'null_created_at', 'epoch_created_at', 'future_created_at'],
)
def test_unresolved_age_covers_refund_and_marks_unusable_timestamps_inconclusive(
    fake_store, monkeypatch, caplog, case
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    age = 125 if case == 'refund_parked' else 75
    db = wait_rows(fake_store, (age, 60, PARKED), frozen=monkeypatch)
    if case in ('refund_parked', 'refund_parked_75s_inconclusive'):
        row = db.settle_outbox.pop(('fast-0', 'settle'))
        row['intent_kind'] = 'refund'
        db.settle_outbox[('fast-0', 'refund')] = row
    elif case == 'null_created_at':
        db.settle_outbox[('fast-0', 'settle')]['created_at'] = None
    elif case == 'epoch_created_at':
        db.settle_outbox[('fast-0', 'settle')]['created_at'] = '1970-01-01T00:00:00Z'
    else:
        future = dt.datetime.fromtimestamp(time.time() + 120, dt.UTC).isoformat()
        db.settle_outbox[('fast-0', 'settle')]['created_at'] = future

    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    overdue = _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC)
    inconclusive = _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC)
    if case == 'refund_parked':
        assert value['complete'] is True
        assert overdue == [f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=125 backlog=1']
        assert inconclusive == []
    elif case == 'refund_parked_75s_inconclusive':
        assert value['complete'] is True
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=1']
    else:
        assert value['complete'] is False
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=1']


def test_unresolved_age_unknown_pending_timestamp_with_known_p95_is_inconclusive(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    specs = [(75, 60, PARKED), *[(1, 0, None)] * 20]
    db = wait_rows(fake_store, *specs, frozen=monkeypatch)
    db.settle_outbox[('fast-0', 'settle')]['created_at'] = None

    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['complete'] is False
    assert value['p95_age_seconds'] == pytest.approx(1.0)
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=21'
    ]


def test_unresolved_age_dead_rows_stay_in_health_and_do_not_emit_alert_counters(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = wait_rows(fake_store, (900, None, 'exhausted', 'dead'), frozen=monkeypatch)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['dead_count'] == 1
    assert value['backlog_count'] == 1
    assert value['oldest_unresolved_age_seconds'] == pytest.approx(900.0)
    assert value['p95_age_seconds'] == pytest.approx(900.0)
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


def test_unresolved_age_ignores_stale_unpublished_observation(fake_store, monkeypatch, caplog):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = wait_rows(fake_store, (75, 60, PARKED), frozen=monkeypatch)
    publish_health(db)
    caplog.clear()
    future = healthy(observed_at=time.time() + 100.0, worker_heartbeat=time.time() + 100.0)
    db.rows[(HEALTH_KIND, HEALTH_ID)].body = json.dumps(future)

    with caplog.at_level(logging.WARNING):
        publish_health(db)
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


@pytest.mark.parametrize('delay_ms', [1, 10, 50])
def test_unresolved_age_row_arriving_during_snapshot_read_emits_no_alert_or_inconclusive(
    fake_store, monkeypatch, caplog, delay_ms
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    store, db = fake_store
    box = _outbox(store)
    base = 1_791_244_801.0
    clock = [base]
    monkeypatch.setitem(_SCOPED_WALL, threading.current_thread(), lambda: clock[0])

    orig_snapshot = db.snapshot

    def snapshot_after_enqueue(*args, **kwargs):
        clock[0] = base + delay_ms / 1000.0
        created = dt.datetime.fromtimestamp(clock[0], dt.UTC)
        box.enqueue(_row(_bare_authorization('arriving-0')))
        db.settle_outbox[('arriving-0', 'settle')].update(
            created_at=created.isoformat().replace('+00:00', 'Z'),
            next_attempt_at=(created + dt.timedelta(seconds=60)).isoformat().replace('+00:00', 'Z'),
            async_version=None,
            attempts=0,
            last_error=None,
            status='pending',
        )
        return orig_snapshot(*args, **kwargs)

    monkeypatch.setattr(db, 'snapshot', snapshot_after_enqueue)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)

    # Conservative admission still marks a creation after observed incomplete.
    assert value['complete'] is False
    assert value['backlog_count'] == 1
    assert value['worker_heartbeat'] >= base + delay_ms / 1000.0
    assert decode_health(value, now=1000.375, wall=clock[0]) is None
    # For alerting, an arrival during the read is age zero: neither overdue nor inconclusive.
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


def test_unresolved_age_row_within_snapshot_read_timestamp_emits_no_alert(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    store, db = fake_store
    base = 1_791_244_801.0
    monkeypatch.setattr(time, 'time', lambda: base)
    box = _outbox(store)
    box.enqueue(_row(_bare_authorization('snap-0')))
    created = dt.datetime.fromtimestamp(base + 0.050, dt.UTC)
    db.settle_outbox[('snap-0', 'settle')].update(
        created_at=created.isoformat().replace('+00:00', 'Z'),
        next_attempt_at=(created + dt.timedelta(seconds=60)).isoformat().replace('+00:00', 'Z'),
        async_version=None,
        attempts=0,
        last_error=None,
        status='pending',
    )
    orig_exec = _FakeSnapshot.execute_sql

    def exec_with_read_ts(self, *args, **kwargs):
        result = orig_exec(self, *args, **kwargs)
        self._transaction_read_timestamp = dt.datetime.fromtimestamp(base + 0.060, dt.UTC)
        return result

    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', exec_with_read_ts)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)

    assert value['complete'] is False
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


@pytest.mark.parametrize(
    ('age_us', 'expected_kind', 'expected_seconds'),
    [
        (62_000_000, 'none', None),
        (66_000_000, 'none', None),
        (66_000_001, 'inconclusive', None),
        (66_100_000, 'inconclusive', None),
        (75_000_000, 'inconclusive', None),
        (120_000_000, 'inconclusive', None),
        (120_100_000, 'inconclusive', None),
        (121_000_000, 'inconclusive', None),
        (121_000_001, 'overdue', 121),
        (121_100_000, 'overdue', 121),
        (122_000_000, 'overdue', 122),
    ],
)
def test_unresolved_age_inline_grace_uses_admission_evidence_only_and_flags_past_121s(
    fake_store, monkeypatch, caplog, age_us, expected_kind, expected_seconds
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    assert not hasattr(adapter, 'ALERT_GRACE_ROW_LIMIT')
    assert not hasattr(adapter, 'ALERT_LEASED_WAIT_ROW_LIMIT')

    store, db = fake_store
    now = dt.datetime.fromtimestamp(1_791_244_801, dt.UTC)
    monkeypatch.setattr(time, 'time', now.timestamp)
    seed(store, 1)
    created = now - dt.timedelta(microseconds=age_us)
    db.settle_outbox[('fast-0', 'settle')].update(
        created_at=created.isoformat().replace('+00:00', 'Z'),
        next_attempt_at=(created + dt.timedelta(seconds=60)).isoformat().replace('+00:00', 'Z'),
        attempts=0,
        async_version=None,
        last_error=None,
        status='pending',
    )

    creation_age = age_us / 1_000_000
    raw_age = now.timestamp() - created.timestamp()
    with db.snapshot(multi_use=True) as snapshot:
        adm_counted, grace_evidence = adapter._admission_ages_from_due(snapshot, now.timestamp(), [raw_age])
        assert adapter._ages_from_due(snapshot, now.timestamp(), [raw_age]) == adm_counted
        assert grace_evidence.state == ('ok' if age_us <= 66_000_000 else 'empty')
        wait_evidence = adapter._LookupEvidence('not_checked')
        if adapter._percentile(sorted(adm_counted), .95) > adapter.HEALTH_P95_LIMIT_SECONDS:
            adm_counted, wait_evidence = adapter._admission_ages_past_leased_waits(
                snapshot, now.timestamp(), [raw_age], adm_counted,
            )
    alert_oldest, inc = adapter._classify_unresolved_age_for_alert(
        observed=now.timestamp(),
        read_ts_ns=None,
        read_after=now.timestamp(),
        rows=[[created.isoformat().replace('+00:00', 'Z'), 1, 'pending']],
        grace_evidence=grace_evidence,
        wait_evidence=wait_evidence,
    )
    if expected_kind == 'none':
        assert alert_oldest is None and inc is False
    elif expected_kind == 'inconclusive':
        assert alert_oldest is None and inc is True
    else:
        assert alert_oldest == pytest.approx(creation_age) and inc is False

    expected_adm = (creation_age - 60.0) if age_us <= 66_000_000 else creation_age
    assert adm_counted == [pytest.approx(expected_adm)]

    reads = read_spy(monkeypatch)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['complete'] is True
    assert value['p95_age_seconds'] == pytest.approx(expected_adm)
    assert value['oldest_unresolved_age_seconds'] == pytest.approx(creation_age)
    # No alert-only grace read above 66 s.
    if age_us > 66_000_000:
        assert [sql for sql, _ in reads] == [BACKLOG_READ, WAIT_READ]
    overdue = _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC)
    inconclusive = _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC)
    if expected_kind == 'overdue':
        assert overdue == [f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds={expected_seconds} backlog=1']
        assert inconclusive == []
    elif expected_kind == 'inconclusive':
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=1']
    else:
        assert overdue == []
        assert inconclusive == []


def test_unresolved_age_grace_failure_or_cap_marks_unverified_rows_inconclusive_not_overdue(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    store, db = fake_store
    now = dt.datetime.fromtimestamp(1_791_244_801, dt.UTC)
    monkeypatch.setattr(time, 'time', now.timestamp)
    seed(store, 2)
    for idx, age in enumerate((62.0, 63.0)):
        created = now - dt.timedelta(seconds=age)
        db.settle_outbox[(f'fast-{idx}', 'settle')].update(
            created_at=created.isoformat(),
            next_attempt_at=(created + dt.timedelta(seconds=60)).isoformat(),
            attempts=0,
            async_version=None,
            last_error=None,
            status='pending',
        )

    # Admission grace cap exceeded: no grace read, marks publication inconclusive (not overdue).
    monkeypatch.setattr(adapter, 'GRACE_ROW_LIMIT', 1)
    with caplog.at_level(logging.WARNING):
        value_capped = publish_health(db)
    assert value_capped['p95_age_seconds'] >= 63.0
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=2'
    ]

    # Admission grace read fails: admission keeps creation ages, alert marks publication inconclusive.
    caplog.clear()
    monkeypatch.setattr(adapter, 'GRACE_ROW_LIMIT', 100)
    monkeypatch.setattr(adapter, '_read_failure_logs', {})
    orig_exec = _FakeSnapshot.execute_sql

    def fail_grace(self, sql, **kwargs):
        if sql.startswith(GRACE_READ):
            raise RuntimeError('grace lookup unavailable')
        return orig_exec(self, sql, **kwargs)

    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', fail_grace)
    with caplog.at_level(logging.WARNING):
        value_failed = publish_health(db)
    assert value_failed['p95_age_seconds'] >= 63.0
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=2'
    ]

    # A 75-s row is outside admission's grace lookup: zero grace reads, inconclusive (not overdue).
    caplog.clear()
    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', orig_exec)
    reads = read_spy(monkeypatch)
    for idx, age in enumerate((75.0, 76.0)):
        created = now - dt.timedelta(seconds=age)
        db.settle_outbox[(f'fast-{idx}', 'settle')].update(
            created_at=created.isoformat(),
            next_attempt_at=(created + dt.timedelta(seconds=60)).isoformat(),
        )
    with caplog.at_level(logging.WARNING):
        value_75 = publish_health(db)
    assert value_75['p95_age_seconds'] >= 76.0
    assert GRACE_READ not in [sql for sql, _ in reads]
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=2'
    ]


@pytest.mark.parametrize(
    ('specs', 'fail_which', 'expected_kind', 'expected_seconds', 'expected_p95'),
    [
        # Reviewer should-fix 1 table: grace read fails while leased-wait read succeeds.
        ([(75, 10, WAITING), (30, 10, None, 'pending', None)], 'grace', 'none', None, 30.0),
        ([(75, 10, WAITING)], 'grace', 'none', None, 0.0),
        ([(75, -61, WAITING), (30, 10, None, 'pending', None)], 'grace', 'overdue', 61, 61.0),
        ([(75, -61, WAITING)], 'grace', 'overdue', 61, 61.0),
        ([(62, 10, WAITING)], 'grace', 'none', None, 0.0),
        ([(62, -61, WAITING)], 'grace', 'overdue', 61, 61.0),
        # Capped grace read likewise preserves independently verified leased-wait evidence.
        ([(62, 10, WAITING), (62, 10, WAITING)], 'cap_grace', 'none', None, 0.0),
        ([(62, -61, WAITING), (62, 10, WAITING)], 'cap_grace', 'overdue', 61, 61.0),
        # Equal creation timestamp multiplicity: verified leased waits consume only their own share.
        ([(62, 10, WAITING), (62, 10, WAITING)], 'grace', 'none', None, 0.0),
        ([(62, 10, WAITING), (62, -2, None, 'pending', None)], 'grace', 'inconclusive', None, 62.0),
        ([(62, 10, WAITING), (62, -61, WAITING), (62, -2, None, 'pending', None)], 'grace', 'overdue', 61, 62.0),
        ([(75, 10, WAITING), (75, -61, WAITING), (75, -15, None, 'pending', None)], 'grace', 'overdue', 61, 75.0),
        ([(75, 10, WAITING), (75, -15, None, 'pending', None)], 'grace', 'inconclusive', None, 75.0),
        # Dead row at the same timestamp does not interfere with pending multiplicity.
        ([(62, 10, WAITING), (62, 10, WAITING), (62, None, 'exhausted', 'dead')], 'grace', 'none', None, 62.0),
        # Row past 121 s is unaffected by a failed grace read when leased-wait succeeds.
        ([(125, 0, PARKED), (30, 10, None, 'pending', None)], 'grace', 'overdue', 125, 125.0),
        # Reverse: successful grace read is preserved when leased-wait read fails.
        ([(62, -2, None, 'pending', None)], 'wait', 'none', None, 2.0),
        ([(62, -2, None, 'pending', None), (62, 10, WAITING)], 'wait', 'inconclusive', None, 62.0),
        # Inline grace row with only 1 s grace (61 s overdue) is confirmed even if wait fails.
        ([(62, -61, None, 'pending', None)], 'wait', 'overdue', 61, 61.0),
        # Leased-wait row with invalid park (NULL next_attempt_at) is not an inline grace row;
        # even when grace fails, its creation age stands as overdue.
        ([(75, None, WAITING)], 'grace', 'overdue', 75, 75.0),
        # Both lookups succeed with equal-age mix: one grace, one healthy wait, one parked.
        ([(62, -2, None, 'pending', None), (62, 10, WAITING)], 'none', 'none', None, 2.0),
        ([(62, -2, None, 'pending', None), (62, 10, WAITING), (62, 0, PARKED)], 'none', 'overdue', 62, 62.0),
    ],
)
def test_unresolved_age_reconciles_grace_and_leased_wait_independently(
    fake_store, monkeypatch, caplog, specs, fail_which, expected_kind, expected_seconds, expected_p95
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    base = 1_791_244_801.0
    now = dt.datetime.fromtimestamp(base, dt.UTC)
    monkeypatch.setattr(time, 'time', lambda: base)
    store, db = fake_store
    box = _outbox(store)
    for idx, spec in enumerate(specs):
        age, due_in, note, *rest = spec
        status = rest[0] if rest else 'pending'
        version = rest[1] if len(rest) > 1 else 1
        created = now - dt.timedelta(seconds=age)
        next_attempt = None if due_in is None else (now + dt.timedelta(seconds=due_in))
        aid = f'rec-{idx}'
        box.enqueue(_row(_bare_authorization(aid)))
        db.settle_outbox[(aid, 'settle')].update(
            created_at=created.isoformat().replace('+00:00', 'Z'),
            next_attempt_at=None if next_attempt is None else next_attempt.isoformat().replace('+00:00', 'Z'),
            attempts=0,
            async_version=version,
            status=status,
            last_error=note,
        )

    monkeypatch.setattr(adapter, '_read_failure_logs', {})
    if fail_which == 'cap_grace':
        monkeypatch.setattr(adapter, 'GRACE_ROW_LIMIT', 1)
    elif fail_which in ('grace', 'wait'):
        target_sql = GRACE_READ if fail_which == 'grace' else WAIT_READ
        orig_exec = _FakeSnapshot.execute_sql

        def fail_target(self, sql, **kwargs):
            if sql.startswith(target_sql):
                raise RuntimeError(f'{fail_which} lookup failed')
            return orig_exec(self, sql, **kwargs)

        monkeypatch.setattr(_FakeSnapshot, 'execute_sql', fail_target)

    with caplog.at_level(logging.WARNING):
        value = publish_health(db)

    assert value['p95_age_seconds'] == pytest.approx(expected_p95)
    overdue = _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC)
    inconclusive = _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC)
    if expected_kind == 'overdue':
        assert overdue == [
            f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds={expected_seconds} backlog={len(specs)}'
        ]
        assert inconclusive == []
    elif expected_kind == 'inconclusive':
        assert overdue == []
        assert inconclusive == [
            f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog={len(specs)}'
        ]
    else:
        assert overdue == []
        assert inconclusive == []


@pytest.mark.parametrize(
    ('obs_kind', 'rows_spec', 'expected_kind', 'expected_seconds'),
    [
        # Reviewer should-fix 2 case 1: untouched inline intent aged 66.00000023841858 s.
        ('next_up', [(66_000_000, 60, None, None)], 'inconclusive', None),
        ('next_up', [(66_000_000, 60, None, None), (30_000_000, 60, None, None)], 'none', None),
        ('exact', [(66_000_000, 60, None, None)], 'none', None),
        ('next_down', [(66_000_000, 60, None, None)], 'none', None),
        ('exact', [(66_000_000, 0, PARKED, 1)], 'overdue', 66),
        ('exact', [(66_000_001, 0, PARKED, 1), (30_000_000, 60, None, None)], 'inconclusive', None),
        ('round_up_1us', [(66_000_000, 60, None, None), (30_000_000, 60, None, None)], 'inconclusive', None),
        # Reviewer should-fix 2 case 2: legitimate leased wait aged 60.00000023841858 s beside 19 fresh rows.
        ('next_up', [(60_000_000, 70, WAITING, 1), *[(1_000_000, 0, None, 1)] * 19], 'none', None),
        ('round_up_1us', [(60_000_000, 70, WAITING, 1), *[(1_000_000, 0, None, 1)] * 19], 'inconclusive', None),
        ('round_up_1us', [(60_000_000, 70, WAITING, 1)], 'none', None),
        ('next_up', [(60_000_000, 0, PARKED, 1)], 'none', None),
        ('round_up_1us', [(60_000_000, 0, PARKED, 1)], 'overdue', 60),
        # Exact serialized @since of leased_wait_statement (11,101 s).
        ('next_up', [(11_101_000_000, 11_111, WAITING, 1)], 'inconclusive', None),
        ('next_up', [(11_101_000_000, 11_111, WAITING, 1), (30_000_000, 0, PARKED, 1)], 'none', None),
        ('exact', [(11_101_000_000, 0, PARKED, 1)], 'overdue', 11_101),
        ('exact', [(11_101_000_001, 11_111, WAITING, 1)], 'overdue', 11_101),
        ('round_up_1us', [(11_101_000_000, 11_111, WAITING, 1)], 'overdue', 11_101),
        # Leased-wait park due-time boundary at 60 s past due under math.nextafter.
        ('next_up', [(600_000_000, 540, WAITING, 1)], 'none', None),
        ('round_up_1us', [(600_000_000, 540, WAITING, 1)], 'overdue', 60),
    ],
)
def test_unresolved_age_microsecond_bounds_with_nextafter(
    fake_store, monkeypatch, caplog, obs_kind, rows_spec, expected_kind, expected_seconds
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    base = 1_791_244_801.0
    base_dt = dt.datetime.fromtimestamp(base, dt.UTC)
    if obs_kind == 'exact':
        observed = base
        expected_obs_us = 1_791_244_801_000_000
    elif obs_kind == 'next_up':
        observed = math.nextafter(base, math.inf)
        expected_obs_us = 1_791_244_801_000_000
    elif obs_kind == 'next_down':
        observed = math.nextafter(base, -math.inf)
        expected_obs_us = 1_791_244_801_000_000
    else:
        observed = base + 0.0000007
        expected_obs_us = 1_791_244_801_000_001
    assert adapter._float_to_us(observed) == expected_obs_us

    monkeypatch.setattr(time, 'time', lambda: observed)
    store, db = fake_store
    box = _outbox(store)
    for idx, (age_us, due_after_creation_s, note, version) in enumerate(rows_spec):
        created = base_dt - dt.timedelta(microseconds=age_us)
        aid = f'us-{idx}'
        box.enqueue(_row(_bare_authorization(aid)))
        db.settle_outbox[(aid, 'settle')].update(
            created_at=created.isoformat().replace('+00:00', 'Z'),
            next_attempt_at=(created + dt.timedelta(seconds=due_after_creation_s)).isoformat().replace('+00:00', 'Z'),
            attempts=0,
            async_version=version,
            status='pending',
            last_error=note,
        )

    with caplog.at_level(logging.WARNING):
        publish_health(db)
    overdue = _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC)
    inconclusive = _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC)
    if expected_kind == 'overdue':
        assert overdue == [
            f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds={expected_seconds} backlog={len(rows_spec)}'
        ]
        assert inconclusive == []
    elif expected_kind == 'inconclusive':
        assert overdue == []
        assert inconclusive == [
            f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog={len(rows_spec)}'
        ]
    else:
        assert overdue == []
        assert inconclusive == []


@pytest.mark.parametrize('which', ['grace', 'wait'])
def test_unresolved_age_sql_range_count_uses_integer_microseconds_at_limit(
    fake_store, monkeypatch, caplog, which
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    base = 1_791_244_801.0
    base_dt = dt.datetime.fromtimestamp(base, dt.UTC)
    observed = math.nextafter(base, math.inf)
    monkeypatch.setattr(time, 'time', lambda: observed)
    store, db = fake_store
    box = _outbox(store)

    if which == 'grace':
        # Admission counts 2 rows in float (5, 66] and issues grace_statement with LIMIT 2,
        # but SQL's >= @since matches 3 rows (including the 66.000000238 s row) and truncates one 62 s row.
        monkeypatch.setattr(adapter, 'GRACE_ROW_LIMIT', 2)
        specs = [(66, 60, None, None), (62, 60, None, None), (62, 60, None, None)]
    else:
        # Admission counts 2 rows in float (5, 11101] and issues leased_wait_statement with LIMIT 2,
        # but SQL's >= @since matches 3 rows (including the 11101.000000238 s row) and truncates one 100 s row.
        monkeypatch.setattr(adapter, 'LEASED_WAIT_ROW_LIMIT', 2)
        specs = [(11_101, 11_200, WAITING, 1), (100, 200, WAITING, 1), (100, 200, WAITING, 1)]

    for idx, (age_s, due_after_s, note, version) in enumerate(specs):
        created = base_dt - dt.timedelta(seconds=age_s)
        aid = f'lim-{idx}'
        box.enqueue(_row(_bare_authorization(aid)))
        db.settle_outbox[(aid, 'settle')].update(
            created_at=created.isoformat().replace('+00:00', 'Z'),
            next_attempt_at=(created + dt.timedelta(seconds=due_after_s)).isoformat().replace('+00:00', 'Z'),
            attempts=0,
            async_version=version,
            status='pending',
            last_error=note,
        )

    with caplog.at_level(logging.WARNING):
        publish_health(db)
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=3'
    ]


@pytest.mark.parametrize(
    ('which', 'row_age_us', 'expected_overdue', 'expected_inconclusive'),
    [
        # SQL range is [since, until): @since is inclusive, @until is exclusive.
        ('grace', 62_000_000, None, True),        # exactly on @until -> not covered
        ('grace', 62_000_001, 62.000001, False),  # 1 us below @until -> covered
        ('grace', 66_000_000, 66.0, False),       # exactly on @since -> covered
        ('grace', 66_000_001, None, True),        # 1 us below @since -> not covered
        ('wait', 150_000_000, None, True),        # exactly on @until -> not covered
        ('wait', 150_000_001, 150.000001, False), # 1 us below @until -> covered
        ('wait', 200_000_000, 200.0, False),      # exactly on @since -> covered
        ('wait', 200_000_001, None, True),        # 1 us below @since -> not covered
    ],
)
def test_unresolved_age_exact_serialized_sql_bounds_and_submicrosecond_nanos(
    which, row_age_us, expected_overdue, expected_inconclusive
):
    from google.api_core.datetime_helpers import DatetimeWithNanoseconds
    from google.protobuf.timestamp_pb2 import Timestamp

    from trusted_router import storage_gcp_async_admission as adapter

    base = 1_791_244_801
    base_dt = dt.datetime.fromtimestamp(base, dt.UTC)

    def iso_ago(seconds: int) -> str:
        return (base_dt - dt.timedelta(seconds=seconds)).isoformat().replace('+00:00', 'Z')

    created_iso = (base_dt - dt.timedelta(microseconds=row_age_us)).isoformat().replace('+00:00', 'Z')
    if which == 'grace':
        grace = adapter._LookupEvidence('ok', rows=[], since=iso_ago(66), until=iso_ago(62), limit=100)
        wait = adapter._LookupEvidence('ok', rows=[], since=iso_ago(11_101), until=iso_ago(5), limit=100)
    else:
        grace = adapter._LookupEvidence('empty')
        wait = adapter._LookupEvidence('ok', rows=[], since=iso_ago(200), until=iso_ago(150), limit=100)

    oldest, inc = adapter._classify_unresolved_age_for_alert(
        observed=float(base),
        read_ts_ns=None,
        read_after=float(base),
        rows=[[created_iso, 1, 'pending']],
        grace_evidence=grace,
        wait_evidence=wait,
    )
    assert inc is expected_inconclusive
    if expected_overdue is None:
        assert oldest is None
    else:
        assert oldest == pytest.approx(expected_overdue)

    # Sub-microsecond nanoseconds: floor to microseconds preserves SQL >= @since and < @until.
    dwn_in = DatetimeWithNanoseconds.from_timestamp_pb(Timestamp(seconds=base - 66, nanos=500))
    dwn_out = DatetimeWithNanoseconds.from_timestamp_pb(Timestamp(seconds=base - 67, nanos=999_999_999))
    grace_full = adapter._LookupEvidence('ok', rows=[], since=iso_ago(66), until=iso_ago(5), limit=100)
    wait_full = adapter._LookupEvidence('ok', rows=[], since=iso_ago(11_101), until=iso_ago(5), limit=100)
    assert adapter._classify_unresolved_age_for_alert(
        observed=float(base), read_ts_ns=None, read_after=float(base),
        rows=[[dwn_in, 1, 'pending']], grace_evidence=grace_full, wait_evidence=wait_full,
    ) == (66.0, False)
    assert adapter._classify_unresolved_age_for_alert(
        observed=float(base), read_ts_ns=None, read_after=float(base),
        rows=[[dwn_out, 1, 'pending']], grace_evidence=grace_full, wait_evidence=wait_full,
    ) == (None, True)


def test_unresolved_age_alternating_leased_wait_lookup_failures_emit_no_overdue_line(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = wait_rows(fake_store, (3600, 200, WAITING), frozen=monkeypatch)
    orig_exec = _FakeSnapshot.execute_sql
    should_fail = [False]

    def toggle_wait_read(self, sql, **kwargs):
        if sql.startswith(WAIT_READ) and should_fail[0]:
            raise RuntimeError('transient leased wait read failure')
        return orig_exec(self, sql, **kwargs)

    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', toggle_wait_read)
    monkeypatch.setattr(adapter, '_read_failure_logs', {})

    inconclusive_counts = []
    for step in range(6):
        should_fail[0] = (step % 2 == 1)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            value = publish_health(db)
        # Admission stays conservative on failure (p95 jumps to 3600) and open on success.
        if should_fail[0]:
            assert value['p95_age_seconds'] == pytest.approx(3600.0)
        else:
            assert value['p95_age_seconds'] == pytest.approx(0.0)
        assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
        inconclusive_counts.append(len(_age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC)))

    assert inconclusive_counts == [0, 1, 0, 1, 0, 1]


def test_unresolved_age_stale_unhealthy_publication_after_newer_healthy_writes_no_overdue_line(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    store, db = fake_store
    base = 1_791_244_801.0
    clock = [base + 10.0]
    monkeypatch.setattr(time, 'time', lambda: clock[0])

    # Newer healthy observation commits first.
    newer = publish_health(db)
    assert newer['observed_at'] == pytest.approx(base + 10.0)
    assert newer['backlog_count'] == 0

    # Older unhealthy observation (125 s overdue pending row) arrives later and loses the commit fence.
    clock[0] = base
    seed(store, 1)
    created = dt.datetime.fromtimestamp(base - 125.0, dt.UTC)
    db.settle_outbox[('fast-0', 'settle')].update(
        created_at=created.isoformat(),
        last_error=PARKED,
        async_version=1,
        status='pending',
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        publish_health(db)

    stored = read_health(db)
    assert stored is not None and stored['observed_at'] == pytest.approx(base + 10.0)
    assert stored['backlog_count'] == 0
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


def test_unresolved_age_dead_row_alongside_overdue_pending_still_emits_overdue_line(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = wait_rows(
        fake_store,
        (900, None, 'exhausted', 'dead'),
        (125, 60, PARKED, 'pending'),
        frozen=monkeypatch,
    )
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)

    assert value['dead_count'] == 1
    assert value['backlog_count'] == 2
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == [
        f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=125 backlog=2'
    ]
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


def test_unresolved_age_leased_wait_park_overdue_by_61s_counts_61s_and_emits_overdue(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = wait_rows(fake_store, (600, -60, WAITING), frozen=monkeypatch)
    with caplog.at_level(logging.WARNING):
        at_60 = publish_health(db)
    assert at_60['p95_age_seconds'] == pytest.approx(60.0)
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []

    now = dt.datetime.fromtimestamp(time.time(), dt.UTC)
    db.settle_outbox[('fast-0', 'settle')]['next_attempt_at'] = (
        now - dt.timedelta(seconds=61)
    ).isoformat()
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        at_61 = publish_health(db)
    assert at_61['p95_age_seconds'] == pytest.approx(61.0)
    assert at_61['oldest_unresolved_age_seconds'] == pytest.approx(600.0)
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == [
        f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=61 backlog=1'
    ]
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


_FROZEN_ADMISSION_FIXTURE = 'async_drain_storage_gcp_async_admission_main.txt'
_FROZEN_ADMISSION_AST_SHA256 = 'ec9a8fa09cbdbab4ae07f855577caddf9da053a4d918bc4036e6d719f58bd78f'


def _load_frozen_admission() -> dict[str, object]:
    from pathlib import Path

    path = Path(__file__).parent / 'fakes' / _FROZEN_ADMISSION_FIXTURE
    namespace: dict[str, object] = {'__name__': 'frozen_storage_gcp_async_admission', '__file__': str(path)}
    exec(compile(path.read_text(encoding='utf-8'), str(path), 'exec'), namespace)  # noqa: S102
    # The copy's own `import time` is the machine's clock; it reads the
    # adapter's frozen clock instead (the autouse freeze), as its deadlines
    # are checked by storage_gcp_io against that clock.
    from trusted_router import storage_gcp_async_admission

    namespace['time'] = storage_gcp_async_admission.time
    return namespace


def test_frozen_admission_fixture_ast_pin() -> None:
    import ast
    from pathlib import Path

    from tests.test_authorize_hold_time import _ast_sha256

    path = Path(__file__).parent / 'fakes' / _FROZEN_ADMISSION_FIXTURE
    assert _ast_sha256(ast.parse(path.read_text(encoding='utf-8'))) == _FROZEN_ADMISSION_AST_SHA256


def _seed_admission_diff_db(base: float, rows: list[tuple[float, float, str | None, int | None]]):
    store, db = make_fake_store()
    now = dt.datetime.fromtimestamp(base, dt.UTC)
    box = _outbox(store)
    for idx, (age, due_offset, note, async_version) in enumerate(rows):
        aid = f'diff-{idx}'
        box.enqueue(_row(_bare_authorization(aid)))
        created = now - dt.timedelta(seconds=age)
        db.settle_outbox[(aid, 'settle')].update(
            created_at=created.isoformat().replace('+00:00', 'Z'),
            next_attempt_at=(created + dt.timedelta(seconds=due_offset)).isoformat().replace('+00:00', 'Z'),
            attempts=0,
            async_version=async_version,
            status='pending',
            last_error=note,
        )
    return db


def _capture_query_attempt(
    scope: str,
    scope_id: int,
    started_at: float,
    sql: str,
    kwargs: dict[str, object],
) -> dict[str, object]:
    """Snapshot every field of a query attempt before execution."""
    params = kwargs.get('params')
    param_types = kwargs.get('param_types')
    request_options = kwargs.get('request_options')
    extra = {
        key: val
        for key, val in kwargs.items()
        if key not in ('params', 'param_types', 'timeout', 'retry', 'request_options')
    }
    return {
        'scope': scope,
        'scope_id': scope_id,
        'started_at': started_at,
        'sql': sql,
        'params': dict(params) if isinstance(params, dict) else params,
        'param_types': dict(param_types) if isinstance(param_types, dict) else param_types,
        'timeout': kwargs.get('timeout'),
        'retry': kwargs.get('retry'),
        'request_options': dict(request_options) if isinstance(request_options, dict) else request_options,
        'extra': extra,
        'failed': False,
    }


@pytest.mark.parametrize(
    'case',
    [
        'low_p95_with_leased_waits',
        'grace_30_and_75',
        'grace_read_cap_100_and_100',
        'grace_read_cap_100_and_101',
        'grace_cap_exceeded_101_at_62s',
        'leased_wait_cap_exceeded_101_at_75s',
        'fail_backlog',
        'fail_admission_grace',
        'fail_admission_grace_62s',
        'fail_admission_leased_wait',
        'overdue_62s_parked',
        'overdue_125s_parked',
    ],
)
def test_publish_health_matches_frozen_main_for_admission(monkeypatch, caplog, case):
    import logging

    from google.api_core.exceptions import DeadlineExceeded

    from tests.fakes.spanner import _FakeTransaction
    from trusted_router import storage_gcp_async_admission as adapter

    base = 1_791_244_801.0
    monkeypatch.setattr(time, 'time', lambda: base)

    # Row tuple: (creation_age_s, due_after_creation_s, last_error, async_version)
    if case == 'low_p95_with_leased_waits':
        specs = [(1.0, 0.0, None, 1)] * 37 + [(4.0, 0.0, None, 1)] + [(3600.0, 3800.0, WAITING, 1)] * 2
    elif case in ('grace_30_and_75', 'fail_admission_grace'):
        specs = [(30.0, 60.0, None, None)] * 19 + [(75.0, 60.0, None, None)]
    elif case == 'grace_read_cap_100_and_100':
        specs = [(30.0, 60.0, None, None)] * 100 + [(75.0, 60.0, None, None)] * 100
    elif case == 'grace_read_cap_100_and_101':
        specs = [(30.0, 60.0, None, None)] * 100 + [(75.0, 60.0, None, None)] * 101
    elif case == 'grace_cap_exceeded_101_at_62s':
        specs = [(62.0, 60.0, None, None)] * 101
    elif case == 'leased_wait_cap_exceeded_101_at_75s':
        specs = [(75.0, 200.0, WAITING, 1)] * 101
    elif case == 'fail_backlog':
        specs = [(75.0, 0.0, PARKED, 1)]
    elif case == 'fail_admission_grace_62s':
        specs = [(62.0, 60.0, None, None)]
    elif case == 'fail_admission_leased_wait':
        specs = [(3600.0, 3800.0, WAITING, 1)]
    elif case == 'overdue_62s_parked':
        specs = [(62.0, 0.0, PARKED, 1)]
    elif case == 'overdue_125s_parked':
        specs = [(125.0, 0.0, PARKED, 1)]
    else:
        raise AssertionError(case)

    frozen_ns = _load_frozen_admission()
    frozen_publish = frozen_ns['publish_health']
    frozen_read = frozen_ns['read_health']
    frozen_logs = frozen_ns['_read_failure_logs']
    assert callable(frozen_publish) and callable(frozen_read) and isinstance(frozen_logs, dict)

    def run_one(publisher, reader, clear_logs):
        db = _seed_admission_diff_db(base, specs)
        clear_logs()
        attempts: list[dict[str, object]] = []
        txn_opts: list[tuple[object, object, object]] = []
        snap_ids: dict[int, int] = {}
        txn_ids: dict[int, int] = {}
        orig_snap_exec = _FakeSnapshot.execute_sql
        orig_txn_exec = _FakeTransaction.execute_sql
        orig_run_txn = type(db).run_in_transaction

        def wrapped_snap(self, sql, **kwargs):
            sid = snap_ids.setdefault(id(self), len(snap_ids))
            entry = _capture_query_attempt('snapshot', sid, time.time(), sql, kwargs)
            attempts.append(entry)
            head = sql.split(' FROM ')[0]
            try:
                if head == BACKLOG_READ and case == 'fail_backlog':
                    raise DeadlineExceeded('backlog timeout')
                if head == GRACE_READ and case in ('fail_admission_grace', 'fail_admission_grace_62s'):
                    raise DeadlineExceeded('admission grace timeout')
                if head == WAIT_READ and case == 'fail_admission_leased_wait':
                    raise DeadlineExceeded('admission leased-wait timeout')
                return list(orig_snap_exec(self, sql, **kwargs))
            except Exception:
                entry['failed'] = True
                raise

        def wrapped_txn(self, sql, **kwargs):
            tid = txn_ids.setdefault(id(self), len(txn_ids))
            entry = _capture_query_attempt('transaction', tid, time.time(), sql, kwargs)
            attempts.append(entry)
            try:
                return list(orig_txn_exec(self, sql, **kwargs))
            except Exception:
                entry['failed'] = True
                raise

        def wrapped_run_txn(self, fn, **kwargs):
            if self is db:
                txn_opts.append((
                    kwargs.get('timeout_secs'),
                    kwargs.get('transaction_tag'),
                    kwargs.get('read_lock_mode'),
                ))
            return orig_run_txn(self, fn, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(_FakeSnapshot, 'execute_sql', wrapped_snap)
            patch.setattr(_FakeTransaction, 'execute_sql', wrapped_txn)
            patch.setattr(type(db), 'run_in_transaction', wrapped_run_txn)
            snap_start = len(db.snapshot_calls)
            try:
                returned = publisher(db)
            except Exception as exc:  # noqa: BLE001
                outcome: tuple[object, ...] = ('error', type(exc), str(exc))
            else:
                outcome = ('ok', returned)
            snapshot_calls = copy.deepcopy(db.snapshot_calls[snap_start:])
        return outcome, reader(db), attempts, txn_opts, snapshot_calls

    main_outcome, main_stored, main_attempts, main_txn_opts, main_snapshot_calls = run_one(
        frozen_publish, frozen_read, frozen_logs.clear,
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        branch_outcome, branch_stored, branch_attempts, branch_txn_opts, branch_snapshot_calls = run_one(
            adapter.publish_health, adapter.read_health, lambda: adapter._read_failure_logs.clear(),
        )

    assert branch_outcome == main_outcome
    assert branch_stored == main_stored
    assert branch_attempts == main_attempts
    assert branch_txn_opts == main_txn_opts
    assert branch_snapshot_calls == main_snapshot_calls

    snap_heads = [str(a['sql']).split(' FROM ')[0] for a in branch_attempts if a['scope'] == 'snapshot']
    failed_heads = [str(a['sql']).split(' FROM ')[0] for a in branch_attempts if a['failed']]
    for attempt in branch_attempts:
        if str(attempt['sql']).startswith(WAIT_READ):
            assert attempt['timeout'] == adapter.READ_DEADLINE_SECONDS == 0.5
            assert attempt['retry'] is None
            assert attempt['request_options'] == {'priority': 'PRIORITY_LOW'}

    overdue = _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC)
    inconclusive = _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC)
    if case == 'low_p95_with_leased_waits':
        assert branch_stored['p95_age_seconds'] == pytest.approx(4.0)
        assert snap_heads == [BACKLOG_READ]
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=40']
    elif case == 'grace_30_and_75':
        assert branch_stored['p95_age_seconds'] == pytest.approx(0.0)
        assert snap_heads == [BACKLOG_READ, GRACE_READ]
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=20']
    elif case == 'grace_read_cap_100_and_100':
        assert snap_heads == [BACKLOG_READ, GRACE_READ]
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=200']
    elif case == 'grace_read_cap_100_and_101':
        assert snap_heads == [BACKLOG_READ, GRACE_READ]
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=201']
    elif case == 'grace_cap_exceeded_101_at_62s':
        assert snap_heads == [BACKLOG_READ]
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=101']
    elif case == 'leased_wait_cap_exceeded_101_at_75s':
        assert snap_heads == [BACKLOG_READ]
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=101']
    elif case == 'fail_backlog':
        assert branch_outcome[0] == 'error' and branch_outcome[1] is DeadlineExceeded
        assert snap_heads == [BACKLOG_READ] and failed_heads == [BACKLOG_READ]
        assert branch_stored is None and overdue == [] and inconclusive == []
    elif case == 'fail_admission_grace':
        assert branch_stored['p95_age_seconds'] == pytest.approx(30.0)
        assert snap_heads == [BACKLOG_READ, GRACE_READ, WAIT_READ]
        assert failed_heads == [GRACE_READ]
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=20']
    elif case == 'fail_admission_grace_62s':
        assert branch_stored['p95_age_seconds'] == pytest.approx(62.0)
        assert snap_heads == [BACKLOG_READ, GRACE_READ, WAIT_READ]
        assert failed_heads == [GRACE_READ]
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=1']
    elif case == 'fail_admission_leased_wait':
        assert branch_stored['p95_age_seconds'] == pytest.approx(3600.0)
        assert snap_heads == [BACKLOG_READ, WAIT_READ]
        assert failed_heads == [WAIT_READ]
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=1']
    elif case == 'overdue_62s_parked':
        assert snap_heads == [BACKLOG_READ, GRACE_READ, WAIT_READ]
        assert overdue == [f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=62 backlog=1']
        assert inconclusive == []
    elif case == 'overdue_125s_parked':
        assert snap_heads == [BACKLOG_READ, WAIT_READ]
        assert overdue == [f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=125 backlog=1']
        assert inconclusive == []


@pytest.mark.parametrize(
    ('scenario', 'prev_age', 'specs', 'wait_duration', 'expected_open_at_2_2'),
    [
        # Reviewer must-fix scenario 1: healthy p95, prior observation 3 s old (expires at +2.0 s).
        (
            'healthy_p95_prev_3s_old',
            3.0,
            [(1.0, 0.0, None, 1)] * 19 + [(75.0, 200.0, WAITING, 1)],
            0.20,
            True,
        ),
        # Reviewer must-fix scenario 2: unhealthy p95, prior healthy observation 2 s old (expires at +3.0 s).
        (
            'unhealthy_p95_prev_2s_old',
            2.0,
            [(75.0, 0.0, PARKED, 1)],
            0.30,
            False,
        ),
        # Exercises backlog + grace + wait (200 ms, within 500 ms deadline) + snapshot exit + commit.
        (
            'mixed_grace_and_wait_prev_3s_old',
            3.0,
            [(30.0, 60.0, None, None), (75.0, 200.0, WAITING, 1)],
            0.20,
            True,
        ),
    ],
)
def test_publish_health_matches_frozen_main_under_advancing_clock_and_reader(
    scenario, prev_age, specs, wait_duration, expected_open_at_2_2
):
    from google.api_core.exceptions import DeadlineExceeded

    from tests.fakes.spanner import _FakeTransaction
    from trusted_router import storage_gcp_async_admission as adapter
    from trusted_router.services.async_settle import parse_health_record

    base = 1_791_244_801.0
    prior = healthy(
        observed_at=base - prev_age,
        worker_heartbeat=base - prev_age,
        p50_age_seconds=0.0,
        p95_age_seconds=0.0,
        oldest_unresolved_age_seconds=0.0,
        backlog_count=0,
        sample_count=0,
        frozen_micro=0,
    )
    prior_body = json.dumps(prior)
    frozen_ns = _load_frozen_admission()
    frozen_publish = frozen_ns['publish_health']
    frozen_logs = frozen_ns['_read_failure_logs']
    assert callable(frozen_publish) and isinstance(frozen_logs, dict)

    def run_one(publisher, clear_logs):
        db = _seed_admission_diff_db(base, specs)
        db.run_in_transaction(
            lambda txn: txn.insert_or_update(
                table='tr_entities',
                columns=('kind', 'id', 'body', 'updated_at'),
                values=[(HEALTH_KIND, HEALTH_ID, prior_body, dt.datetime.fromtimestamp(base - prev_age, dt.UTC))],
            )
        )
        clear_logs()
        clock = [base]
        attempts: list[dict[str, object]] = []
        events: list[tuple[float, str]] = []
        timeline: list[tuple[float, str]] = [(base - prev_age, prior_body)]
        snap_ids: dict[int, int] = {}
        txn_ids: dict[int, int] = {}
        orig_snap_enter = _FakeSnapshot.__enter__
        orig_snap_exit = _FakeSnapshot.__exit__
        orig_snap_exec = _FakeSnapshot.execute_sql
        orig_txn_exec = _FakeTransaction.execute_sql
        orig_try_commit = type(db)._try_commit

        def advance(delta: float) -> None:
            clock[0] = round(clock[0] + delta, 6)

        def wrapped_enter(self):
            events.append((clock[0], 'snapshot_enter'))
            return orig_snap_enter(self)

        def wrapped_exit(self, *args):
            # 1 ms during snapshot release catches worker_heartbeat sampled inside the context.
            advance(0.001)
            events.append((clock[0], 'snapshot_exit'))
            return orig_snap_exit(self, *args)

        def wrapped_snap(self, sql, **kwargs):
            sid = snap_ids.setdefault(id(self), len(snap_ids))
            entry = _capture_query_attempt('snapshot', sid, clock[0], sql, kwargs)
            attempts.append(entry)
            head = sql.split(' FROM ')[0]
            events.append((clock[0], f'snap:{head}'))
            if head == BACKLOG_READ:
                duration = 1.25
            elif head == GRACE_READ:
                duration = 0.20
            elif head == WAIT_READ:
                duration = wait_duration
            else:
                duration = 0.10
            timeout = kwargs.get('timeout')
            if isinstance(timeout, (int, float)) and timeout < duration:
                advance(float(timeout))
                entry['failed'] = True
                raise DeadlineExceeded(f'timeout {timeout} < {duration}')
            advance(duration)
            return list(orig_snap_exec(self, sql, **kwargs))

        def wrapped_txn(self, sql, **kwargs):
            tid = txn_ids.setdefault(id(self), len(txn_ids))
            entry = _capture_query_attempt('transaction', tid, clock[0], sql, kwargs)
            attempts.append(entry)
            events.append((clock[0], 'txn:read'))
            advance(0.20)
            return list(orig_txn_exec(self, sql, **kwargs))

        def wrapped_try_commit(self, txn):
            if self is db:
                advance(0.20)
            ok = orig_try_commit(self, txn)
            if self is db and ok:
                row = self.rows.get((HEALTH_KIND, HEALTH_ID))
                if row is not None:
                    timeline.append((clock[0], row.body))
                    events.append((clock[0], 'commit'))
            return ok

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(time, 'time', lambda: clock[0])
            patch.setattr(time, 'monotonic', lambda: clock[0])
            patch.setattr(_FakeSnapshot, '__enter__', wrapped_enter)
            patch.setattr(_FakeSnapshot, '__exit__', wrapped_exit)
            patch.setattr(_FakeSnapshot, 'execute_sql', wrapped_snap)
            patch.setattr(_FakeTransaction, 'execute_sql', wrapped_txn)
            patch.setattr(type(db), '_try_commit', wrapped_try_commit)
            snap_start = len(db.snapshot_calls)
            returned = publisher(db)
            snapshot_calls = copy.deepcopy(db.snapshot_calls[snap_start:])
        return returned, attempts, events, timeline, snapshot_calls

    main_ret, main_attempts, main_events, main_timeline, main_snapshot_calls = run_one(
        frozen_publish, frozen_logs.clear,
    )
    branch_ret, branch_attempts, branch_events, branch_timeline, branch_snapshot_calls = run_one(
        adapter.publish_health, lambda: adapter._read_failure_logs.clear(),
    )

    assert branch_ret == main_ret, scenario
    assert branch_attempts == main_attempts, scenario
    assert branch_events == main_events, scenario
    assert branch_timeline == main_timeline, scenario
    assert branch_snapshot_calls == main_snapshot_calls, scenario
    # Confirm worker_heartbeat was sampled after snapshot_exit (+0.001 s).
    exit_time = next(ts for ts, name in branch_events if name == 'snapshot_exit')
    assert branch_ret['worker_heartbeat'] == exit_time, scenario

    def visible_at(tl: list[tuple[float, str]], instant: float) -> dict[str, object] | None:
        latest = None
        for ts, body in tl:
            if ts <= instant:
                latest = body
        return parse_health_record(latest) if latest is not None else None

    for offset in (0.0, 1.5, 1.65, 1.651, 1.95, 1.951, 2.0, 2.2, 2.5, 3.0):
        instant = round(base + offset, 6)
        assert visible_at(branch_timeline, instant) == visible_at(main_timeline, instant), (scenario, offset)
        branch_open = AdmissionCache(
            lambda _ws: Admission(0, 2),
            clock=lambda t=instant: t,
            wall_clock=lambda t=instant: t,
            health_read=lambda t=instant: visible_at(branch_timeline, t),
        ).eligible('ws', 0)
        main_open = AdmissionCache(
            lambda _ws: Admission(0, 2),
            clock=lambda t=instant: t,
            wall_clock=lambda t=instant: t,
            health_read=lambda t=instant: visible_at(main_timeline, t),
        ).eligible('ws', 0)
        assert branch_open is main_open, (scenario, offset)

    at_2_2 = round(base + 2.2, 6)
    assert (decode_health(visible_at(branch_timeline, at_2_2), now=at_2_2, wall=at_2_2) is not None) is expected_open_at_2_2


@pytest.mark.parametrize(
    ('specs', 'expected_backlog'),
    [
        ([], 0),
        ([(30.0, 60.0, None, None)], 1),
        ([(125.0, 0.0, PARKED, 1)], 1),
    ],
    ids=['empty', 'healthy-grace', 'overdue-parked'],
)
def test_publish_health_guards_classifier_runtime_error(monkeypatch, caplog, specs, expected_backlog):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    base = 1_791_244_801.0
    monkeypatch.setattr(time, 'time', lambda: base)
    baseline_db = _seed_admission_diff_db(base, specs)
    expected = publish_health(baseline_db)

    db = _seed_admission_diff_db(base, specs)
    commits_before = db.commits
    seen: list[bool] = []

    def boom(**_kwargs):
        # Classifier must only run after the control-row commit succeeded.
        seen.append(db.commits == commits_before + 1 and read_health(db) == expected)
        raise RuntimeError('classifier failure')

    monkeypatch.setattr(adapter, '_classify_unresolved_age_for_alert', boom)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        actual = publish_health(db)

    assert seen == [True]
    assert actual == expected
    assert read_health(db) == expected
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog={expected_backlog}'
    ]


@pytest.mark.parametrize(
    ('case', 'expected_kind', 'expected_seconds'),
    [
        ('arriving-before-response-fallback', 'none', None),
        ('future-past-response-fallback', 'inconclusive', None),
        ('healthy-row', 'none', None),
        ('overdue-125s', 'overdue', 125),
    ],
)
def test_publish_health_guards_snapshot_read_timestamp_runtime_error(
    fake_store, monkeypatch, caplog, case, expected_kind, expected_seconds
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    base = 1_791_244_801.0
    base_dt = dt.datetime.fromtimestamp(base, dt.UTC)
    clock = [base]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    store, db = fake_store
    box = _outbox(store)
    box.enqueue(_row(_bare_authorization('ts-err-0')))
    if case == 'arriving-before-response-fallback':
        created = base_dt + dt.timedelta(milliseconds=900)
        after = base + 1.2
    elif case == 'future-past-response-fallback':
        created = base_dt + dt.timedelta(seconds=10)
        after = base
    elif case == 'healthy-row':
        created = base_dt - dt.timedelta(seconds=1)
        after = base
    else:
        created = base_dt - dt.timedelta(seconds=125)
        after = base
    db.settle_outbox[('ts-err-0', 'settle')].update(
        created_at=created.isoformat().replace('+00:00', 'Z'),
        next_attempt_at=(created + dt.timedelta(seconds=60)).isoformat().replace('+00:00', 'Z'),
        async_version=1,
        attempts=0,
        last_error=PARKED if case == 'overdue-125s' else None,
        status='pending',
    )

    orig_exec = _FakeSnapshot.execute_sql

    def advance_on_backlog(self, sql, **kwargs):
        result = orig_exec(self, sql, **kwargs)
        if sql.startswith(BACKLOG_READ):
            clock[0] = after
        return result

    commits_before = db.commits
    seen: list[bool] = []

    def boom(_snapshot):
        seen.append(db.commits == commits_before + 1 and read_health(db) is not None)
        raise RuntimeError('snapshot read timestamp failure')

    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', advance_on_backlog)
    monkeypatch.setattr(adapter, 'snapshot_read_timestamp_ns', boom)
    with caplog.at_level(logging.WARNING):
        actual = publish_health(db)

    assert seen == [True]
    assert read_health(db) == actual
    assert actual['observed_at'] == base
    assert actual['worker_heartbeat'] == after
    assert actual['complete'] is (case in ('healthy-row', 'overdue-125s'))
    overdue = _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC)
    inconclusive = _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC)
    if expected_kind == 'overdue':
        assert overdue == [
            f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds={expected_seconds} backlog=1'
        ]
        assert inconclusive == []
    elif expected_kind == 'inconclusive':
        assert overdue == []
        assert inconclusive == [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=1']
    else:
        assert overdue == []
        assert inconclusive == []


def _attach_rendered_admission_logger():
    import logging
    from contextlib import contextmanager

    from trusted_router.main import _ApplicationConsoleFormatter

    @contextmanager
    def _ctx():
        lines: list[str] = []

        class _Handler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                lines.append(self.format(record))

        handler = _Handler(logging.DEBUG)
        handler.setFormatter(_ApplicationConsoleFormatter('%(levelname)s %(name)s %(message)s'))
        target = logging.getLogger('trusted_router.storage_gcp_async_admission')
        prev_level = target.level
        target.addHandler(handler)
        target.setLevel(logging.DEBUG)
        try:
            yield lambda: [line for line in lines if 'metric=settle_outbox_unresolved_' in line]
        finally:
            target.setLevel(prev_level)
            target.removeHandler(handler)

    return _ctx()


def test_unresolved_age_emits_once_after_abort_and_successful_retry(monkeypatch):
    from trusted_router import storage_gcp_async_admission as adapter

    _freeze_rpc_clocks(monkeypatch)
    base = 1_791_244_801.0
    monkeypatch.setattr(time, 'time', lambda: base)
    backlog_db = _seed_admission_diff_db(base, [(125.0, 60.0, PARKED, 1)])
    spanner = _ControlRowSpanner()
    db = _SdkDatabase(backlog_db, api=spanner.api())

    def bump_with_older_record():
        older = healthy(observed_at=base - 10.0, worker_heartbeat=base - 10.0, backlog_count=0, sample_count=0, frozen_micro=0, p50_age_seconds=0.0, p95_age_seconds=0.0, oldest_unresolved_age_seconds=0.0)
        spanner.rows[(HEALTH_KIND, HEALTH_ID)] = (json.dumps(older), 1)

    spanner.on_read = bump_with_older_record
    commit_boundary_counts: list[int] = []

    with _attach_rendered_admission_logger() as metric_lines:
        orig_commit = db.api.commit

        def spy_commit(*args, **kwargs):
            commit_boundary_counts.append(len(metric_lines()))
            assert metric_lines() == []
            return orig_commit(*args, **kwargs)

        db.api.commit = spy_commit
        value = publish_health(db)
        final_lines = metric_lines()

    assert commit_boundary_counts == [0, 0]
    assert spanner.aborted == [b'txn-1']
    assert spanner.commits == [b'txn-2']
    assert spanner.live == {}
    assert spanner.body(HEALTH_ID) == value
    assert value['backlog_count'] == 1
    assert value['oldest_unresolved_age_seconds'] == pytest.approx(125.0)
    assert final_lines == [
        f'WARNING trusted_router.storage_gcp_async_admission metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=125 backlog=1'
    ]


def test_unresolved_age_emits_no_line_when_abort_loses_to_newer_healthy_publisher(monkeypatch):
    _freeze_rpc_clocks(monkeypatch)
    base = 1_791_244_801.0
    clock = [base]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    spanner = _ControlRowSpanner()
    older_db = _SdkDatabase(_seed_admission_diff_db(base, [(125.0, 60.0, PARKED, 1)]), api=spanner.api())
    newer_db = _SdkDatabase(make_fake_store()[1], api=spanner.api())
    published: dict[str, dict[str, object]] = {}

    def publish_newer():
        clock[0] = base + 10.0
        published['newer'] = publish_health(newer_db)

    spanner.on_read = publish_newer
    commit_boundary_counts: list[int] = []

    with _attach_rendered_admission_logger() as metric_lines:
        orig_commit = older_db.api.commit

        def spy_commit(*args, **kwargs):
            commit_boundary_counts.append(len(metric_lines()))
            assert metric_lines() == []
            return orig_commit(*args, **kwargs)

        older_db.api.commit = spy_commit
        published['older'] = publish_health(older_db)
        final_lines = metric_lines()

    assert commit_boundary_counts == [0, 0]
    assert spanner.aborted == [b'txn-1']
    assert spanner.commits == [b'txn-2', b'txn-3']
    assert spanner.live == {}
    assert spanner.body(HEALTH_ID) == published['newer']
    assert spanner.body(HEALTH_ID)['backlog_count'] == 0
    assert final_lines == []


def test_unresolved_age_emits_no_line_on_failure_before_commit(monkeypatch):
    from google.api_core.exceptions import DeadlineExceeded

    _freeze_rpc_clocks(monkeypatch)
    base = 1_791_244_801.0
    monkeypatch.setattr(time, 'time', lambda: base)
    spanner = _ControlRowSpanner()
    spanner.slow_commits = 1
    db = _SdkDatabase(_seed_admission_diff_db(base, [(125.0, 60.0, PARKED, 1)]), api=spanner.api())
    commit_boundary_counts: list[int] = []

    with _attach_rendered_admission_logger() as metric_lines:
        orig_commit = db.api.commit

        def spy_commit(*args, **kwargs):
            commit_boundary_counts.append(len(metric_lines()))
            assert metric_lines() == []
            return orig_commit(*args, **kwargs)

        db.api.commit = spy_commit
        with pytest.raises(DeadlineExceeded):
            publish_health(db)
        final_lines = metric_lines()

    assert commit_boundary_counts == [0]
    assert (HEALTH_KIND, HEALTH_ID) not in spanner.rows
    assert spanner.commits == []
    assert spanner.rollbacks == [b'txn-1']
    assert spanner.live == {}
    assert final_lines == []


def test_unresolved_age_truncated_backlog_with_pending_older_than_11101s_emits_overdue(
    fake_store, monkeypatch, caplog
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = wait_rows(fake_store, (11_102, 0, None), (30, 0, None), frozen=monkeypatch)
    monkeypatch.setattr(adapter, 'HEALTH_ROW_LIMIT', 1)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['complete'] is False
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == [
        f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=11102 backlog=2'
    ]
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


@pytest.mark.parametrize('low_p95', [False, True], ids=['admission-capped', 'admission-not-checked'])
def test_unresolved_age_capped_leased_wait_over_old_legitimate_waits_emits_inconclusive(
    fake_store, monkeypatch, caplog, low_p95
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    specs = [(3600, 200, WAITING), (7200, 200, WAITING)]
    if low_p95:
        specs.extend([(1, 0, None)] * 40)
    db = wait_rows(fake_store, *specs, frozen=monkeypatch)
    reads = read_spy(monkeypatch)
    if not low_p95:
        monkeypatch.setattr(adapter, 'LEASED_WAIT_ROW_LIMIT', 1)
    with caplog.at_level(logging.WARNING):
        publish_health(db)
    assert WAIT_READ not in [sql for sql, _ in reads]
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog={len(specs)}'
    ]


@pytest.mark.parametrize(
    'park_spec',
    [(61, 60, PARKED), (600, -61, WAITING)],
    ids=['typed-unavailable-park', 'leased-wait-park-overdue'],
)
def test_unresolved_age_61s_overdue_park_beside_unusable_pending_timestamp_emits_overdue(
    fake_store, monkeypatch, caplog, park_spec
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    db = wait_rows(fake_store, park_spec, (30, 0, None), frozen=monkeypatch)
    db.settle_outbox[('fast-1', 'settle')]['created_at'] = None
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['complete'] is False
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == [
        f'metric={adapter.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=61 backlog=2'
    ]
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == []


@pytest.mark.parametrize('with_snapshot_ts', [False, True], ids=['no-snap-ts', 'with-snap-ts'])
def test_unresolved_age_creation_10s_after_frozen_read_is_inconclusive(
    fake_store, monkeypatch, caplog, with_snapshot_ts
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    base = 1_791_244_801.0
    monkeypatch.setattr(time, 'time', lambda: base)
    store, db = fake_store
    box = _outbox(store)
    box.enqueue(_row(_bare_authorization('future-10s')))
    created = dt.datetime.fromtimestamp(base + 10.0, dt.UTC)
    db.settle_outbox[('future-10s', 'settle')].update(
        created_at=created.isoformat().replace('+00:00', 'Z'),
        next_attempt_at=(created + dt.timedelta(seconds=60)).isoformat().replace('+00:00', 'Z'),
        async_version=1,
        attempts=0,
        last_error=None,
        status='pending',
    )
    if with_snapshot_ts:
        orig_exec = _FakeSnapshot.execute_sql

        def exec_with_read_ts(self, *args, **kwargs):
            result = orig_exec(self, *args, **kwargs)
            self._transaction_read_timestamp = dt.datetime.fromtimestamp(base, dt.UTC)
            return result

        monkeypatch.setattr(_FakeSnapshot, 'execute_sql', exec_with_read_ts)

    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['complete'] is False
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == [
        f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=1'
    ]


@pytest.mark.parametrize(
    ('snap_offset_us', 'after_offset_us', 'created_offset_us', 'expect_inconclusive'),
    [
        (10_000, 1_200_000, 40_000, False),    # +30 ms after snapshot, within 50 ms skew tolerance
        (10_000, 1_200_000, 59_999, False),    # +49.999 ms after snapshot
        (10_000, 1_200_000, 60_000, False),    # exact +50.000 ms skew boundary (inclusive)
        (10_000, 1_200_000, 60_001, True),     # +50.001 ms after snapshot -> inconclusive
        (10_000, 1_200_000, 110_000, True),    # +100 ms after snapshot, before +1.2 s response receipt
        (10_000, 1_200_000, 900_000, True),    # +890 ms after snapshot, before +1.2 s response receipt
        # 1.5 s snapshot sanity check: <= 1.5 s ahead of fallback is accepted; +1 us past is discarded.
        (1_500_000, 0, 1_550_000, False),      # exact 1.5 s ahead + 50 ms skew tolerance
        (1_500_000, 0, 1_550_001, True),       # 1 us past exact 1.5 s ahead + 50 ms skew tolerance
        (1_500_001, 0, 10_000, True),          # 1.5 s + 1 us ahead -> snapshot discarded, fallback is 0
    ],
    ids=[
        'within-skew-tolerance',
        '1us-under-50ms-skew',
        'exact-50ms-skew-boundary',
        '1us-over-50ms-skew',
        '100ms-past-snapshot-before-response',
        'past-snapshot-before-response',
        'exact-1.5s-sanity-within-skew',
        'exact-1.5s-sanity-1us-over-skew',
        '1us-over-1.5s-sanity-discarded',
    ],
)
def test_unresolved_age_uses_snapshot_read_timestamp_cutoff_not_response_receipt(
    fake_store, monkeypatch, caplog, snap_offset_us, after_offset_us, created_offset_us, expect_inconclusive
):
    import logging

    from trusted_router import storage_gcp_async_admission as adapter

    base = 1_791_244_801.0
    base_dt = dt.datetime.fromtimestamp(base, dt.UTC)
    clock = [base]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    store, db = fake_store
    box = _outbox(store)
    box.enqueue(_row(_bare_authorization('snap-cutoff-0')))
    created = base_dt + dt.timedelta(microseconds=created_offset_us)
    db.settle_outbox[('snap-cutoff-0', 'settle')].update(
        created_at=created.isoformat().replace('+00:00', 'Z'),
        next_attempt_at=(created + dt.timedelta(seconds=60)).isoformat().replace('+00:00', 'Z'),
        async_version=None,
        attempts=0,
        last_error=None,
        status='pending',
    )
    orig_exec = _FakeSnapshot.execute_sql

    def exec_with_read_ts(self, *args, **kwargs):
        result = orig_exec(self, *args, **kwargs)
        self._transaction_read_timestamp = base_dt + dt.timedelta(microseconds=snap_offset_us)
        clock[0] = (base_dt + dt.timedelta(microseconds=after_offset_us)).timestamp()
        return result

    monkeypatch.setattr(_FakeSnapshot, 'execute_sql', exec_with_read_ts)
    with caplog.at_level(logging.WARNING):
        value = publish_health(db)
    assert value['complete'] is False
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_OVERDUE_METRIC) == []
    expected = [f'metric={adapter.UNRESOLVED_INCONCLUSIVE_METRIC} backlog=1'] if expect_inconclusive else []
    assert _age_metric_messages(caplog, adapter.UNRESOLVED_INCONCLUSIVE_METRIC) == expected
