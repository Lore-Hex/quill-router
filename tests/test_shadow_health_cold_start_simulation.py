"""The lock-modelling simulator's own model, and real publishers run on it.

tests/shadow_health_cold_start_simulation.py is a helper module: its name has
no test_ prefix, so pytest never collected the tests it used to hold. They
live here now. The first four check the simulator itself (FIFO locks without
reader barging, a shared lock held through its Rollback RPC, an upgrade
deadlock aborting the younger transaction through the real claim wrapper, the
fake SDK's retry backoff), which the claim-contention and health simulations
rely on. The next check its virtual clock: the real-clock reads and bindings
it rejects, the time functions it serves, and a blocking owner callback
failing the run instead of hanging it. The rest run the real publisher and owner on it: a post-ack stall, a
pre-boundary server stamp, an injected observation-ordering fault, and three
real-thread asyncio owners for one wall-clock slot, rerun only when the host
stalled them.
"""
from __future__ import annotations

import ast
import asyncio
import ctypes
import inspect
import json
import select
import signal
import subprocess
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, contextmanager
from itertools import pairwise
from types import ModuleType, SimpleNamespace

import pytest
from google.api_core.exceptions import Aborted

from tests import steady_clock
from tests.patience import HANG
from tests.shadow_health_cold_start_simulation import (
    PUBLISH_COMMIT_SECONDS,
    START,
    Clock,
    Database,
    OffVirtualClock,
    Reader,
    VirtualTime,
    claim_intervals_ms,
    modules,
    on_virtual_clock,
    real_clock_bindings,
    real_clock_reads,
    run_workers,
    simulate_lifecycle,
)
from tests.shadow_observation_hygiene import package_hygiene  # noqa: F401
from trusted_router.async_settle_shadow_health_state import SLOT_US
from trusted_router.async_settle_shadow_v2_a1_health import (
    PUBLISHER_SLOT_TRACE,
    validate_publisher_traces,
)
from trusted_router.async_settle_shadow_v2_schema import POLICY


@pytest.fixture(autouse=True)
def every_second_counts():
    """The probes look for the very stops that the suite's clock leaves out, on
    a clock they compare with time.time and with another process's."""
    with steady_clock.every_second_counts():
        yield


def test_fifo_no_reader_barging_and_locks_last_through_empty_commit():
    storage, _ = modules()
    clock = Clock()
    db = Database(clock, storage)
    events = []
    key = ("key", "one")

    def holder():
        def callback(tx):
            db.lock(key).acquire(tx, "S")
            clock.sleep(.020)
        db.run_in_transaction(callback)
        events.append(("empty_commit_done", clock.now))

    def writer():
        clock.sleep(.005)
        def callback(tx):
            tx.mutations[key] = "written"
        db.run_in_transaction(callback)
        events.append(("writer_done", clock.now))

    def reader():
        clock.sleep(.010)
        def callback(tx):
            db.lock(key).acquire(tx, "S")
            events.append(("reader_acquired", clock.now))
        db.run_in_transaction(callback)

    run_workers(clock, holder, writer, reader)
    assert [name for name, _ in events] == ["empty_commit_done", "writer_done", "reader_acquired"]
    assert [stamp for _, stamp in events] == pytest.approx([.035, .068, .068])
    assert db.transactions[0].final_rpc == "empty_commit"
    assert not db.lock(key).shared and not db.lock(key).queue


def test_rollback_holds_shared_until_its_final_rpc_completes():
    storage, _ = modules()
    clock = Clock()
    db = Database(clock, storage)
    acquired = []
    key = ("key", "one")

    def holder():
        def callback(tx):
            db.lock(key).acquire(tx, "S")
            clock.sleep(.020)
            raise ValueError("lost")
        with pytest.raises(ValueError, match="lost"):
            db.run_in_transaction(callback)

    def writer():
        clock.sleep(.005)
        tx = Reader(db, transaction=True)
        db.lock(key).acquire(tx, "X")
        acquired.append(clock.now)
        db.release(tx)

    run_workers(clock, holder, writer)
    assert acquired == pytest.approx([.030])
    assert db.transactions[0].final_rpc == "rollback"


def test_upgrade_deadlock_aborts_younger_and_real_wrapper_reentry_does_not_read():
    storage, publisher = modules()
    clock = Clock()
    # Use valid contemporary schema timestamps for real claim() callbacks.
    clock.now = 896313600 * 2.
    on_virtual_clock(clock, storage, publisher)
    db = Database(clock, storage)
    slot = int(clock.now / 2)
    outcomes = []

    def contender(delay):
        clock.sleep(delay)
        store = storage.ObservationStore(db, clock=lambda: clock.now, wall=lambda: clock.now)
        try:
            outcomes.append(store.claim(f"boot-{round(delay*1000)}", slot, slot*2_000_000,
                                        storage.Budget(clock.now+.5, store.clock)))
        except storage.ContentionLoss:
            outcomes.append("lost")

    run_workers(clock, lambda: contender(0), lambda: contender(.001))
    assert outcomes.count(True) == outcomes.count("lost") == 1
    assert db.aborts == db.reentries == 1
    assert db.backoffs == [.010]
    assert len(db.transactions) == 3
    assert db.transactions[1].aborted  # Younger SHARED holder loses.
    assert [tx.reads for tx in db.transactions] == [1, 1, 0]
    assert db.transactions[2].final_rpc == "rollback"
    assert db.claim_commits == 2  # Both issued Commit; one was ABORTED.
    assert sum(bool(tx.mutations) and not tx.aborted for tx in db.transactions) == 1
    assert not any(lock.shared or lock.exclusive or lock.queue for lock in db.locks.values())


def test_fake_sdk_retries_callable_with_exponential_backoff_until_deadline():
    storage, _ = modules()
    clock = Clock()
    db = Database(clock, storage)
    calls = []

    def worker():
        def callback(tx):
            calls.append(clock.now)
            db.abort(tx)
            raise Aborted("forced SDK abort")
        with pytest.raises(Aborted):
            db.run_in_transaction(callback, timeout_secs=.449)

    run_workers(clock, worker)
    assert db.backoffs == [.010, .020, .040, .080, .100, .100]
    assert calls == pytest.approx([0, .010, .030, .070, .150, .250, .350])


@pytest.mark.parametrize("source, found", [
    # on_virtual_clock rebinds these.
    ("import time\ntime.monotonic()\n", []),
    ("from time import sleep\nsleep(0)\n", []),
    # Each of these would keep a real clock past it.
    ("import time as clock\n", ["line 1: import time"]),
    ("def f():\n    import time\n", ["line 2: import time"]),
    ("from time import monotonic\n", ["line 1: from time import monotonic"]),
    ("from time import sleep as nap\n", ["line 1: from time import sleep"]),
    ("def f():\n    from time import sleep\n", ["line 2: from time import sleep"]),
    ("datetime.now()\n", ["line 1: now()"]),
    ("datetime.utcnow()\n", ["line 1: utcnow()"]),
    ("date.today()\n", ["line 1: today()"]),
])
def test_real_clock_reads_flags_each_read_the_rebinding_misses(source, found):
    assert real_clock_reads(source) == found


IMPORT_TIME_CLOCKS = '''
import time
from dataclasses import dataclass, field

from trusted_router.storage_gcp_shadow_io import elapsed_clock

clock_module = time
alias = time.monotonic


def default(now=time.time):
    return now()


def keyword(*, wall=time.time_ns):
    return wall()


def _make():
    clock = time.perf_counter_ns

    def read():
        return clock()
    return read


reader = _make()


@dataclass
class Stamped:
    at: float = field(default_factory=time.perf_counter)


@dataclass(frozen=True)
class Budget:
    clock: object = elapsed_clock


class Holder:
    read = staticmethod(time.monotonic)

    @property
    def now(self, clock=time.monotonic_ns):
        return clock()

    stamp = property(time.monotonic)


def clean():
    return time.monotonic()  # Looked up when called, so on the virtual clock.
'''


