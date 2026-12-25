"""Nonblocking refunds and explicitly bounded worker evidence completion."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.patience import HANG
from tests.test_async_settle_shadow import NOW, context
from tests.test_async_settle_shadow_cohort_runtime import installed, request
from tests.test_async_settle_shadow_release_accounting import BASE, CollisionGuard

# A hang guard, not a latency bound, for the waits below that end on an event
# (the request reaching finalize, the worker reaching its Port operation, the
# owner taking the lock, the request returning), so a loaded runner only makes
# them slower. At 2 s a loaded CI runner timed out before the first, cold
# authorize reached finalize, and again before the worker, which normally gets
# there about a millisecond after dispatch, reached its Port operation.
HANG_SECONDS = 30.


def reached(event, future):
    """Wait for ``event``, failing at once if ``future`` ends without setting it."""
    deadline = time.monotonic()+HANG_SECONDS
    while not event.wait(.005):
        # Each failure checks the event again: it may have been set after the
        # wait timed out.
        if future.done() and not event.is_set():
            future.result()  # Raises the request's own error, if it had one.
            pytest.fail('the request returned without reaching finalize')
        assert time.monotonic() < deadline or event.is_set(), 'hang guard'


def attempted(probe, shell):
    """Wait for the worker's Port attempt, failing at once if the worker cannot make it."""
    deadline = time.monotonic()+HANG_SECONDS
    while not probe.attempted.wait(.005):
        # The worker marks the port lost on any error, including an assertion
        # in the wrapped operation. Read every condition before the event: the
        # worker sets it before it can finish the item.
        failed = shell.port.lost.is_set()
        finished = shell.queue.unfinished_tasks == 0 or not shell.worker.is_alive()
        if probe.attempted.is_set():
            return
        if failed:
            pytest.fail('the worker failed before reaching the Port operation')
        if finished:
            pytest.fail('the worker finished its item without reaching the Port operation')
        assert time.monotonic() < deadline, 'hang guard'


def test_refund_returns_while_guard_held_and_next_admission_recovers_capacity():
    shell, _, _ = installed()
    real = shell.guard
    probe = CollisionGuard(real)
    shell.guard = probe
    try:
        assert shell.admit(128 * 1024) is None
        with ThreadPoolExecutor(max_workers=1) as pool:
            with real:
                future = pool.submit(shell.release, 128 * 1024)
                assert probe.collided.wait(HANG)
                # Evaluate while held, but always unlock before joining the
                # executor so the round-1 blocking implementation fails cleanly.
                returned = threading.Event()
                future.add_done_callback(lambda _: returned.set())
                nonblocking = returned.wait(.1)
                if nonblocking:
                    assert list(shell.refunds) == [128 * 1024]
                    # This admission, while the idle worker still cannot own
                    # the guard, must apply the entire refund before its check.
                    assert shell.admit(128 * 1024) is None
                    assert not shell.refunds
            future.result(timeout=HANG)
        assert nonblocking, 'refund waited on the request path'
        assert (shell.pending, shell.queued_bytes) == (1, 256 * 1024)
        shell.release(128 * 1024)
        assert (shell.pending, shell.queued_bytes) == (0, BASE)
    finally:
        shell.guard = real
        shell.close()
        shell.worker.join(HANG)


