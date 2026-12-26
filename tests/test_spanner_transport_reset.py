"""A connection reset at Spanner, through the real SDK Session, Transaction and
retry loops, with a fake transport and clock.

The SDK sleeps a fixed two seconds before it retries a reset Commit,
BeginTransaction or Rollback. Billing keeps that retry. A caller that caps
each call (``spanner_rpc_deadline(max_rpc_seconds=...)``: the starter credit
gate, services/starter_session_gate.py) is optional work that fails open, so
for it a reset is an error at once, without the transport's text."""
from __future__ import annotations

import datetime as dt
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import DeadlineExceeded, InternalServerError, ServiceUnavailable
from google.cloud.spanner_v1 import KeySet
from google.cloud.spanner_v1 import _helpers as sdk_helpers
from google.cloud.spanner_v1 import session as sdk_session
from google.cloud.spanner_v1.session import Session
from google.cloud.spanner_v1.types import CommitResponse, PartialResultSet, Transaction

from trusted_router import storage_gcp_io as io

RESET_MESSAGES = (
    'RST_STREAM',
    'Received unexpected EOS on DATA frame from server',
)
READ_SECONDS = 1.
TOTAL_SECONDS = 4.
PER_CALL_SECONDS = 2.


@pytest.fixture
def sdk_database(monkeypatch, deadline_clock):
    clock = deadline_clock
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock.now += seconds

    # Replace the SDK modules' own references to time, not the time module.
    # Session, Transaction, streaming result decoding and all retry loops are real.
    for module in (sdk_helpers, sdk_session):
        monkeypatch.setattr(module, 'time', SimpleNamespace(sleep=sleep, time=lambda: clock.now))

    class Database:
        name = 'projects/offline/instances/offline/databases/offline'
        database_id = 'offline'
        _route_to_leader_enabled = False
        _directed_read_options = None
        _next_nth_request = 1
        log_commit_stats = False
        default_transaction_options = SimpleNamespace(default_read_write_transaction_options=None)
        _instance = SimpleNamespace(instance_id='offline', _client=SimpleNamespace(
            project='offline', _client_context=None, _query_options=None))

        def __init__(self):
            self.calls = []
            self.read_duration = .01
            self.read_durations = []
            self.commit_duration = .45
            self.errors = []
            self.begin_errors = []
            self.rollback_errors = []
            self.read_errors = []
            self.rows = []
            self.spanner_api = SimpleNamespace(
                execute_streaming_sql=self.query, commit=self.commit,
                begin_transaction=self.begin, rollback=self.rollback)
            self.session = Session(self)
            self.session._session_id = 'offline'

        def rpc(self, name, kwargs, duration, errors):
            self.calls.append((name, kwargs['timeout']))
            clock.now += min(duration, kwargs['timeout'])
            if kwargs['timeout'] < duration:
                raise DeadlineExceeded('fake transport deadline')
            if errors:
                raise errors.pop(0)

        def query(self, **kwargs):
            duration = self.read_durations.pop(0) if self.read_durations else self.read_duration
            self.rpc('read', kwargs, duration, self.read_errors)
            response = PartialResultSet(metadata=dict(
                transaction=dict(id=b'offline'), row_type=dict(
                    fields=[dict(name='body', type=dict(code='STRING'))])))
            for row in self.rows:
                response._pb.values.add(string_value=row)
            return iter([response])

        def begin(self, **kwargs):
            self.rpc('begin', kwargs, .45, self.begin_errors)
            return Transaction(id=b'offline')

        def rollback(self, **kwargs):
            self.rpc('rollback', kwargs, .2, self.rollback_errors)

        def commit(self, **kwargs):
            self.rpc('commit', kwargs, self.commit_duration, self.errors)
            return CommitResponse(commit_timestamp=dt.datetime(2026, 10, 10, tzinfo=dt.UTC))

        def metadata_and_request_id(self, nth_request, attempt, metadata, span):
            return metadata, None

        def with_error_augmentation(self, *args):
            return [], nullcontext()

        def run_in_transaction(self, callback, **kwargs):
            return self.session.run_in_transaction(callback, **kwargs)

    db = Database()
    io.configure_spanner_rpc_deadlines(db)
    return db, clock, sleeps