def test_real_clock_bindings_finds_each_binding_made_at_import(monkeypatch):
    module = ModuleType("shadow_sim_import_time_clocks")
    monkeypatch.setitem(sys.modules, module.__name__, module)  # dataclass looks it up
    exec(compile(IMPORT_TIME_CLOCKS, module.__name__, "exec"), vars(module))  # noqa: S102 - a fixed test module
    module.time = VirtualTime(Clock())  # As on_virtual_clock rebinds it.
    assert real_clock_bindings(module) == [
        "elapsed_clock", "clock_module", "alias", "default default 0", "keyword default wall", "reader closure",
        "Stamped.__init__ closure", "Budget.clock", "Budget.__init__ default 0", "Holder.read",
        "Holder.now default 0", "Holder.stamp"]


def test_on_virtual_clock_rejects_a_copy_that_keeps_a_real_clock():
    storage, publisher = modules()
    publisher.lifecycle.started = time.monotonic  # As `started = time.monotonic` at import would.
    with pytest.raises(AssertionError, match=r"keeps real clocks: \['started'\]"):
        on_virtual_clock(Clock(), storage, publisher)


def test_virtual_time_serves_only_virtual_clocks():
    clock = Clock()
    clock.now = 5.
    virtual = VirtualTime(clock, wall=lambda: 7.)
    assert virtual.monotonic() == virtual.perf_counter() == 5.
    assert virtual.monotonic_ns() == virtual.perf_counter_ns() == 5_000_000_000
    assert (virtual.time(), virtual.time_ns()) == (7., 7_000_000_000)
    assert virtual.clock_gettime(time.CLOCK_REALTIME) == 7.
    assert virtual.clock_gettime_ns(time.CLOCK_REALTIME) == 7_000_000_000
    elapsed = [name for name in ("CLOCK_MONOTONIC", "CLOCK_MONOTONIC_RAW", "CLOCK_UPTIME_RAW",
                                 "CLOCK_BOOTTIME", "CLOCK_UPTIME") if hasattr(time, name)]
    assert "CLOCK_MONOTONIC" in elapsed
    for name in elapsed:
        assert getattr(virtual, name) == getattr(time, name)  # Constants pass through.
        assert virtual.clock_gettime(getattr(time, name)) == 5.
        assert virtual.clock_gettime_ns(getattr(time, name)) == 5_000_000_000
    # CPU time, TAI, and ids the platform does not name are not on it.
    off = [getattr(time, name) for name in ("CLOCK_PROCESS_CPUTIME_ID", "CLOCK_THREAD_CPUTIME_ID",
                                            "CLOCK_PROF", "CLOCK_TAI") if hasattr(time, name)]
    assert off
    for clock_id in [*off, 12345]:
        with pytest.raises(OffVirtualClock, match=f"clock id {clock_id} "):
            virtual.clock_gettime(clock_id)
        with pytest.raises(OffVirtualClock, match=f"clock id {clock_id} "):
            virtual.clock_gettime_ns(clock_id)
    # Every other function in time fails the run.
    served = {"sleep", "monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns",
              "time", "time_ns", "clock_gettime", "clock_gettime_ns"}
    others = [name for name, value in vars(time).items()
              if callable(value) and not name.startswith("_") and name not in served]
    assert {"process_time", "thread_time", "get_clock_info", "localtime"} <= set(others)
    for name in others:
        with pytest.raises(OffVirtualClock, match=rf"time\.{name} is not"):
            getattr(virtual, name)
    assert not hasattr(virtual, "__wrapped__")  # Private names stay AttributeErrors.


def test_virtual_time_on_a_worker_and_on_the_owner():
    clock = Clock()
    virtual = VirtualTime(clock)

    def worker():
        before = virtual.monotonic()
        virtual.sleep(1.5)  # Virtual time only.
        return before, virtual.monotonic(), virtual.time_ns()

    assert run_workers(clock, worker) == [(0., 1.5, 1_500_000_000)]
    other = Clock()
    with pytest.raises(OffVirtualClock, match="process_time"):
        run_workers(other, lambda: VirtualTime(other).process_time())
    # The owner runs the scheduler, so a blocking sleep there could never end.
    with pytest.raises(OffVirtualClock, match="on the owner"):
        virtual.sleep(0)
    with pytest.raises(OffVirtualClock, match="on the owner"):
        Clock().sleep(1)


def in_thread(function, seconds=60):
    """Run ``function`` with a hang guard; returns what it raised, or None."""
    raised = []

    def run():
        try:
            function()
        except BaseException as error:  # Reported to the test below.
            raised.append(error)
        else:
            raised.append(None)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "the run waited on workers parked on the clock"
    return raised[0]


def test_owner_failure_ends_the_parked_workers():
    """A failing owner callback stops the clock, so the executor can join its
    parked workers and the failure is reported instead of a hang."""
    clock = Clock()
    returned = []

    def run():
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(clock.worker, lambda: clock.sleep(10), index) for index in range(2)]
            with clock.condition:
                clock.condition.wait_for(lambda: clock.ready == 2 and len(clock.events) == 2)
            clock.schedule(1., lambda: clock.sleep(1))  # A blocking sleep on the owner.
            try:
                clock.run_queue()
            finally:
                returned.extend(future.result() for future in futures)

    error = in_thread(run)
    assert isinstance(error, OffVirtualClock) and "on the owner" in str(error)
    assert clock.stopped and returned == [None, None]
    assert clock.finished == clock.ready == 2


def test_a_blocking_owner_callback_fails_the_lifecycle_run():
    """The same, through the real owner: its lifecycle step for a publisher
    reply sleeps while the publisher workers are parked."""
    def patch(storage, publisher):
        lifecycle = publisher.lifecycle
        original = lifecycle._step

        def step(state, event):
            if isinstance(event, lifecycle.SlotOutcome):
                lifecycle.time.sleep(.01)  # Looked up when called: the virtual clock's sleep.
            return original(state, event)
        lifecycle._step = step

    error = in_thread(lambda: simulate_lifecycle(slots=10, warm=True, patch=patch))
    assert isinstance(error, OffVirtualClock) and "on the owner" in str(error)


def test_post_ack_stall_crosses_boundary_as_missed_not_released():
    result = simulate_lifecycle(slots=70, warm=True, post_ack_probability=1.)
    assert result["post_ack_stalls"] > 0
    assert result["previous_winner_missed"] >= .5
    assert result["previous_winner_failures"] == result["released"] == 0
    assert result["unknown_ratio"] == 0