class PortCollision:
    """Force contention exactly at one Port operation, not at prediction capture.

    Every call is recorded exactly as made. By default it also reaches the
    real lock unchanged, so a timed wait expires on the real clock. With
    wait_timeout, a positive timeout still waits on the real lock, but for
    wait_timeout instead: the collision ends when the owner releases, not when
    a loaded runner next schedules the owner. Nonblocking and zero-timeout
    calls are never stretched, so they still fail while the owner holds.
    """
    def __init__(self, lock, *, wait_timeout=None):
        self.lock = lock
        self.wait_timeout = wait_timeout
        self.attempted = threading.Event()
        self.calls = []

    def acquire(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        self.attempted.set()
        timeout = kwargs.get('timeout')
        if (self.wait_timeout is not None and not args and type(timeout) in (int, float)
                and timeout > 0):
            kwargs = {**kwargs, 'timeout': self.wait_timeout}
        return self.lock.acquire(*args, **kwargs)

    def release(self):
        self.lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()


@pytest.mark.parametrize('operation', ['finalize', 'fold_counts', 'complete'])
def test_worker_momentary_port_collision_completes_slot(monkeypatch, operation):
    monkeypatch.setattr('time.time_ns', lambda: NOW * 10**9)
    shell, service, _ = installed()
    ctx = context()
    held, unlock = threading.Event(), threading.Event()
    real = service.lock
    # The worker's 250 ms budget is proven on the real clock by
    # test_port_wait_is_explicit_and_bounded. Here the wait is stretched, so a
    # runner stall between the attempt and the release cannot expire it.
    probe = PortCollision(real, wait_timeout=HANG_SECONDS)
    owner = None
    original = getattr(service.port, operation)
    def holder():
        with real:
            held.set()
            # Released by the test (or in finally) after the worker's attempt.
            assert unlock.wait(2*HANG_SECONDS)
    def wrapped(*args, **kwargs):
        nonlocal owner
        if owner is None:
            owner = threading.Thread(target=holder)
            owner.start()
            assert held.wait(HANG_SECONDS)
            service.lock = probe
        return original(*args, **kwargs)
    monkeypatch.setattr(service.port, operation, wrapped)
    try:
        cap, size = shell.capture_terminal(request(), ctx.body, ctx.authorization, 'settle')
        assert cap is not None
        assert shell.dispatch(shell.work, cap, size)
        attempted(probe, shell)
        # A real owner collision of at least 20 ms: the worker waits on the
        # real lock until the owner releases it.
        assert not unlock.wait(.02)
        unlock.set()
        shell.join()
        owner.join(HANG_SECONDS)
        assert not owner.is_alive()
        service.lock = real
        slot = service.journal.slot(cap.reservation)
        assert slot.body is not None and slot.completion_requested
        service.sync_fold_obligations()
        assert not service.port.fold_obligations
        service.flush(service.store.clock()+2)
        assert service.journal.days[cap.reservation.day].hwm == 1
        assert service.journal.days[cap.reservation.day].receipts == 1
        # The colliding call asked for exactly the worker's bounded wait.
        assert probe.calls[0] == ((), {'timeout': .25})
    finally:
        unlock.set()
        if owner is not None:
            owner.join(HANG_SECONDS)
        service.lock = real
        shell.close()
        shell.worker.join(HANG_SECONDS)


@pytest.mark.parametrize('worker', [False, True])
def test_port_wait_is_explicit_and_bounded(worker):
    from tests.test_async_settle_shadow_observation import event_for
    shell, service, _ = installed()
    real = service.lock
    probe = PortCollision(real)
    try:
        reservation = service.port.reserve(NOW * 1000000)
        event = event_for(reservation)
        service.lock = probe
        def call():
            started = time.perf_counter()
            result = (service.port.finalize(reservation, event, worker=True) if worker else
                      service.port.finalize(reservation, event))
            return result, time.perf_counter()-started
        with ThreadPoolExecutor(max_workers=1) as pool:
            with real:
                result, elapsed = pool.submit(call).result(timeout=HANG)
                assert result is None  # Still held: timeout never invents a receipt.
        assert elapsed < .75
        if worker:
            assert elapsed >= .2
            assert probe.calls == [((), {'timeout': .25})]
        else:
            assert elapsed < .1
            assert probe.calls == [((), {'blocking': False})]
        assert service.journal.slot(reservation).body is None
    finally:
        service.lock = real
        shell.close()
        shell.worker.join(HANG)


@pytest.mark.parametrize('replay', [False, True])
def test_unexposed_authorize_hands_finalization_to_worker(monkeypatch, replay):
    import copy

    from tests.test_async_settle_shadow_cohort import additions
    from tests.test_async_settle_ticket import endpoint
    from trusted_router.async_settle_shadow_v2_evidence import EVENT
    from trusted_router.schemas import GatewayAuthorizeRequest

    monkeypatch.setattr('time.time_ns', lambda: NOW * 10**9)
    shell, service, _ = installed()
    ctx = context()
    body = GatewayAuthorizeRequest(api_key_hash='key-v1', model=ctx.authorization.model_id,
        route_type='chat.completions', stream=False, requested_parameters=[])
    req = request([('X-TR-Settlement-Shadow-Policy', 'shadow-v2')])
    held, unlock = threading.Event(), threading.Event()
    # The worker is parked on the gate until the owner has released the lock,
    # so its 250 ms lock wait for the handed-off finalization never races the
    # owner. (test_worker_momentary_port_collision_completes_slot covers that
    # wait under contention.) Each side's lock mode is asserted instead: the
    # request never waits, the worker waits a bounded time.
    parked, gate, opened = threading.Event(), threading.Event(), []
    def park():
        parked.set()
        # Longer than every wait the test makes before opening it, which
        # together come to 3*HANG_SECONDS.
        opened.append(gate.wait(4*HANG_SECONDS))
    real = service.lock
    probe = PortCollision(real)
    owner = None
    original = service.port.finalize
    results = []
    shell.startup_attempt_result = lambda reservation, result: results.append(result)
    def holder():
        with real:
            held.set()
            # Released only after the request has returned (or in finally).
            assert unlock.wait(2*HANG_SECONDS)
    def wrapped(*args, **kwargs):
        nonlocal owner
        if owner is None:
            owner = threading.Thread(target=holder)
            owner.start()
            assert held.wait(HANG_SECONDS)
            service.lock = probe
        return original(*args, **kwargs)
    try:
        if replay:
            shell.authorize_http(req, body, ctx.authorization, additions(), [endpoint()],
                typed=True, federated=False, replay=False)
            shell.join()
        monkeypatch.setattr(service.port, 'finalize', wrapped)
        values = additions()
        before = copy.deepcopy(values)
        # A blocking put, unlike dispatch's put_nowait, which refuses whenever
        # the worker holds the queue's mutex. Once parked, the worker stays off
        # that mutex until the gate opens, so the request's own hand-off cannot
        # collide with it.
        shell.queue.put((park, ()), timeout=HANG_SECONDS)
        assert parked.wait(HANG_SECONDS), 'hang guard'
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                future = pool.submit(shell.authorize_http, req, body, ctx.authorization, values, [endpoint()],
                    typed=True, federated=False, replay=replay)
                reached(held, future)
                # The request completes while the owner still holds the exact
                # lock: the owner releases it only after this returns, so a
                # request that waited on the lock fails at the hang guard.
                future.result(timeout=HANG_SECONDS)
                assert values == before and 'billing_shadow_binding' not in values
                slot = service.journal.pages[-1].slots[-1]
                assert slot.body is None
            except BaseException:
                gate.set()  # Free the worker before the pool joins, should the request wait on it.
                raise
            finally:
                unlock.set()  # Before the pool joins a request that may be waiting.
        owner.join(HANG_SECONDS)
        assert not owner.is_alive()
        # The request's own lock attempts, all made before the gate opens.
        request_calls = list(probe.calls)
        assert request_calls and all(kwargs == {'blocking': False} for _, kwargs in request_calls)
        gate.set()
        shell.join()
        assert opened == [True]
        service.lock = real
        # The worker's: the handed-off finalization, the fold and the completion.
        worker_calls = probe.calls[len(request_calls):]
        assert len(worker_calls) == 3 and all(kwargs == {'timeout': .25} for _, kwargs in worker_calls)
        assert slot.body is not None and slot.completion_requested
        event = EVENT.parse(slot.body)
        assert event['phase'] == ('replay' if replay else 'authorize')
        if not replay:
            assert event['eligibility'] == 'unknown'
            assert event['diagnostic']['reason'] == 'missing_context'
        assert results[-1] == 'failed'  # No retroactive native success or exposure.
        assert service.counters[slot.reservation.day]['authorize_attempts'] == 1 + replay
        service.sync_fold_obligations()
        assert not service.port.fold_obligations
        service.flush(service.store.clock()+2)
        day = service.journal.days[slot.reservation.day]
        assert day.hwm == day.receipts == 1 + replay
        assert not service.journal.pages
        assert values == before
        assert (shell.pending, shell.queued_bytes) == (0, BASE)
    finally:
        unlock.set()
        gate.set()
        if owner is not None:
            owner.join(HANG_SECONDS)
        service.lock = real
        shell.close()
        shell.worker.join(HANG_SECONDS)


@pytest.mark.parametrize('failure', ['invalid_event', 'sealing'])
def test_worker_authorize_recovery_cannot_bypass_receipt_validation(failure):
    from tests.test_async_settle_shadow_cohort import inputs
    from tests.test_async_settle_shadow_observation import event_for

    shell, service, _ = installed()
    try:
        value = inputs()
        value.reservation = service.port.reserve(NOW * 1000000)
        value.event = event_for(value.reservation)
        if failure == 'invalid_event':
            value.event['v'] = 99
        else:
            service.journal.days[value.reservation.day].sealing = True
        size = 4096
        assert shell.admit(size) is None
        assert shell.dispatch(shell.input_work, value, False, size)
        shell.join()
        slot = service.journal.slot(value.reservation)
        assert slot.body is None and not slot.completion_requested
        assert service.journal.days[value.reservation.day].hwm == 0
        assert service.port.lost.is_set() and not service.port.fold_obligations
        assert (shell.pending, shell.queued_bytes) == (0, BASE)
    finally:
        shell.close()
        shell.worker.join(HANG)