def read_once(tx):
    return list(tx.execute_sql('SELECT 1', timeout=READ_SECONDS, retry=None))


@pytest.mark.parametrize('message', RESET_MESSAGES)
@pytest.mark.parametrize('method', ['commit', 'begin_transaction', 'rollback'])
def test_a_capped_transaction_fails_at_once_on_a_reset(sdk_database, method, message):
    """The deadline has room for the SDK's two-second sleep, and it is still
    not taken: one call, no sleep, the reset converted."""
    db, clock, sleeps = sdk_database
    {'commit': db.errors, 'begin_transaction': db.begin_errors,
     'rollback': db.rollback_errors}[method].append(InternalServerError(message+' private SQL body'))

    def callback(tx):
        if method == 'begin_transaction':
            tx.delete('tr_entities', KeySet(keys=[('kind', 'offline')]))
            return
        read_once(tx)
        if method == 'rollback':
            raise ValueError('the callback failed')

    started = clock.monotonic()
    failure = None
    try:
        with io.spanner_rpc_deadline(started+TOTAL_SECONDS, max_rpc_seconds=PER_CALL_SECONDS):
            db.run_in_transaction(callback)
    except Exception as error:
        failure = error
    # Checked first: without the conversion this shows the sleep, not merely
    # another exception.
    assert sleeps == []
    assert type(failure) is io.SpannerTransportReset
    assert failure.message == 'transport_reset' and failure.__cause__ is None
    calls, seconds = {
        'commit': ([('read', READ_SECONDS), ('commit', PER_CALL_SECONDS)], .46),
        'begin_transaction': ([('begin', PER_CALL_SECONDS)], .45),
        'rollback': ([('read', READ_SECONDS), ('rollback', PER_CALL_SECONDS)], .21),
    }[method]
    assert db.calls == calls
    assert clock.monotonic()-started == pytest.approx(seconds)
    assert io._SPANNER_RPC_MAX_SECONDS.get() is None
    assert io._SPANNER_RPC_DEADLINE.get() is None


@pytest.mark.parametrize('message', RESET_MESSAGES)
@pytest.mark.parametrize('strict', [False, True])
def test_billing_commit_still_uses_real_sdk_reset_retry(sdk_database, message, strict):
    db, clock, sleeps = sdk_database
    db.errors = [InternalServerError(message)]
    started = clock.monotonic()
    # Billing can use strict deadlines, but does not set the per-RPC cap.
    with io.spanner_rpc_deadline(started+10) if strict else nullcontext():
        assert db.run_in_transaction(lambda tx: (read_once(tx), 'billed')[1], timeout_secs=10) == 'billed'
    assert sleeps == [2]
    assert clock.monotonic()-started == pytest.approx(2.91)
    assert [timeout for name, timeout in db.calls if name == 'commit'] == pytest.approx([9.99, 7.54])


@pytest.mark.parametrize('error_type', [InternalServerError, DeadlineExceeded])
@pytest.mark.parametrize('capped', [False, True])
def test_other_commit_errors_propagate_unchanged(sdk_database, error_type, capped):
    db, clock, sleeps = sdk_database
    error = error_type('ordinary server failure')
    db.errors = [error]
    started = clock.monotonic()
    with pytest.raises(error_type) as caught:
        with (io.spanner_rpc_deadline(started+TOTAL_SECONDS, max_rpc_seconds=PER_CALL_SECONDS)
              if capped else nullcontext()):
            db.run_in_transaction(read_once, timeout_secs=10)
    assert caught.value is error
    assert sleeps == [] and len(db.calls) == 2
    assert clock.monotonic()-started == pytest.approx(.46)