def test_pre_boundary_server_claim_rolls_back_before_owner_validation():
    """A -5ms server stamp cannot become a published reply in these sources."""
    storage, publisher = modules()
    clock = Clock()
    clock.now = START*2.-.005
    on_virtual_clock(clock, storage, publisher, wall=lambda: clock.now+.005)
    db = Database(clock, storage)
    store = storage.ObservationStore(db, clock=lambda: clock.now, wall=lambda: clock.now+.005)
    job = publisher.lifecycle.PublisherJob(START, 1, clock.now, clock.now+.25)
    admission = SimpleNamespace(admission_lock=threading.Lock(), generation=1,
        revocation_epoch=0, admission_job=job, startup_retention=False)
    reply, = run_workers(clock, lambda: publisher.publish_cycle(store, "boot-skew",
        "us-central1", "a"*40, job, START*2_000_000, admission, True, True))
    assert reply.trace["outcome"] == "failed"
    assert reply.trace["rpc_count"] == 2  # Claim read, then Rollback.
    assert not reply.claimed and not reply.trace["unknown_outcome"]
    assert reply.trace["claim_at_ns"] is reply.trace["ack_at_us"] is None
    assert db.claim_commits == 0 and db.rows == {}
    assert db.transactions[0].final_rpc == "rollback"
    assert db.transactions[0].claim_at_ns < START*2_000_000_000
    PUBLISHER_SLOT_TRACE(reply.trace)  # Owner trace validation accepts this failure.

    published = dict(reply.trace, outcome="published", claim_at_ns=START*2_000_000_000,
        observed_at_ns=START*2_000_000_000+50_000_000,
        publisher_heartbeat_ns=START*2_000_000_000+50_000_000,
        ack_at_us=START*2_000_000+150_000, body_sha256="a"*64)
    PUBLISHER_SLOT_TRACE(published)
    published["claim_at_ns"] -= 1_000_000
    with pytest.raises(ValueError, match="a1-server-slot"):
        PUBLISHER_SLOT_TRACE(published)


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_injected_observation_ordering_fault(caplog, warm):
    """Injected negative control, NOT a derivation of the production reversal."""
    result = simulate_lifecycle(warm=warm, injected_ordering_fault=True)
    diagnostics = [r.getMessage() for r in caplog.records
                   if r.msg.startswith("shadow_v2_publisher_reply_rejected")]
    rules = {message.split("exception_message=", 1)[1].split(" ", 1)[0]
             for message in diagnostics}
    # Captured: pytest shows it only when an assertion below fails.
    print(json.dumps(dict(scenario="injected_observation_ordering_fault",
        warm=warm, rejection_rules=sorted(rules), **result)))
    assert result["injected_reversals"] > 0
    assert result["injected_gap_max_ms"] < 30
    assert not diagnostics and result["invalid_reply_releases"] == 0
    assert result["rate"] >= .95
    assert result["unknown_ratio"] <= .01
    assert result["max_60_slot_commits"] <= 1.1
    assert result["max_60_slot_commits_including_warmup"] <= 1.1
    assert result["median_incumbency_streak"] >= 50
    assert 0 <= result["max_published_observation_ms"] <= 250
    assert 0 < result["bound_wait_max_ms"] <= 40
    assert result["max_published_cycle_ms"] <= 500