@pytest.mark.parametrize('message', RESET_MESSAGES)
def test_billing_short_deadline_keeps_reset_sleep_then_rejects_retry(sdk_database, message):
    db, clock, sleeps = sdk_database
    db.errors = [InternalServerError(message)]
    started = clock.monotonic()
    failure = None
    try:
        with io.spanner_rpc_deadline(started+1.5):
            assert io._SPANNER_RPC_MAX_SECONDS.get() is None
            db.run_in_transaction(read_once, timeout_secs=1.5)
    except Exception as error:
        failure = error
    # This witness must fail if the cap guard is removed: short billing
    # deadlines deliberately retain the SDK's private two-second sleep.
    assert sleeps == [2], f'elapsed={clock.monotonic()-started:.2f}s sleeps={sleeps}'
    assert clock.monotonic()-started == pytest.approx(2.46)
    assert type(failure) is DeadlineExceeded
    assert 'transaction deadline exceeded' in failure.message
    assert [name for name, _ in db.calls] == ['read', 'commit']
    assert db.calls[-1][1] == pytest.approx(1.49)
    assert io._SPANNER_RPC_MAX_SECONDS.get() is None
    assert io._SPANNER_RPC_DEADLINE.get() is None


@pytest.mark.parametrize('message', RESET_MESSAGES)
def test_billing_without_contextvar_deadline_keeps_sdk_retry(sdk_database, message):
    db, clock, sleeps = sdk_database
    db.errors = [InternalServerError(message)]
    started = clock.monotonic()
    assert io._SPANNER_RPC_DEADLINE.get() is None
    # Call Session directly: the API wrappers are installed, but the database
    # runner does not establish a ContextVar deadline for this witness.
    db.session.run_in_transaction(read_once)
    assert sleeps == [2]
    assert clock.monotonic()-started == pytest.approx(2.91)
    assert db.calls == [('read', READ_SECONDS), ('commit', 20.), ('commit', 20.)]
    assert io._SPANNER_RPC_DEADLINE.get() is None


@pytest.mark.parametrize('method', ['commit', 'begin_transaction', 'rollback'])
@pytest.mark.parametrize('message', RESET_MESSAGES)
def test_wrapper_transport_reset_retains_no_private_error(sdk_database, method, message):
    db, clock, _ = sdk_database
    private_text = 'private SQL body and customer token'
    error = InternalServerError(message+' '+private_text)
    {'commit': db.errors, 'begin_transaction': db.begin_errors,
     'rollback': db.rollback_errors}[method].append(error)
    with io.spanner_rpc_deadline(clock.monotonic()+TOTAL_SECONDS,
                                max_rpc_seconds=PER_CALL_SECONDS):
        with pytest.raises(io.SpannerTransportReset) as caught:
            getattr(db.spanner_api, method)()
    err = caught.value
    assert err.__cause__ is None
    assert err.__context__ is None
    assert err.__suppress_context__ is True
    assert err.args == ('transport_reset',)
    for rendered in (repr(err), str(err), repr(err.args), repr(err.__dict__)):
        assert message not in rendered
        assert private_text not in rendered
        assert 'private' not in rendered


@pytest.mark.parametrize('method', ['commit', 'begin_transaction', 'rollback'])
@pytest.mark.parametrize('message', [None, 'missing', 'rst_stream',
                                    'received unexpected EOS on DATA frame from server'])
def test_wrapper_leaves_nonmatching_or_missing_reset_message_unchanged(sdk_database, method, message):
    db, clock, _ = sdk_database
    error = InternalServerError(message)
    if message == 'missing':
        del error.message
    {'commit': db.errors, 'begin_transaction': db.begin_errors,
     'rollback': db.rollback_errors}[method].append(error)
    # Exercise the wrapper directly: the upstream SDK itself assumes a string
    # message, so its checker is intentionally outside this wrapper witness.
    with io.spanner_rpc_deadline(clock.monotonic()+TOTAL_SECONDS,
                                max_rpc_seconds=PER_CALL_SECONDS):
        with pytest.raises(InternalServerError) as caught:
            getattr(db.spanner_api, method)()
    assert caught.value is error


@pytest.mark.parametrize('method', ['commit', 'begin_transaction', 'rollback'])
def test_wrapper_requires_exact_error_class_and_shared_deadline(sdk_database, method):
    db, clock, _ = sdk_database
    errors = {'commit': db.errors, 'begin_transaction': db.begin_errors,
              'rollback': db.rollback_errors}[method]

    class DerivedInternalServerError(InternalServerError):
        pass

    error = DerivedInternalServerError('RST_STREAM')
    errors.append(error)
    with io.spanner_rpc_deadline(clock.monotonic()+TOTAL_SECONDS,
                                max_rpc_seconds=PER_CALL_SECONDS):
        with pytest.raises(DerivedInternalServerError) as caught:
            getattr(db.spanner_api, method)()
    assert caught.value is error
    error = InternalServerError('RST_STREAM')
    errors.append(error)
    token = io._SPANNER_RPC_MAX_SECONDS.set(PER_CALL_SECONDS)
    try:
        assert io._SPANNER_RPC_DEADLINE.get() is None
        with pytest.raises(InternalServerError) as caught:
            getattr(db.spanner_api, method)()
        assert caught.value is error
    finally:
        io._SPANNER_RPC_MAX_SECONDS.reset(token)


def test_a_reset_read_is_left_to_the_sdk_even_under_a_cap(sdk_database):
    """Only the three calls whose reset the SDK sleeps on are converted."""
    db, clock, _ = sdk_database
    error = InternalServerError('RST_STREAM')
    db.read_errors = [error]
    with io.spanner_rpc_deadline(clock.monotonic()+TOTAL_SECONDS, max_rpc_seconds=PER_CALL_SECONDS):
        with pytest.raises(InternalServerError) as caught:
            db.spanner_api.execute_streaming_sql()
    assert caught.value is error


@pytest.mark.parametrize('operation', ['admission', 'drain_health'])
@pytest.mark.parametrize('error_type', [ServiceUnavailable, InternalServerError])
@pytest.mark.parametrize('during_iteration', [False, True])
def test_admission_snapshot_restarts_share_one_budget(
        sdk_database, monkeypatch, operation, error_type, during_iteration):
    from trusted_router import storage_gcp_async_admission as admission

    db, clock, sleeps = sdk_database
    monkeypatch.setattr(admission, '_read_failure_logs', {})
    db.snapshot = lambda: nullcontext(db.session.snapshot())
    db.read_duration = .2
    db.read_errors = [error_type('RST_STREAM private SQL parameters') for _ in range(4)]
    if during_iteration:
        original = db.query

        def query(**kwargs):
            # Exercise a reset after the RPC returned its iterator as well.
            yield from original(**kwargs)

        db.spanner_api.execute_streaming_sql = query
        db._trusted_router_rpc_deadlines = False
        io.configure_spanner_rpc_deadlines(db)
    started = clock.monotonic()
    failure = None
    try:
        if operation == 'admission':
            admission.read_admission(db, 'private-workspace')
        else:
            admission.read_health(db)
    except Exception as error:
        failure = error
    # Before the repair, the real SDK retries all four failures with a fresh
    # 500 ms budget each, consuming a full second before returning a result.
    assert clock.monotonic()-started <= .5
    assert type(failure) is DeadlineExceeded
    assert db.calls == [('read', .5), ('read', pytest.approx(.3)), ('read', pytest.approx(.1))]
    assert sleeps == []
    assert io._SPANNER_RPC_DEADLINE.get() is None
    assert io._SPANNER_RPC_MAX_SECONDS.get() is None