def test_claim_intervals_put_the_ack_on_the_server_clock():
    """The claim and observation are server stamps, the ack the boot's local
    wall. A boot whose wall runs 55 ms ahead stamps an ack 206 ms after its
    claim as 261 ms, past the bound, until its offset is applied; one 55 ms
    behind would hide a 55 ms delay. A slower publish commit moves the ack
    bound by the difference."""
    claim = START*2_000_000_000

    def published(boot, ack_ms, observed_ms=53):
        return dict(outcome="published", boot=boot, claim_at_ns=claim,
                    observed_at_ns=claim+observed_ms*1_000_000, ack_at_us=(claim+ack_ms*1_000_000)//1000)

    ahead = published("ahead", 206+55)
    lost = dict(ahead, outcome="lost_claim", observed_at_ns=None, ack_at_us=None)  # Not published: ignored.
    assert claim_intervals_ms([ahead, lost], bounded=True, offsets={"ahead": -.055}) == dict(
        max_published_claim_to_observation_ms=53., max_published_claim_to_ack_ms=206.)
    with pytest.raises(AssertionError, match=r"claim to ack \(ms\): \[261\.0\]"):
        claim_intervals_ms([ahead], bounded=True)
    behind = published("behind", 261-55)
    assert claim_intervals_ms([behind], bounded=True)["max_published_claim_to_ack_ms"] == 206.
    with pytest.raises(AssertionError, match=r"claim to ack \(ms\): \[261\.0\]"):
        claim_intervals_ms([behind], bounded=True, offsets={"behind": .055})
    # A publish commit 50 ms slower than the fake's raises the ack bound to 310 ms.
    slow = published("ahead", 300+55)
    assert claim_intervals_ms([slow], bounded=True, offsets={"ahead": -.055},
        publish_commit_seconds=PUBLISH_COMMIT_SECONDS+.05)["max_published_claim_to_ack_ms"] == 300.
    with pytest.raises(AssertionError, match=r"claim to ack \(ms\): \[300\.0\]"):
        claim_intervals_ms([slow], bounded=True, offsets={"ahead": -.055})
    with pytest.raises(AssertionError, match=r"claim to observation \(ms\): \[101\.0\]"):
        claim_intervals_ms([published("ahead", 206+55, observed_ms=101)], bounded=True, offsets={"ahead": -.055})
    # Unbounded runs only report.
    assert claim_intervals_ms([slow], bounded=False)["max_published_claim_to_ack_ms"] == 355.


def test_claim_bounds_pass_a_late_owner():
    """A warm incumbent that ticks 100 ms late observes 100 ms later, with the
    same claim-to-observation and claim-to-ack intervals, so the bounds each
    virtual run asserts pass it. Warm, so no cold-start stagger is involved."""
    prompt = simulate_lifecycle(n=2, warm=True, slots=70, fixed_rpc_costs=True)
    late = simulate_lifecycle(n=2, warm=True, slots=70, fixed_rpc_costs=True, tick_offset_seconds=.1)
    assert prompt["rate"] == late["rate"] == 1
    for key in ("max_published_claim_to_observation_ms", "max_published_claim_to_ack_ms"):
        assert late[key] == pytest.approx(prompt[key], abs=.001)
    assert late["max_published_observation_ms"] == pytest.approx(prompt["max_published_observation_ms"]+100)


# Every real-thread attempt is asserted on. A correctness failure is raised
# at once; only lost progress on a stalled host is rerun (see
# real_threads_asyncio_owner). Two harness-only probes, an event-loop
# task and an OS thread, sleep STALL_PROBE_SECONDS at a time (the owners' own
# loop cadence) and record how late they wake; neither touches a service or
# the database. A wake later than STALL_LATE_SECONDS is a stall. Earlier ones
# are timer slack: thread sleeps on macOS wake about 5 ms late, idle or loaded,
# and on Linux far less.
#
# Only the thread probe decides. It just sleeps, so it loses time only to the
# host or to a thread holding the GIL in C, as a GC pass does; both stall the
# workers too, and both show on the loop probe as well. Time lost on the loop
# probe alone means the loop thread itself was blocked, in owner code or a
# GIL-releasing call, which points at the product: that failure is raised,
# even when the run overran its last slot, since a blocked loop thread is what
# overran it.
#
# If every attempt lost progress that way, the thread probe alone cannot clear the
# product, since threads in this process holding the GIL delay it too. A
# sleeper in a process of its own (HostProbe) only the host can delay, so the
# test is skipped as inconclusive only if that sleeper also lost more than the
# budget in every attempt; otherwise it fails.
#
# The budget sits well inside the healthy margin. The winning observation
# must be stamped within 250 ms of the boundary, after the winner's own claim
# read and its claim transaction (a read and a commit): about 90 ms after the
# boundary on macOS, where every sleep wakes about 5 ms late. Other owners'
# snapshot reads run alongside it (see RealDatabase). The budget covers the
# whole window, not just its start: the winner's cycle must finish within
# 500 ms of its admission, and its publish commit ends about 285 ms after the
# boundary.
STALL_ATTEMPTS = 3
STALL_PROBE_SECONDS = .01
STALL_LATE_SECONDS = .01
STALL_BUDGET_SECONDS = .03


class HostStallWarning(UserWarning):
    """A real-thread attempt lost progress while the host stalled it, so it was discarded."""


def host_sampler(ready, monotonic, interval, started=lambda: None):
    """Sample like the thread probe until ``ready(interval)`` is true: HostProbe's process runs this.

    Each wake's lateness is measured from the previous wake, so a stop at any
    instant after the first reading is counted. The last wake, the one that
    sees ``ready``, is recorded too.
    """
    wakes, last = [], monotonic()
    started()
    while True:
        stopped = ready(interval)
        woke = monotonic()
        wakes.append((woke, woke-last-interval))
        last = woke
        if stopped:
            return wakes


HOST_PROBE = inspect.getsource(host_sampler) + f"""
import select, sys, time
wakes = host_sampler(lambda timeout: select.select([sys.stdin], [], [], timeout)[0], time.monotonic,
                     {STALL_PROBE_SECONDS!r}, started=lambda: print("sampling", flush=True))
print(repr(wakes))
"""


class HostProbe:
    """A sleeper in a process of its own, which only the host can make wake late.

    Its monotonic clock is the system's, and so is this process's, less the
    stops that tests/steady_clock.py left out before the test: stop() takes
    those off its wakes, so they are counted from the same boundary. Closing its
    stdin stops it.
    """

    def __init__(self):
        self.process = subprocess.Popen(  # noqa: S603 - this interpreter and a fixed script
            [sys.executable, "-I", "-c", HOST_PROBE], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            # Hang guard on its start, which ends when it prints.
            assert select.select([self.process.stdout], [], [], 30)[0], "the host probe did not start"
            assert self.process.stdout.readline() == "sampling\n"
        except BaseException:
            self.close()
            raise

    def stop(self):
        """Its wakes; it is stopped and reaped whatever happens."""
        try:
            out, _ = self.process.communicate(timeout=HANG)
        finally:
            self.close()
        behind = steady_clock.left_out()
        return [(woke-behind, late) for woke, late in ast.literal_eval(out)]

    def close(self):
        """Kill and reap it if it still runs, and close its pipes; safe to repeat."""
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe is not None and not pipe.closed:
                try:
                    pipe.close()
                except BrokenPipeError:
                    pass  # The stdin of a killed probe.


async def stop_probes(probe, host):
    """Stop the in-process probes, then the host sleeper off the event loop.

    The sleeper's stop blocks in communicate(); on the loop thread while the
    loop probe still sampled, that would count as time the loop lost. Its
    wakes become the probe's ``host`` series.
    """
    await probe.stop()
    probe.wakes["host"] = await asyncio.to_thread(host.stop)


class StallProbe:
    """When an idle event-loop task and an idle thread woke, and how late.

    Tests of the probe itself pass ``start=False`` and drive the samplers on
    scripted clocks, or replace a wake list before calling ``start``.
    """

    def __init__(self, *, start=True):
        self.wakes = {"loop": [], "thread": []}  # (monotonic wake time, seconds late)
        self.since = float("-inf")
        self.done = threading.Event()
        self.task = self.thread = None
        if start:
            self.start()

    def start(self):
        self.task = asyncio.create_task(self.watch_loop())
        self.thread = threading.Thread(target=self.watch_thread, daemon=True)
        self.thread.start()

    # Each wake's lateness is measured from the previous wake, as host_sampler
    # measures it, so a stop between reading one wake and starting the next
    # sleep is counted too. The loop sampler checks ``done`` before each sleep:
    # stop() sets it on the same event loop, so only while this task sleeps,
    # and the wake that ends that sleep is still recorded.
    async def watch_loop(self, monotonic=time.monotonic, sleep=asyncio.sleep):
        last = monotonic()
        while not self.done.is_set():
            await sleep(STALL_PROBE_SECONDS)
            woke = monotonic()
            self.wakes["loop"].append((woke, woke-last-STALL_PROBE_SECONDS))
            last = woke

    def watch_thread(self, monotonic=time.monotonic, wait=None):
        """Wake every probe interval until ``done``, then once more, like host_sampler.

        ``done`` can be set at any instant on this thread, even while the host
        has stopped it after it read a wake, so it is checked only after the
        next wake is recorded: a stop that ran past the end of the run still
        counts. Waiting on ``done`` also ends the last wait at once. ``wait``
        is ``done.wait`` unless a test scripts it.
        """
        wait = self.done.wait if wait is None else wait
        last = monotonic()
        while True:
            stopped = wait(STALL_PROBE_SECONDS)
            woke = monotonic()
            self.wakes["thread"].append((woke, woke-last-STALL_PROBE_SECONDS))
            last = woke
            if stopped:
                return

    async def sleep_until(self, boundary, *, clock=None):
        """Sleep until the wall-clock ``boundary``; only wakes from then on count.

        The run's boundary wait goes through here, so the instant the summary
        counts from is the one the run actually waited for. asyncio times the
        sleep on the monotonic clock, and while NTP slews the wall clock it can
        end a few milliseconds before the wall-clock boundary, starting the
        owners in the previous slot; so wait out any remainder, but never more
        than 50 ms past the boundary on the monotonic clock, so a wall clock
        stepped back cannot stretch the wait. A test of the wait itself passes
        ``clock``, with ``time``, ``monotonic`` and an async ``sleep``.
        """
        wall, mono, sleep = ((time.time, time.monotonic, asyncio.sleep) if clock is None
                             else (clock.time, clock.monotonic, clock.sleep))
        self.since = mono()+boundary-wall()
        while (left := min(boundary-wall(), self.since+.05-mono())) > 0:
            await sleep(left)

    async def stop(self):
        self.done.set()
        if self.task is not None:
            await self.task  # Its last wake still counts.
            self.thread.join()

    def summary(self, **kwargs):
        return stall_summary(self.wakes, since=self.since, **kwargs)


def stall_summary(wakes, *, since, overran=False, start_late=0., stop_late=0.):
    """Why the host stalled an attempt; no reasons means it did not (see above).

    Only wakes at or after ``since``, the slot boundary, count: a stall that
    spans the boundary wakes after it. ``since`` has no default, so a run
    cannot summarize its probe without saying where to count from; the real
    run uses StallProbe.summary, which counts from the boundary it waited for.
    ``host_stalled`` says that a ``host`` series, HostProbe's wakes, also lost
    more than the budget. ``overran`` is reported, not a reason: a run that
    stopped after its last slot was stalled only if the thread probe says so.
    """
    late = {name: [lag for woke, lag in samples if woke >= since] for name, samples in wakes.items()}
    lost = {name: round(sum(lag for lag in lags if lag > STALL_LATE_SECONDS), 3)
            for name, lags in late.items()}
    reasons = [f"thread_probe_lost_{lost['thread']}s"] if lost["thread"] > STALL_BUDGET_SECONDS else []
    return dict(reasons=reasons, lost_seconds=lost, overran=overran,
                loop_only=lost["loop"] > STALL_BUDGET_SECONDS >= lost["thread"],
                host_stalled=lost.get("host", 0) > STALL_BUDGET_SECONDS,
                start_late_seconds=round(start_late, 3), stop_late_seconds=round(stop_late, 3),
                max_wake_late_seconds=round(max([0., *late["loop"], *late["thread"]]), 3))


LOOP_ONLY_NOTE = ("only the event loop lost time, so the loop thread itself was blocked "
                  "(owner code or a GIL-releasing call), not the host")


@pytest.mark.asyncio
async def test_real_threads_asyncio_owner_smoke(caplog):
    # One slot suffices: three real workers can claim, publish, lose and deliver
    # to each owner in that slot.
    await real_threads_asyncio_owner(caplog, slots=1)


def canned_attempt(attempt, *, loop=0., thread=0., host=0., overran=False, fails=False, breaks=False):
    """An attempt with these probe losses, classified by stall_summary, in no real time.

    ``fails`` makes its progress check fail, ``breaks`` its correctness check.
    """
    wakes = {"loop": [(1., loop)], "thread": [(1., thread)], "host": [(1., host)]}
    return SimpleNamespace(result=dict(attempt=attempt, stall=stall_summary(wakes, since=float("-inf"), overran=overran)),
                           fails=fails, breaks=breaks)


STALLED, LOOP_ONLY, FAILS, BREAKS = dict(loop=.3, thread=.3), dict(loop=.3), dict(fails=True), dict(breaks=True)
CONFIRMED = dict(STALLED, host=.3, fails=True)
N = STALL_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.parametrize("script, raises, runs, warned", [
    pytest.param([dict(STALLED, **FAILS), {}], None, 2, 1, id="stalled_progress_failure_then_clean"),
    pytest.param([STALLED, FAILS], None, 1, 0, id="stalled_pass_is_accepted"),
    pytest.param([FAILS, {}], AssertionError, 1, 0, id="clean_progress_failure_is_not_rerun"),
    pytest.param([dict(STALLED, **BREAKS), {}], AssertionError, 1, 0, id="correctness_failure_on_a_stall_is_not_rerun"),
    pytest.param([dict(CONFIRMED, **BREAKS), {}], AssertionError, 1, 0,
                 id="correctness_failure_on_a_confirmed_stall_is_not_rerun"),
    pytest.param([dict(STALLED, **FAILS), dict(CONFIRMED, **BREAKS), {}], AssertionError, 2, 1,
                 id="correctness_failure_after_a_rerun_is_raised"),
    pytest.param([CONFIRMED]*N, pytest.skip.Exception, N, N, id="progress_lost_on_a_confirmed_stall_every_time"),
    pytest.param([dict(STALLED, **FAILS)]*N, pytest.fail.Exception, N, N, id="progress_lost_on_unconfirmed_stalls"),
    pytest.param([CONFIRMED]*(N-1)+[dict(STALLED, **FAILS)], pytest.fail.Exception, N, N,
                 id="one_unconfirmed_attempt_fails_the_test"),
    pytest.param([dict(LOOP_ONLY, **FAILS), {}], AssertionError, 1, 0, id="loop_only_loss_is_asserted"),
    pytest.param([dict(LOOP_ONLY, overran=True, **FAILS), {}], AssertionError, 1, 0,
                 id="loop_only_overrun_is_asserted"),
    pytest.param([dict(LOOP_ONLY, host=.3, **FAILS), {}], AssertionError, 1, 0,
                 id="host_loss_without_thread_loss_is_asserted"),
])
async def test_real_threads_asyncio_owner_reruns_only_lost_progress(
        monkeypatch, caplog, script, raises, runs, warned):
    """The retry policy, on canned attempts. Correctness is asserted on every
    attempt and never rerun; only lost progress on a stalled host is. Running
    out of attempts is inconclusive only when another process confirms each
    stall.

    Where a script has an attempt after the one that must decide, that attempt
    has the opposite outcome, so a policy that went on to it would change the
    result.
    """
    module = sys.modules[__name__]
    ran, correctness, progress = [], [], []

    async def run(caplog, *, slots, attempt, stall=None):
        ran.append(attempt)
        return canned_attempt(attempt, **script[attempt-1])

    def check_invariants(run):
        correctness.append(run.result["attempt"])
        assert not run.breaks, "canned correctness failure"

    def check_progress(run):
        progress.append(run.result["attempt"])
        assert not run.fails, "canned progress failure"

    monkeypatch.setattr(module, "real_threads_asyncio_run", run)
    monkeypatch.setattr(module, "check_real_threads_invariants", check_invariants)
    monkeypatch.setattr(module, "check_real_threads_progress", check_progress)
    # Every outcome is caught, skip included: pytest.raises(pytest.fail.Exception)
    # lets a skip through, which would report a policy that skips instead of
    # failing as a skipped test rather than a failed one.
    outcome = None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            final, discarded = await real_threads_asyncio_owner(caplog, slots=1)
        except (Exception, pytest.skip.Exception, pytest.fail.Exception) as error:
            outcome = error
    if raises is None:
        assert outcome is None, f"expected an accepted attempt, got {outcome!r}"
        assert final.result["attempt"] == runs and len(discarded) == runs-1
    else:
        assert isinstance(outcome, raises), f"expected {raises.__name__}, got {outcome!r}"
        notes = "".join(getattr(outcome, "__notes__", [str(outcome)]))
        if script[runs-1].get("breaks"):
            assert "a correctness failure, never rerun" in notes
        if script[0].get("loop") and not script[0].get("thread"):
            assert LOOP_ONLY_NOTE in notes
    assert ran == correctness == list(range(1, runs+1))
    # Progress is checked only once correctness has passed.
    assert progress == [attempt for attempt in ran if not script[attempt-1].get("breaks")]
    stalls = [str(w.message) for w in caught if issubclass(w.category, HostStallWarning)]
    assert len(stalls) == warned


class ScriptedSleeps:
    """A monotonic clock that moves only when slept on: each sleep wakes later
    by the next scripted lag, and the last one stops the probe."""

    def __init__(self, probe, *lags):
        self.now, self.probe, self.lags = 64., probe, list(lags)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds+self.lags.pop(0)
        if not self.lags:
            self.probe.done.set()

    async def async_sleep(self, seconds):
        self.sleep(seconds)

    def wait(self, seconds):
        """As the probe's ``done.wait``: at once if the probe is stopped, else a
        sleep; either way, whether it is stopped."""
        if not self.probe.done.is_set():
            self.sleep(seconds)
        return self.probe.done.is_set()


QUIET = [.002]*20


@pytest.mark.asyncio
@pytest.mark.parametrize("loop, thread, lost, reasons, loop_only", [
    pytest.param([.002, .15, .002], QUIET, {"loop": .15, "thread": 0}, [], True, id="blocked_loop"),
    pytest.param([.002, .15, .002], [.002, .15, .002], {"loop": .15, "thread": .15}, ["thread_probe_lost_0.15s"],
                 False, id="gil_held_or_host_stall"),
    pytest.param([.009]*20, [.009]*20, {"loop": 0, "thread": 0}, [], False, id="timer_slack_is_not_a_stall"),
    pytest.param(QUIET, [.02, .002, .02], {"loop": 0, "thread": .04}, ["thread_probe_lost_0.04s"], False,
                 id="late_wakes_add_up_past_the_budget"),
    pytest.param(QUIET, [.02, .002, .002], {"loop": 0, "thread": .02}, [], False, id="one_late_wake_within_budget"),
])
async def test_stall_probe_samplers_on_scripted_sleeps(loop, thread, lost, reasons, loop_only):
    """Each sampler records how late each scripted sleep woke, and the summary
    classifies the attempt, with no real time involved."""
    watch = StallProbe(start=False)
    clock = ScriptedSleeps(watch, *thread)
    watch.watch_thread(clock.monotonic, clock.wait)
    watch.done.clear()
    clock = ScriptedSleeps(watch, *loop)
    await watch.watch_loop(clock.monotonic, clock.async_sleep)
    assert [lag for _, lag in watch.wakes["thread"]] == pytest.approx(thread)
    assert [lag for _, lag in watch.wakes["loop"]] == pytest.approx(loop)
    assert watch.wakes["loop"][-1][0] == pytest.approx(64+len(loop)*STALL_PROBE_SECONDS+sum(loop))
    summary = watch.summary()
    assert summary["lost_seconds"] == lost
    assert summary["reasons"] == reasons and summary["loop_only"] == loop_only


@pytest.mark.asyncio
async def test_stall_probe_samplers_count_a_stop_between_sleeps():
    """A host that stops a sampler after it reads one wake and before its next
    sleep starts makes the next wake that much late: each wake is measured from
    the one before, as HostProbe's sampler measures it. The scripted clock moves
    only when slept on, or here when the first wake is recorded."""
    watch = StallProbe(start=False)
    for name in ("thread", "loop"):
        clock = ScriptedSleeps(watch, .002, .002, .002)

        def stop(wakes, clock=clock):
            if len(wakes) == 1:
                clock.now += .15  # Stopped right after the first wake was read.
        watch.wakes[name] = WakeLog(stop)
        watch.done.clear()
        if name == "thread":
            watch.watch_thread(clock.monotonic, clock.wait)
        else:
            await watch.watch_loop(clock.monotonic, clock.async_sleep)
        assert [lag for _, lag in watch.wakes[name]] == pytest.approx([.002, .152, .002])
    summary = watch.summary()
    assert summary["lost_seconds"] == {"loop": .152, "thread": .152}
    assert summary["reasons"] == ["thread_probe_lost_0.152s"] and not summary["loop_only"]


def test_thread_probe_counts_a_stop_that_runs_past_the_end():
    """The host stops the thread probe right after it reads a wake, and the run
    ends meanwhile: teardown sets ``done`` before the probe resumes. The probe
    still records that last interval, as the loop probe and HostProbe's sampler
    do, so the attempt reads as a stalled host, which is rerun, and not as a
    blocked loop, which fails at once."""
    watch = StallProbe(start=False)
    clock = ScriptedSleeps(watch, .002, .002, .002)

    def stop_past_the_end(wakes):
        if len(wakes) == 1:
            clock.now += .15  # Stopped right after the first wake was read,
            watch.done.set()  # and the run ended meanwhile.
    watch.wakes["thread"] = WakeLog(stop_past_the_end)
    watch.watch_thread(clock.monotonic, clock.wait)
    # The next wait returned at once, as done.wait does once done is set.
    assert [lag for _, lag in watch.wakes["thread"]] == pytest.approx([.002, .15-STALL_PROBE_SECONDS])
    watch.wakes["loop"] = [(64.012, .002), (64.172, .15)]  # Asleep through the same stop.
    summary = watch.summary()
    assert summary["lost_seconds"] == {"loop": .15, "thread": .14}
    assert summary["reasons"] == ["thread_probe_lost_0.14s"] and not summary["loop_only"]


class WakeLog(list):
    """A probe's wake list that calls ``on_wake`` with itself after each wake."""

    def __init__(self, on_wake):
        super().__init__()
        self.on_wake = on_wake

    def append(self, wake):
        super().append(wake)
        self.on_wake(self)


async def recorded(wakes, instant):
    """Wait until a probe has recorded a wake at or after ``instant``, under a hang guard."""
    async with asyncio.timeout(HANG):
        while not any(woke >= instant for woke, _ in list(wakes)):
            await asyncio.sleep(.005)


@pytest.mark.asyncio
async def test_stall_probe_threads_on_the_real_host():
    """Real threads, and nothing a slow host can fail: each check is a wait that
    an event ends, or a lateness that load only adds to.

    While the loop thread blocks in a GIL-releasing wait, the thread probe keeps
    waking: the wait ends only after it has woken three times, so a thread probe
    that the loop could stall would hang to the guard. A GIL held in C, as a GC
    pass holds it, stops the thread probe for the whole call.
    """
    libc = ctypes.PyDLL(None)  # PyDLL calls keep the GIL held.
    sampling, unblock = threading.Event(), threading.Event()
    blocked_at = [float("inf")]

    def on_thread_wake(wakes):
        sampling.set()
        after = [woke for woke, _ in wakes if woke > blocked_at[0]]
        if len(after) >= 3 and after[-1]-blocked_at[0] >= .08:
            unblock.set()

    watch = StallProbe(start=False)
    watch.wakes["thread"] = WakeLog(on_thread_wake)
    watch.start()
    try:
        async with asyncio.timeout(HANG):  # Hang guard.
            while not (sampling.is_set() and watch.wakes["loop"]):
                await asyncio.sleep(.005)
        blocked_at[0] = time.monotonic()
        assert unblock.wait(HANG), "the thread probe stopped while the loop thread was blocked"
        unblocked_at = time.monotonic()
        await recorded(watch.wakes["loop"], unblocked_at)
        held_from = time.monotonic()
        libc.usleep(150_000)
        held_to = time.monotonic()
        await recorded(watch.wakes["thread"], held_to)
    finally:
        await watch.stop()
    # The loop probe slept from before the block until after it: at least 70 ms late.
    first = next(lag for woke, lag in watch.wakes["loop"] if woke >= unblocked_at)
    assert first > STALL_BUDGET_SECONDS
    # No thread wake inside the GIL-holding call: some gap that overlaps the
    # call spans all of it. (One wake can fall just before the call or just
    # after it, between the readings and the call.)
    times = [woke for woke, _ in watch.wakes["thread"]]
    gaps = [b-a for a, b in pairwise(times) if b >= held_from and a <= held_to]
    assert max(gaps) >= .14


def test_host_sampler_counts_lateness_between_wakes():
    """Scripted wakes for the sampler HostProbe's process runs: each wake's
    lateness is measured from the one before, so a stop anywhere counts."""
    clock = SimpleNamespace(now=64., lags=[.002, .15, .002, -.01])

    def ready(timeout):
        clock.now += timeout+clock.lags.pop(0)
        return not clock.lags

    wakes = host_sampler(ready, lambda: clock.now, STALL_PROBE_SECONDS)
    assert [lag for _, lag in wakes] == pytest.approx([.002, .15, .002, -.01])
    summary = stall_summary({"loop": [], "thread": [], "host": wakes}, since=float("-inf"))
    assert summary["lost_seconds"]["host"] == .15 and summary["host_stalled"]
    assert not stall_summary({"loop": [], "thread": [], "host": wakes[:1]}, since=float("-inf"))["host_stalled"]


@pytest.mark.asyncio
async def test_probes_stop_before_the_host_sleeper_which_stops_off_the_loop():
    """Teardown order, on fakes: the in-process probes stop first, then the
    host sleeper, whose blocking stop runs on another thread."""
    events, loop_thread = [], threading.get_ident()

    class Probe:
        def __init__(self):
            self.wakes = {}

        async def stop(self):
            events.append("probes")

    class Host:
        def stop(self):
            events.append(("host", threading.get_ident() != loop_thread))
            return [(1., 0.)]

    probe = Probe()
    await stop_probes(probe, Host())
    assert events == ["probes", ("host", True)]
    assert probe.wakes["host"] == [(1., 0.)]


def test_host_probe_counts_its_process_stopped():
    """A real sleeper process, stopped for 150 ms. Only lateness is asserted,
    which load only adds to."""
    host = HostProbe()
    try:
        host.process.send_signal(signal.SIGSTOP)
        try:
            time.sleep(.15)
        finally:
            host.process.send_signal(signal.SIGCONT)
        wakes = host.stop()
    finally:
        host.close()
    assert max(lag for _, lag in wakes) >= .1
    assert stall_summary({"loop": [], "thread": [], "host": wakes}, since=float("-inf"))["host_stalled"]


@pytest.mark.asyncio
async def test_stall_probe_counts_only_wakes_from_the_boundary_on():
    """Canned wakes: one before the boundary is dropped; one at it, or spanning it, counts in full.

    A wake that spans the boundary began its sleep before it and woke after it,
    so a host stall across the boundary is counted, not lost.
    """
    since = 100.
    spanning = (since+.12, .2)  # Its sleep began at since-.09.
    summary = stall_summary({"loop": [(since-.05, .3), (since, .02), spanning],
                             "thread": [(since-.001, .3), spanning, (since+.2, .002)]}, since=since)
    assert summary["lost_seconds"] == {"loop": .22, "thread": .2}
    assert summary["reasons"] == ["thread_probe_lost_0.2s"] and summary["max_wake_late_seconds"] == .2

    # The run's boundary wait sets the instant counted from, so a run cannot
    # count from anywhere else. Canned wakes replace the probe's own. A loop
    # blocked across the boundary, as a stall would, must not move it: counting
    # from the late wake instead would drop the stall's long wake. A stepped
    # clock oversleeps the boundary wait by 125 ms; binary fractions keep the
    # arithmetic exact.
    watch = StallProbe(start=False)
    clock = SteppedClock(oversleep=2**-3)
    await watch.sleep_until(clock.wall+2**-6, clock=clock)
    assert watch.since == 64+2**-6 and clock.mono == watch.since+2**-3 and clock.sleeps == [2**-6]
    watch.wakes = {"loop": [(watch.since-.05, .3)], "thread": [(watch.since-.05, .3), (watch.since+.12, .2)]}
    assert watch.summary()["lost_seconds"] == {"loop": 0, "thread": .2}


class SteppedClock:
    """Wall and monotonic clocks that move only when slept on.

    Each ``wall_lag`` entry holds the wall clock back by that much on one
    sleep, as NTP slewing or a step back would; later sleeps move both alike.
    ``oversleep`` makes the first sleep wake that much late on both clocks, as
    a blocked loop would.
    """

    def __init__(self, *wall_lag, oversleep=0.):
        self.wall, self.mono, self.wall_lag, self.sleeps = 1024., 64., list(wall_lag), []
        self.oversleep = oversleep

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        late, self.oversleep = self.oversleep, 0.
        self.mono += seconds+late
        self.wall += seconds+late-(self.wall_lag.pop(0) if self.wall_lag else 0)


@pytest.mark.asyncio
async def test_boundary_wait_ends_at_the_boundary_and_never_past_its_cap():
    """A controlled clock, so a descheduled host cannot fail it: the wait ends
    exactly at the wall-clock boundary, waits out a sleep the wall clock cut
    short, and never runs more than 50 ms past the boundary on the monotonic
    clock. The offsets are binary fractions, so the clock arithmetic is exact.
    """
    watch = StallProbe(start=False)

    clock = SteppedClock()
    await watch.sleep_until(clock.wall+2**-6, clock=clock)
    assert watch.since == clock.mono == 64+2**-6 and clock.sleeps == [2**-6]

    # A slewing wall clock ends the monotonic sleep early: wait out the rest.
    clock = SteppedClock(2**-8)
    boundary = clock.wall+2**-6
    await watch.sleep_until(boundary, clock=clock)
    assert clock.wall == boundary and clock.sleeps == [2**-6, 2**-8]

    # A wall clock stepped back half a second stops the wait at the cap.
    clock = SteppedClock(.5)
    await watch.sleep_until(clock.wall+2**-6, clock=clock)
    assert clock.sleeps == [2**-6, pytest.approx(.05)] and clock.mono == pytest.approx(watch.since+.05)


async def real_threads_asyncio_owner(caplog, *, slots, attempts=STALL_ATTEMPTS, stall=None):
    """Assert on every attempt; rerun only one whose progress a stalled host held up.

    The slots are real, so a host that stops running this process makes owners
    miss admission windows or tick past the last slot: lost progress that no
    assertion can tell from a defect. Correctness holds however late anything
    runs (see check_real_threads_invariants), so it is asserted first on every
    attempt and a failure is raised at once, stalled or not. A progress
    failure is raised too, unless the thread probe lost more than the budget;
    then it is printed and warned about, and rerun, at most ``attempts`` times
    in all. If progress failed on a stalled host in every attempt, the test is
    skipped as inconclusive only if HostProbe, a sleeper in another process,
    confirmed the stall in each; otherwise it fails.
    """
    discarded = []
    for attempt in range(1, attempts+1):
        run = await real_threads_asyncio_run(caplog, slots=slots, attempt=attempt, stall=stall)
        print(json.dumps(run.result))  # Captured: shown when the test fails.
        verdict = run.result["stall"]
        note = f" ({LOOP_ONLY_NOTE})" if verdict["loop_only"] else ""
        try:
            check_real_threads_invariants(run)
        except AssertionError as error:
            error.add_note(f"real-thread attempt {attempt}: a correctness failure, never rerun{note}")
            raise
        try:
            check_real_threads_progress(run)
        except AssertionError as error:
            if not verdict["reasons"]:
                if note:
                    error.add_note(f"real-thread attempt {attempt}: {LOOP_ONLY_NOTE}")
                raise
            failure = (str(error).splitlines() or [type(error).__name__])[0][:200]
            warnings.warn(f"real-thread attempt {attempt} lost progress on a stalled host, so it is rerun: "
                          f"{failure}: {json.dumps(verdict)}", HostStallWarning, stacklevel=2)
            discarded.append(run)
            continue
        return run, discarded
    stalls = json.dumps([run.result["stall"] for run in discarded])
    if all(run.result["stall"]["host_stalled"] for run in discarded):
        pytest.skip(f"inconclusive: each of {attempts} real-thread attempts lost progress while the host "
                    f"stalled, and a sleeper in another process confirmed each stall: {stalls}")
    pytest.fail(f"every one of {attempts} real-thread attempts lost progress on a stalled host, and a "
                f"sleeper in another process did not confirm every stall: {stalls}")


async def real_threads_asyncio_run(caplog, *, slots, attempt, stall=None):
    """Real time/delivery, with a serializable fake DB; no Spanner-lock claim.

    Read-write transactions are serialized; snapshot reads run alongside them,
    as in Spanner (see RealDatabase).

    Two-second slots are hard-coded in the contracts and cadence, so do not
    shorten them by patching constants. Only storage transport and evidence
    persistence are fake; Service.run/submit/publish/reply/accept are real.
    ``stall(attempt, loop)`` is a hook for reproducing stall shapes: it may
    schedule blocking work on the event loop just after the boundary, before
    the owners start.
    """
    from trusted_router.config import Settings

    records = len(caplog.records)
    storage, publisher = modules()
    deliveries = {}

    class RecordingService(publisher.Service):
        def publisher_reply(self, reply, *, job=None):
            deliveries.setdefault(self.journal.boot, []).append(threading.get_ident())
            return super().publisher_reply(reply, job=job)

    class RealClock:
        local = SimpleNamespace(index=0)
        sleep = staticmethod(time.sleep)

        @property
        def now(self):
            return time.time()

    class SerialLock:
        @staticmethod
        def acquire(tx, mode):
            pass  # The database mutex encloses the whole transaction.

        @staticmethod
        def release(tx):
            pass

    class RealDatabase(Database):
        """Read-write transactions run one at a time; snapshot reads take no lock.

        That is what Spanner does with a read-only snapshot: it takes no locks,
        so it neither waits for read-write transactions nor holds them up, and
        the fake's own Database.snapshot takes none either. Serializing
        snapshots behind the mutex put every owner's startup runtime-stop read
        and the followers' claim reads in front of the winner's claim and
        observation, which Spanner would serve alongside them. Transactions stay
        serialized, standing in for the row locks they contend on. A snapshot
        reader only gets one row from the dict and appends to lists, and a
        commit applies its rows in one dict update, so a read sees a commit
        whole or not at all.
        """

        def __init__(self):
            super().__init__(RealClock(), storage)
            self.mutex = threading.RLock()
            self.worker_threads = set()

        def lock(self, key):
            return SerialLock()

        @contextmanager
        def snapshot(self, *, min_read_timestamp=None):
            self.worker_threads.add(threading.get_ident())
            yield Reader(self, min_read_timestamp=min_read_timestamp)

        def run_in_transaction(self, callback, **options):
            with self.mutex:
                self.worker_threads.add(threading.get_ident())
                return super().run_in_transaction(callback, **options)

    db = RealDatabase()
    services, tasks, traces = [], [], []
    stopped_at = None
    def capture(day, trace):
        PUBLISHER_SLOT_TRACE(trace)
        traces.append(dict(trace))

    async def close_service(svc):
        svc.stopped.set()
        try:
            if svc.publisher_job is not None:
                # A hang guard, not a latency bound: the job ends with its cycle.
                await asyncio.wait_for(svc.publisher_job, HANG)
        finally:
            try:
                for executor in (svc.publisher_executor, svc.evidence_executor, svc.session_executor):
                    executor.shutdown(wait=True, cancel_futures=True)
            finally:
                await svc.runtime_stop.close()  # Its poller would outlive a discarded attempt.

    def stop_owners():
        nonlocal stopped_at
        stopped_at = time.time()
        for svc in services:
            svc.stopped.set()

    async def gather_owners():
        await asyncio.gather(*tasks)

    # Begin at an actual UTC slot boundary, with ordinary wall/monotonic clocks
    # throughout. No patched sleeps or owner-loop facsimile. The services are
    # built before the boundary, so the only work between the boundary and
    # their first ticks is starting three tasks: building them inside the
    # 250 ms admission window could make every candidate miss on a loaded
    # runner. Teardown runs from the last step registered to the first, and
    # every step runs even if one before it raised: stop the owners, stop the
    # in-process probes and then the host sleeper, wait for the owners, then
    # close each service.
    async with AsyncExitStack() as teardown:
        for _ in range(3):
            settings = Settings(environment="test", async_settle_shadow_policy=POLICY,
                async_settle_shadow_workspaces="ws", source_revision="a"*40)
            settings.async_settle_shadow_health_region = settings.effective_serving_region
            svc = RecordingService(settings, storage.ObservationStore(db))
            teardown.push_async_callback(close_service, svc)
            svc.traces.append = capture
            # This reproduction isolates publishers: no evidence persistence,
            # session-recovery transport or admission observer traffic.
            svc.next_flush = float("inf")
            services.append(svc)
        teardown.push_async_callback(gather_owners)
        # Probe from before the boundary is chosen, so a stall before it or
        # across it is seen.
        probe = StallProbe()
        teardown.push_async_callback(probe.stop)  # Safe to repeat; here in case HostProbe() fails.
        host = HostProbe()
        teardown.callback(host.close)
        teardown.push_async_callback(stop_probes, probe, host)
        # The next boundary at least half a second away.
        first_slot = int((time.time()+.5)/2)+1
        for index, svc in enumerate(services):
            svc.journal.boot = f"realtime-{index}"
            if slots == 1:
                # Use the real hash stagger, with a prompt cold candidate and
                # spaced followers. Avoid a wall-clock-dependent boot/slot hash
                # putting every smoke candidate at the observation deadline.
                candidate = 0
                while publisher.follower_stagger(svc.journal.boot, first_slot, False) != index*.09:
                    candidate += 1
                    svc.journal.boot = f"realtime-{index}-{candidate}"
        # Construction opens a UTC day before the first tick. If the wait
        # crosses midnight, the lifecycle also accounts for that day's tail.
        startup_slots = {
            svc.journal.boot: next(iter(svc.counters.values()))["started_at_us"] // SLOT_US
            for svc in services
        }
        await probe.sleep_until(first_slot*2)
        started = time.monotonic()
        if stall is not None:
            stall(attempt, asyncio.get_running_loop())
        teardown.callback(stop_owners)
        for svc in services:
            tasks.append(asyncio.create_task(svc.run()))
        start_late = time.time()-first_slot*2
        stop_at = (first_slot+slots-1)*2+.8
        await asyncio.sleep(stop_at-time.time())

    releases = [t for t in traces if t.get("release_reason") == "invalid_publisher_reply"]
    diagnostics = [r.getMessage() for r in caplog.records[records:]
                   if r.msg.startswith("shadow_v2_publisher_reply_rejected")]
    result = dict(reproduction="real_threads_asyncio", attempt=attempt, services=len(services), slots=slots,
        elapsed_seconds=round(time.monotonic()-started, 3), traces=len(traces),
        worker_threads=len(db.worker_threads), owner_deliveries={boot: len(ids) for boot, ids in deliveries.items()},
        outcomes={name: sum(t["outcome"] == name for t in traces)
                  for name in ("published", "lost_claim", "failed", "missed")},
        invalid_publisher_reply_releases=len(releases), diagnostics=diagnostics,
        stall=probe.summary(overran=stopped_at >= (first_slot+slots)*2,
                            start_late=start_late, stop_late=stopped_at-stop_at))
    return SimpleNamespace(result=result, traces=traces, db=db, services=services, deliveries=deliveries,
        startup_slots=startup_slots,
        publisher=publisher, first_slot=first_slot, slots=slots, releases=releases, diagnostics=diagnostics)


def check_real_threads_invariants(run):
    """Correctness, which holds however late the host runs anything: asserted
    on every attempt and never rerun.

    No duplicate trace, at most one publication per slot, no database call on
    the event loop's thread, replies delivered only on the owner's thread, a
    diagnostic for every rejected reply, a clean teardown, and the lifecycle
    and accounting invariants.
    """
    traces, db, services, deliveries = run.traces, run.db, run.services, run.deliveries
    publisher, releases, diagnostics = run.publisher, run.releases, run.diagnostics
    assert len(traces) == len({(t["boot"], t["slot"]) for t in traces}), "duplicate (boot, slot) traces"
    assert threading.get_ident() not in db.worker_threads, "a database call ran on the event loop's thread"
    published = [t for t in traces if t["outcome"] == "published"]
    assert len(published) == len({t["slot"] for t in published}), "two publications in one slot"
    assert len(diagnostics) >= len(releases)
    for svc in services:
        assert set(deliveries.get(svc.journal.boot, ())) <= {threading.get_ident()}, \
            "a reply delivered off the owner's thread"
        assert svc.state.job is None and not svc.publisher_worker_active.is_set()
        for predicate in (publisher.lifecycle.accounted_once, publisher.lifecycle.conservation,
                          publisher.lifecycle.lifetime_coverage):
            assert predicate(svc.state)
        for day in svc.state.days:
            rows = [t for t in traces if t["boot"] == svc.journal.boot and t["day"] == day.day]
            # A day with no trace yet (its first cycle still out) must count none.
            validate_publisher_traces(dict(svc.counters[day.day]["publisher"]), rows,
                day=day.day, boot=svc.journal.boot, first_slot=rows[0]["slot"] if rows else None,
                last_slot=rows[-1]["slot"] if rows else None)


def check_owner_slots(traces, startup_slots, first_slot, slots):
    """Check the exact owner/slot pairs, including any pre-midnight misses."""
    slots_per_day = 86_400_000_000 // SLOT_US
    midnight = first_slot - first_slot % slots_per_day
    expected = {(boot, slot) for boot in startup_slots for slot in range(first_slot, first_slot + slots)}
    prior = {(boot, slot) for boot, start in startup_slots.items() for slot in range(start, midnight)}
    assert len(traces) == len(expected) + len(prior)
    assert {(t["boot"], t["slot"]) for t in traces} == expected | prior
    for t in traces:
        if t["slot"] < first_slot:
            assert t["outcome"] == "missed" and t["rpc_count"] == 0


def test_owner_slots_across_utc_midnight():
    midnight = 898992000  # 2026-12-23 00:00 UTC, the boundary in CI run 51200502722.
    starts = {"early": midnight-2, "late": midnight-1, "today": midnight}
    current = [dict(boot=boot, slot=midnight+1, outcome="lost_claim") for boot in starts]
    previous = [dict(boot=boot, slot=slot, outcome="missed", rpc_count=0)
                for boot, start in starts.items() for slot in range(start, midnight)]
    for first in (midnight, midnight+1):
        measured = [dict(t, slot=first) for t in current]
        check_owner_slots(previous + measured, starts, first, 1)
        for bad in (previous[1:] + measured, previous + measured[:-1], previous + measured + measured[:1],
                    [dict(previous[0], outcome="published"), *previous[1:], *measured],
                    [dict(previous[0], rpc_count=1), *previous[1:], *measured],
                    [dict(previous[0], slot=midnight-3), *previous[1:], *measured]):
            with pytest.raises(AssertionError):
                check_owner_slots(bad, starts, first, 1)
    with pytest.raises(AssertionError):
        check_owner_slots([*current, dict(current[0], slot=midnight)],
                          dict.fromkeys(starts, midnight), midnight+1, 1)


def check_real_threads_progress(run):
    """Progress in the real slots, which a host that stops this process can
    hold up: every owner traced each expected slot, two or more worker
    threads reached the database, a claim committed and an owner published,
    another lost the claim, and every owner had a reply delivered."""
    traces, db, services, deliveries = run.traces, run.db, run.services, run.deliveries
    first_slot, slots = run.first_slot, run.slots
    assert set(run.startup_slots) == {svc.journal.boot for svc in services}
    assert len(run.startup_slots) == len(services)
    check_owner_slots(traces, run.startup_slots, first_slot, slots)
    assert len(db.worker_threads) >= 2
    assert any(t["outcome"] == "published" for t in traces)
    assert db.claim_commits > 0
    assert any(t["outcome"] == "lost_claim" for t in traces)
    for svc in services:
        assert deliveries.get(svc.journal.boot)
