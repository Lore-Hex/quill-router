"""Run the actual publisher/storage modules on a deterministic virtual clock.

Eight cooperating threads execute real synchronous callbacks. Only one thread
runs at a time; sleeps and RPCs yield to the event queue, so 130 two-second slots
need no wall-clock sleeps. Shared locks last through Commit/empty Commit/Rollback. Upgrades use a FIFO
queue with no reader barging; competing upgrades abort the younger holder.
Snapshot timestamps are selected at RPC start. The SDK retry loop re-enters
actual application callbacks, including the wrapper's ContentionLoss guard.

The small lock witnesses use fixed costs. Production calibration uses seeded
service distributions and the real Service owner, including dispatch, delivery,
cadence, watchdog and released replies. Post-ack stalls are an explicitly
hypothetical sensitivity input, not a measured explanation for released jobs.
The injected ordering-fault scenario uses a synthetic 27ms claim-to-observation
gap (10ms claim read + 17ms commit), not the production calibration distribution.
It reverses 40% of sub-30ms observations by up to 40ms. No clock mechanism is
inferred. By default a bound is honored with max(read stamp, bound); we
conservatively charge the correction as extra RPC latency. Opt-in
microsecond_reads floors read timestamps *after* applying the bound, reproducing
the production probe. bound_wait_probability injects replica lag at a seeded
fraction of observations; its RPC costs are synthetic, not measured traces.
"""
from __future__ import annotations

import ast
import heapq
import importlib.util
import json
import random
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from types import SimpleNamespace

from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.api_core.exceptions import Aborted, GoogleAPICallError
from google.protobuf.timestamp_pb2 import Timestamp

from trusted_router.async_settle_shadow_journal import CLAIM_KIND, HEALTH_KIND
from trusted_router.async_settle_shadow_v2_a1_health import (
    PUBLISHER_SLOT_TRACE,
)
from trusted_router.async_settle_shadow_v2_schema import POLICY
from trusted_router.storage_gcp_shadow_io import _RECORDER, elapsed_clock

ROOT = Path(__file__).resolve().parents[1]
START = 896313600
MODULE_SOURCES = (("observation", "storage_gcp_shadow_observation.py"),
                  ("publisher", "services/async_settle_shadow_health.py"),
                  ("lifecycle", "async_settle_shadow_lifecycle.py"))


def real_clock_reads(source):
    """Where a copy could read the real clock past on_virtual_clock, which rebinds only
    module-level ``time`` and ``sleep``."""
    found = []
    tree = ast.parse(source)
    top = set(map(id, tree.body))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"line {node.lineno}: import {a.name}" for a in node.names
                      if a.name == "time" and (a.asname or id(node) not in top)]
        elif isinstance(node, ast.ImportFrom) and node.module == "time":
            found += [f"line {node.lineno}: from time import {a.name}" for a in node.names
                      if a.name != "sleep" or a.asname or id(node) not in top]
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr in ("now", "utcnow", "today")):
            found.append(f"line {node.lineno}: {node.func.attr}()")
    return found


def modules():
    """Import fresh copies of the worktree sources, so a control's patches stay local."""
    result = []
    with tempfile.TemporaryDirectory() as directory:
        for name, source in MODULE_SOURCES:
            dest = Path(directory)/f"{name}.py"
            text = (ROOT/"src/trusted_router"/source).read_bytes()
            assert not (reads := real_clock_reads(text)), f"{source} reads the real clock: {reads}"
            dest.write_bytes(text)
            key = "shadow_sim_" + name
            spec = importlib.util.spec_from_file_location(key, dest)
            module = importlib.util.module_from_spec(spec)
            # Registered only while it runs: dataclasses look the module up then.
            sys.modules[key] = module
            try:
                spec.loader.exec_module(module)
            finally:
                del sys.modules[key]
            result.append(module)
    storage, publisher, lifecycle = result
    publisher.lifecycle = lifecycle
    # The copied publisher must catch exceptions from the copied store too.
    for name in ("Budget", "ContentionLoss", "UnknownCommit", "ObservationStore"):
        setattr(publisher, name, getattr(storage, name))
    return storage, publisher


class OffVirtualClock(BaseException):
    """A product copy blocked or read a clock outside the virtual clock.

    Not an Exception, so nothing in the product can hide it: the publisher's
    cycle catches every Exception, and lifecycle.step turns ValueError,
    TypeError and AttributeError into an invalid_event Fault.
    """


class ClockStopped(BaseException):
    """Ends a cooperative worker once the scheduler has failed.

    A BaseException, so the product's own handlers pass it through to
    Clock.worker, which catches it.
    """


class Clock:
    def __init__(self):
        self.now = 0.
        self.condition = threading.Condition()
        self.events = []
        self.local = threading.local()
        self.active = None
        self.finished = 0
        self.ready = 0
        self.callbacks = 0
        self.stopped = False
        self.handoffs = 0  # Turns given to cooperative workers: the run's work, whatever the host.

    def sleep(self, seconds):
        # Only a cooperative worker can block.
        if not hasattr(self.local, "index"):
            raise OffVirtualClock("a blocking sleep off the cooperative workers, on the owner")
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")  # As time.sleep.
        ident = threading.get_ident()
        with self.condition:
            heapq.heappush(self.events, (self.now + seconds, self.local.index, ident))
            self.yield_turn(ident)

    def park(self):
        with self.condition:
            self.yield_turn(threading.get_ident())

    def yield_turn(self, ident):
        """Give up the turn and wait for it again, or for the scheduler to fail."""
        if self.stopped:
            raise ClockStopped
        self.active = None
        self.condition.notify_all()
        self.condition.wait_for(lambda: self.active == ident or self.stopped)
        if self.stopped:
            raise ClockStopped

    def wake(self, tx):
        heapq.heappush(self.events, (self.now, tx.index, tx.ident))

    def worker(self, function, index):
        self.local.index = index
        with self.condition:
            self.ready += 1
        try:
            self.sleep(0)
            return function()
        except ClockStopped:
            return None  # The scheduler's own failure is what the test reports.
        finally:
            with self.condition:
                self.finished += 1
                self.active = None
                self.condition.notify_all()

    @contextmanager
    def scheduling(self):
        """Hold the clock while scheduling; if that fails, wake every parked
        worker to end, so the caller's executor can shut down and report the
        failure instead of waiting on workers only the scheduler could wake."""
        with self.condition:
            try:
                yield
            except BaseException:
                self.stopped = True
                self.condition.notify_all()
                raise

    def run(self, count):
        with self.scheduling():
            self.condition.wait_for(lambda: self.ready == count and len(self.events) == count)
            while self.finished < count:
                self.now, _, self.active = heapq.heappop(self.events)
                self.handoffs += 1
                self.condition.notify_all()
                self.condition.wait_for(lambda: self.active is None)

    def schedule(self, stamp, callback):
        with self.condition:
            self.callbacks += 1
            heapq.heappush(self.events, (stamp, -self.callbacks, callback))

    def run_queue(self):
        """Owner callbacks run on the caller, workers on cooperative threads."""
        with self.scheduling():
            while self.events:
                self.now, _, event = heapq.heappop(self.events)
                if callable(event):
                    event()
                else:
                    self.active = event
                    self.handoffs += 1
                    self.condition.notify_all()
                    self.condition.wait_for(lambda: self.active is None)
            assert self.finished == self.ready


WALL_CLOCK_IDS = {time.CLOCK_REALTIME}
# Elapsed-time clocks, as this platform names them.
ELAPSED_CLOCK_IDS = {getattr(time, name) for name in (
    "CLOCK_MONOTONIC", "CLOCK_MONOTONIC_RAW", "CLOCK_MONOTONIC_RAW_APPROX", "CLOCK_BOOTTIME",
    "CLOCK_UPTIME", "CLOCK_UPTIME_RAW", "CLOCK_UPTIME_RAW_APPROX", "CLOCK_HIGHRES") if hasattr(time, name)}


class VirtualTime:
    """The ``time`` module as the loaded product copies see it on the virtual clock.

    ``sleep`` takes virtual time and every clock reads it, so a blocking delay
    in the product path, even a real ``time.sleep``, shows on the virtual clock
    instead of passing unseen in wall time. Any other function fails the run,
    so a new real-time source in a copy cannot pass unseen either.
    """

    def __init__(self, clock, *, sleep=None, wall=None):
        self.sleep = sleep or clock.sleep
        self.monotonic = self.perf_counter = lambda: clock.now
        self.time = wall or (lambda: clock.now)
        self.monotonic_ns = self.perf_counter_ns = lambda: round(clock.now*1e9)
        self.time_ns = lambda: round(self.time()*1e9)

    def clock_gettime(self, clock_id):
        if clock_id in WALL_CLOCK_IDS:
            return self.time()
        if clock_id in ELAPSED_CLOCK_IDS:
            return self.monotonic()
        # CPU-time clocks, TAI, and ids this platform does not name.
        raise OffVirtualClock(f"clock id {clock_id} is not on the virtual clock")

    def clock_gettime_ns(self, clock_id):
        return round(self.clock_gettime(clock_id)*1e9)

    def __getattr__(self, name):
        if name.startswith("CLOCK_"):
            return getattr(time, name)
        if name.startswith("_"):
            raise AttributeError(name)
        raise OffVirtualClock(f"time.{name} is not on the virtual clock")


def on_virtual_clock(clock, storage, publisher, *, sleep=None, wall=None):
    """Point the copies' ``sleep`` and ``time`` names, and their default clocks, at the virtual clock.

    Outside it: threading waits (lock and event timeouts) and the modules
    that are not copied. modules() rejects the other ways a copy could reach
    the real clock: a nested or aliased ``time`` import, a ``from time``
    import other than ``sleep``, and ``now``, ``utcnow`` or ``today`` calls.
    """
    virtual = VirtualTime(clock, sleep=sleep, wall=wall)
    for module in (storage, publisher, publisher.lifecycle):
        module.sleep, module.time = virtual.sleep, virtual
    # Bound when the copy was imported, before this ran. Every virtual run
    # passes its clocks explicitly, but none can fall back to real time.
    storage.elapsed_clock = virtual.monotonic
    storage.Budget.clock = virtual.monotonic  # The class attribute; each Budget sets its own.
    storage.Budget.__init__.__defaults__ = (virtual.monotonic,)
    storage.ObservationStore.__init__.__kwdefaults__ = dict(clock=virtual.monotonic, wall=virtual.time)
    # Any other binding made at import time still holds a real clock.
    for module in (storage, publisher, publisher.lifecycle):
        assert not (bound := real_clock_bindings(module)), f"{module.__name__} keeps real clocks: {bound}"


# The real time module and its functions (an alias of the module, t = time,
# reaches them all), and the product's elapsed_clock, which reads the real
# clock from a module that is not copied.
REAL_CLOCKS = ({id(time), id(elapsed_clock)}
               | {id(value) for value in vars(time).values() if callable(value)})


def real_clock_bindings(module):
    """Where a module's own globals, classes and functions still hold a real clock (REAL_CLOCKS).

    Looks at module and class attributes, property accessors, function
    defaults and closures (a dataclass's default factory lives in its
    __init__'s closure), the places a binding made at import time keeps its
    value. Run after on_virtual_clock, which rebinds the module's own ``time``.
    """
    found = []

    def function(where, value):
        value = getattr(value, "__func__", value)  # staticmethod and classmethod
        if getattr(value, "__module__", None) != module.__name__ or not hasattr(value, "__code__"):
            return
        for index, default in enumerate(value.__defaults__ or ()):
            check(f"{where} default {index}", default)
        for name, default in (value.__kwdefaults__ or {}).items():
            check(f"{where} default {name}", default)
        for cell in value.__closure__ or ():
            try:
                check(f"{where} closure", cell.cell_contents)
            except ValueError:
                pass  # An empty cell.

    def check(where, value):
        if id(value) in REAL_CLOCKS:
            found.append(where)

    for name, value in vars(module).items():
        check(name, value)
        function(name, value)
        if isinstance(value, type) and value.__module__ == module.__name__:
            for attribute, member in vars(value).items():
                check(f"{name}.{attribute}", getattr(member, "__func__", member))  # staticmethod(time.time)
                function(f"{name}.{attribute}", member)
                if isinstance(member, property):
                    for accessor in (member.fget, member.fset, member.fdel):
                        check(f"{name}.{attribute}", accessor)  # property(time.monotonic)
                        function(f"{name}.{attribute}", accessor)
    return found


# The longest a published owner may take, with fixed RPC costs, from its claim
# read (the trace's claim_at_ns) to its observation on the virtual clock (the
# interval the product records as publication_elapsed_us), and to its ack.
# There the claim transaction (a read and a commit) takes exactly 53 ms, and
# the observation and publish exactly 153 ms more, so each bound catches a
# blocking delay of about 50 ms or more: before the observation, or between it
# and the ack. Both are far inside the 250 ms the product allows from the
# boundary and its 500 ms cycle. They start after any follower stagger and run
# on the virtual clock, so neither a late or staggered owner nor a loaded host
# can fail them. Seeded, production-calibrated costs reach about 200 ms to the
# observation and 380 ms to the ack (slow commits plus lock waits), so those
# runs only report their longest intervals.
CLAIM_TO_OBSERVATION_MS = 100
CLAIM_TO_ACK_MS = 260
PUBLISH_COMMIT_SECONDS = .033  # The fake's publish commit, within CLAIM_TO_ACK_MS.


def claim_intervals_ms(traces, *, bounded, offsets=None, publish_commit_seconds=PUBLISH_COMMIT_SECONDS):
    """The longest published claim-to-observation and claim-to-ack intervals; within the bounds if ``bounded``.

    The claim and observation stamps are server time; the ack is the boot's
    local wall, so ``offsets`` (server minus local wall, in seconds, by boot)
    puts it on the server clock too. A slower publish commit than the
    default moves the ack bound by the difference.
    """
    offsets = offsets or {}
    published = [t for t in traces if t["outcome"] == "published"]
    observed = sorted((t["observed_at_ns"]-t["claim_at_ns"])/1e6 for t in published)
    acked = sorted((t["ack_at_us"]*1000+round(offsets.get(t["boot"], 0)*1e9)-t["claim_at_ns"])/1e6
                   for t in published)
    ack_bound = CLAIM_TO_ACK_MS+(publish_commit_seconds-PUBLISH_COMMIT_SECONDS)*1000
    assert not bounded or not observed or observed[-1] <= CLAIM_TO_OBSERVATION_MS, f"claim to observation (ms): {observed[-5:]}"
    assert not bounded or not acked or acked[-1] <= ack_bound, f"claim to ack (ms): {acked[-5:]}"
    return dict(max_published_claim_to_observation_ms=observed[-1] if observed else None,
                max_published_claim_to_ack_ms=acked[-1] if acked else None)


class Lock:
    """One FIFO per key. Only the selected clock worker mutates this state."""

    def __init__(self, db):
        self.db = db
        self.shared = set()
        self.exclusive = None
        self.queue = []

    def acquire(self, tx, mode):
        tx.check()
        if mode == "S" and (tx in self.shared or self.exclusive is tx):
            return
        request = (tx, mode)
        self.queue.append(request)
        # All upgraders retain their S lock. Resolve the upgrade cycle before
        # draining; aborting a waiter removes its requests from every key.
        upgraders = [t for t, m in self.queue if m == "X" and t in self.shared]
        while len(upgraders) > 1:
            victim = max(upgraders, key=lambda t: (t.started, t.sequence))
            self.db.abort(victim)
            upgraders.remove(victim)
        self.drain()
        if request in self.queue:
            tx.waiting = True
            started = self.db.clock.now
            self.db.clock.park()
            tx.lock_wait += self.db.clock.now - started
            tx.waiting = False
        tx.check()

    def drain(self):
        while self.queue and self.exclusive is None:
            tx, mode = self.queue[0]
            if mode == "X" and self.shared - {tx}:
                return
            self.queue.pop(0)
            if mode == "S":
                self.shared.add(tx)
            else:
                self.shared.discard(tx)
                self.exclusive = tx
            if tx.waiting:
                self.db.clock.wake(tx)
            if mode == "X":
                return

    def release(self, tx):
        self.shared.discard(tx)
        if self.exclusive is tx:
            self.exclusive = None
        self.queue = [(t, m) for t, m in self.queue if t is not tx]
        self.drain()


class Database:
    def __init__(self, clock, storage, *, publish_commit_seconds=PUBLISH_COMMIT_SECONDS, distributed=False,
                 injected_ordering_fault=False, microsecond_reads=False, bound_wait_probability=0.):
        self.clock, self.storage = clock, storage
        self.rows = {}
        self.locks = {}
        self.transactions = []
        self.claim_commits = 0
        self.claim_transactions = 0
        self.aborts = 0
        self.inject_abort = False
        self.publish_commit_seconds = publish_commit_seconds
        self.reentries = 0
        self.backoffs = []
        self.distributed = distributed
        self.random = random.Random(20261022)  # noqa: S311 - reproducible simulation, not secrets
        self.injected_ordering_fault = injected_ordering_fault
        self.observation_gaps_ns = []
        self.injected_reversals = 0
        self.injected_gaps_ns = []
        self.bound_waits_ns = []
        self.observation_order_gaps_ns = []
        self.microsecond_reads = microsecond_reads
        self.bound_wait_probability = bound_wait_probability
        self.unknown_claim_slot = None
        self.failed_claim_slots = set()
        self.publication_history = []

    def duration(self, kind):
        median, tail = {"read": (.020, .060), "snapshot": (.020, .030),
                        "commit": (.033, .100), "empty_commit": (.015, .0225),
                        "rollback": (.010, .015), "observe": (.050, .075)}[kind]
        if not self.distributed:
            return .080 if kind == "observe" else median
        # Two uniform halves give the specified median and bounded upper tail.
        # Lower endpoint = median/2. Tail shapes are assumptions: traces only
        # supplied medians and approximate tails, not per-RPC empirical CDFs.
        u = self.random.random()
        return median * (.5 + u) if u <= .5 else median + (2*u-1)*(tail-median)

    @contextmanager
    def rpc(self):
        started = self.clock.now
        try:
            yield
        finally:
            record = _RECORDER.get()
            if record is not None:
                record(max(0, round((self.clock.now-started)*1e6)))

    def lock(self, key):
        return self.locks.setdefault(key, Lock(self))

    def release(self, tx):
        for lock in self.locks.values():
            lock.release(tx)

    def abort(self, tx):
        tx.aborted = True
        self.aborts += 1
        self.release(tx)
        if tx.waiting:
            self.clock.wake(tx)

    @contextmanager
    def snapshot(self, *, min_read_timestamp=None):
        yield Reader(self, min_read_timestamp=min_read_timestamp)

    def run_in_transaction(self, callback, **options):
        deadline = self.clock.now + options.get("timeout_secs", 1.)
        backoff = .010
        while True:
            tx = Reader(self, transaction=True)
            self.transactions.append(tx)
            try:
                try:
                    result = callback(tx)
                except (Aborted, GoogleAPICallError):
                    raise
                except Exception:
                    tx.final_rpc = "rollback"
                    with self.rpc():
                        self.clock.sleep(self.duration("rollback"))
                    raise
                tx.final_rpc = "commit" if tx.mutations else "empty_commit"
                # Count Commit RPC requests, including aborted requests. Losers
                # returning False still submit an empty Commit with S held.
                if tx.claim:
                    self.claim_commits += 1
                with self.rpc():
                    for key in sorted(tx.mutations):
                        self.lock(key).acquire(tx, "X")
                    seconds = self.duration("commit" if tx.mutations else "empty_commit")
                    if self.injected_ordering_fault and tx.claim and tx.mutations:
                        seconds = .017  # Synthetic short-gap fault fixture, not calibration.
                    if tx.mutations and not tx.claim and not self.distributed:
                        seconds = self.publish_commit_seconds
                    self.clock.sleep(seconds)
                    tx.check()
                if self.inject_abort and tx.claim and tx.mutations:
                    self.inject_abort = False
                    self.abort(tx)
                    tx.check()
                self.rows.update(tx.mutations)
                if (HEALTH_KIND, "local/fleet") in tx.mutations:
                    self.publication_history.append((self.clock.now,
                        json.loads(tx.mutations[HEALTH_KIND, "local/fleet"])))
                if tx.claim and self.unknown_claim_slot is not None and tx.slot == self.unknown_claim_slot:
                    raise TimeoutError("claim landed, reply lost")
                return result
            except Aborted:
                tx.ended = self.clock.now
                self.release(tx)
                if self.clock.now + backoff >= deadline:
                    raise
                self.backoffs.append(backoff)
                self.clock.sleep(backoff)
                backoff = min(.100, backoff * 2)
                self.reentries += 1
            finally:
                # Locks are released only after final RPC completion, except
                # ABORTED which releases them at the deadlock decision itself.
                self.release(tx)
                if tx.ended is None:
                    tx.ended = self.clock.now


class Reader:
    def __init__(self, database, transaction=False, min_read_timestamp=None):
        self.db, self.transaction = database, transaction
        self.mutations = {}
        self.claim = False
        self.slot = getattr(database.clock.local, "slot", None)
        self.claim_at_ns = None
        self.started = database.clock.now
        self.ended = None
        self.sequence = len(database.transactions)
        self.ident = threading.get_ident()
        self.index = database.clock.local.index
        self.waiting = False
        self.aborted = False
        self.final_rpc = None
        self.lock_wait = 0.
        self.reads = 0
        self.min_read_timestamp = min_read_timestamp

    def check(self):
        if self.aborted:
            raise Aborted("younger shared-lock upgrader")

    def execute_sql(self, sql, *, params, **options):
        with self.db.rpc():
            return self._execute_sql(sql, params=params, **options)

    def _execute_sql(self, sql, *, params, **options):
        db = self.db
        self.reads += 1
        key = (params.get("kind"), params.get("id"))
        if sql == db.storage.CLAIM_SQL:
            self.claim = True
            db.claim_transactions += 1
        if self.transaction:
            db.lock(key).acquire(self, "S")
        ns = round(db.clock.now*1e9)
        if sql == db.storage.UNRESOLVED_SQL and db.injected_ordering_fault:
            claim = json.loads(db.rows[CLAIM_KIND, "local/publish"])
            gap = ns-claim["claim_at_ns"]
            db.observation_gaps_ns.append(gap)
            # Keyed by slot so both revisions see the same injected fault
            # schedule even when a rejection changes subsequent contenders.
            fault = random.Random(claim["slot"])  # noqa: S311 - deterministic injected fault
            if 0 <= gap < 30_000_000 and fault.random() < .4:
                ns = claim["claim_at_ns"]-fault.randint(1, 40_000_000)
                db.injected_reversals += 1
                db.injected_gaps_ns.append(gap)
        if sql == db.storage.CLAIM_SQL and db.microsecond_reads:
            ns = (ns // 1000) * 1000 + 777  # Statement stamp retains sub-us precision.
        if sql == db.storage.UNRESOLVED_SQL and db.microsecond_reads:
            claim = json.loads(db.rows[CLAIM_KIND, "local/publish"])
            fault = random.Random(claim["slot"])  # noqa: S311 - repeatable replica lag
            if fault.random() < db.bound_wait_probability:
                ns = claim["claim_at_ns"] - 1000
        if self.min_read_timestamp is not None:
            bound = self.min_read_timestamp.timestamp_pb()
            bound_ns = bound.seconds*10**9+bound.nanos
            wait_ns = max(0, bound_ns-ns)
            ns = max(ns, bound_ns)
            db.bound_waits_ns.append(wait_ns)
            if wait_ns:
                db.clock.sleep(wait_ns/1e9)
        if db.microsecond_reads and sql != db.storage.CLAIM_SQL:
            ns = (ns // 1000) * 1000
        if db.microsecond_reads and sql == db.storage.UNRESOLVED_SQL:
            db.observation_order_gaps_ns.append(ns-claim["claim_at_ns"])
        stamp = DatetimeWithNanoseconds.from_timestamp_pb(
            Timestamp(seconds=ns//10**9, nanos=ns%10**9))
        body = db.rows.get(key)
        if sql == db.storage.CLAIM_SQL:
            if self.slot in db.failed_claim_slots:
                db.clock.sleep(db.duration("read"))
                raise TimeoutError("injected claim-read failure")
            self.claim_at_ns = ns
            rows = [(body, stamp)]
        elif sql == db.storage.UNRESOLVED_SQL:
            rows = []
        else:
            rows = [] if body is None else [(body,)]
        duration = db.duration("observe" if sql == db.storage.UNRESOLVED_SQL
                               else "read" if self.transaction else "snapshot")
        if db.injected_ordering_fault and sql == db.storage.CLAIM_SQL:
            duration = .010
        db.clock.sleep(duration)
        self.check()
        class Stream(list):
            metadata = SimpleNamespace(transaction=SimpleNamespace(read_timestamp=stamp))
        return Stream(rows)

    def insert_or_update(self, *, table, columns, values):
        self.check()
        for kind, key, body, _ in values:
            self.mutations[kind, key] = body


def simulate(n=8, *, warm=False, slots=130, abort=False, kill_at=None,
             publish_commit_seconds=PUBLISH_COMMIT_SECONDS):
    storage, publisher = modules()
    clock = Clock()
    on_virtual_clock(clock, storage, publisher)
    db = Database(clock, storage, publish_commit_seconds=publish_commit_seconds)
    boots = [f"boot-{i}" for i in range(n)]
    incumbent = boots[0] if warm else None
    seen = dict.fromkeys(boots)
    accepted = {boot: START-1 if boot == incumbent else None for boot in boots}
    killed = None
    takeover = None
    traces = []
    if warm:
        db.rows[CLAIM_KIND, "local/publish"] = json.dumps(dict(
            v=2, policy_version=POLICY, contract_revision="a1", authority="local",
            slot=START-1, claim_at_ns=(START-1)*2_000_000_000, owner_boot_id=incumbent))
        db.rows[HEALTH_KIND, "local/fleet"] = json.dumps(storage.summarize([], boot=incumbent,
            region="us-central1", revision="a"*40, slot=START-1,
            observed_ns=(START-1)*2_000_000_000, age_seconds=float((START-1)*2), row_limit=10000))
    commits, transactions, publications, unknowns, attempts, max_observed = [], [], [], 0, 0, 0
    first, first_ack = None, None
    with ThreadPoolExecutor(max_workers=n) as pool:
        for offset in range(slots):
            slot = START+offset
            clock.now = float(slot*2)
            clock.finished = clock.ready = 0
            before = db.claim_commits
            transactions_before = db.claim_transactions
            job = publisher.lifecycle.PublisherJob(slot, 1, clock.now, clock.now+.25)
            futures = []
            if offset == kill_at:
                killed = incumbent
                assert killed is not None
            active = [boot for boot in boots if boot != killed]
            for index, boot in enumerate(active):
                store = storage.ObservationStore(db, clock=lambda: clock.now, wall=lambda: clock.now)
                admission = SimpleNamespace(admission_lock=threading.Lock(), generation=1,
                    revocation_epoch=0, admission_job=job, startup_retention=False)
                health = db.rows.get((HEALTH_KIND, "local/fleet"))
                health_slot = json.loads(health)["slot"] if health else None
                present = (health_slot in (slot-1, slot-2) or seen[boot] == slot-1)
                args = (store, boot, "us-central1", "a"*40, job, slot*2_000_000,
                        admission, accepted[boot] in (slot-1, slot-2), present)
                futures.append(pool.submit(clock.worker, lambda args=args: publisher.publish_cycle(*args), index))
            clock.run(len(active))
            replies = [future.result() for future in futures]
            winners = []
            for boot, reply in zip(active, replies, strict=True):
                trace = reply.trace
                PUBLISHER_SLOT_TRACE(trace)
                traces.append(trace)
                seen[boot] = getattr(reply, "seen_claim_slot", None)
                if trace["outcome"] == "published":
                    assert 0 <= trace["observed_at_ns"] - slot*2_000_000_000 <= 250_000_000
                    winners.append(boot)
                    accepted[boot] = slot
                    if killed is not None and takeover is None:
                        takeover = offset - kill_at + 1
                    max_observed = max(max_observed, (trace["observed_at_ns"]-slot*2_000_000_000)//1000)
                    if first is None:
                        first, first_ack = offset, trace["ack_at_us"]-slot*2_000_000
                if offset >= 10:
                    unknowns += trace["unknown_outcome"]
                    attempts += trace["outcome"] != "missed"
            assert len(winners) <= 1
            incumbent = winners[0] if winners else None
            commits.append(db.claim_commits-before)
            transactions.append(db.claim_transactions-transactions_before)
            publications.append(len(winners))
            if abort and offset == 20:
                db.inject_abort = True
    measured = slots-10
    claim_txs = [tx for tx in db.transactions if tx.claim and tx.started >= (START+10)*2]
    mean_ms = sum(tx.ended-tx.started for tx in claim_txs)*1000/max(1, len(claim_txs))
    return dict(slots=slots, measured_slots=measured, published=sum(publications[10:]),
        rate=sum(publications[10:])/measured, claim_transactions=db.claim_transactions,
        average_claim_transaction_ms=mean_ms,
        claim_lock_wait_seconds=sum(tx.lock_wait for tx in claim_txs),
        empty_claim_commits=sum(tx.final_rpc == "empty_commit" for tx in claim_txs),
        rollback_claims=sum(tx.final_rpc == "rollback" for tx in claim_txs),
        sdk_reentries=db.reentries,
        takeover_slots=takeover,
        takeover_contenders=max(transactions[kill_at:kill_at+3]) if kill_at is not None else None,
        publications_by_boot={boot: sum(t["boot"] == boot and t["outcome"] == "published" for t in traces) for boot in boots},
        max_claim_transactions_per_slot=max(transactions),
        claim_commits=sum(commits[10:]), commits_per_slot=sum(commits[10:])/measured,
        max_60_slot_commits=max(sum(commits[i:i+60])/60 for i in range(10, slots-59)),
        unknowns=unknowns, attempts=attempts, unknown_ratio=unknowns/max(1, attempts),
        first_published_slot_offset=first,
        first_incumbent_ms=None if first is None else first*2000+first_ack/1000,
        max_published_observation_ms=max_observed/1000, aborts=db.aborts,
        clock_handoffs=clock.handoffs,
        **claim_intervals_ms(traces, bounded=not db.distributed, publish_commit_seconds=publish_commit_seconds))


def simulate_lifecycle(*, warm=False, slots=130, post_ack_probability=0.,
                       post_ack_seconds=2., seed=73, clock_offsets_ms=None,
                       injected_ordering_fault=False, n=8, reject_published=False,
                       stall_from=None, patch=None, stale_holder=None,
                       microsecond_reads=False, bound_wait_probability=0.,
                       fail_observations=None, unknown_claim_at=None, fail_claim_reads=None,
                       publication_fault=None, boots=None, fixed_rpc_costs=False,
                       tick_offset_seconds=0., admission_overshoot_seconds=0., skip_holder_slots=()):
    """Execute actual owner/worker admission, not a synthesized busy outcome.

    Clock offsets are server minus each boot's local wall in milliseconds;
    the boundary timers use local wall, while RPC stamps use the server clock.
    No artificial transit, post-ack hold or owner rejection is added for skew.

    The 40% sensitivity holds publish_cycle *after* ack but before it returns.
    A 2s hold crosses exactly the next boundary; its duration is hypothetical,
    selected only to test the operator's allowed post-ack-busy hypothesis.
    Nothing forces a release: tick/submit/reply/watchdog decide all outcomes.
    No bookkeeping delay is injected into claims or their row locks.

    ``n`` sizes the contender fleet. ``reject_published`` reproduces the
    2026-10-23 canaries: every owner rejected its publisher reply
    (trace_claim_observed_order) although the claim and publication committed.
    ``stall_from`` is a slot offset after which the current publisher can no
    longer reach Spanner (its session is unavailable), forcing a takeover.
    ``patch(storage, publisher)`` edits the loaded module copies (controls).
    ``stale_holder=(offset, slots)`` freezes the current publisher's observer
    cache for that many slot boundaries (a degraded observer on the holder).
    ``microsecond_reads`` opts into the measured timestamp granularity, while
    ``bound_wait_probability`` selects reads exactly at the floored bound.
    ``fail_observations=(offset, slots)`` fails scans after the real claim.
    ``unknown_claim_at`` lands the claim but drops its response for that offset.
    ``publication_fault=(offset, count, kind)`` injects full-RPC failures:
    order reverses the returned observation before the real publish fence;
    refused presents a different boot to that fence; post_commit corrupts only
    the returned value after a successful commit. The last is a worker-result
    fault, NOT a claim that the real storage fence permits invalid ordering.
    """
    from trusted_router.config import Settings

    # Admission overshoot is a calibrated MODEL of the measured ~1 ms/slot
    # drift, not a replay of production timestamps. It runs after cadence sleep.
    # Tick phase models Service.run's first poll after the boundary.
    storage, publisher = modules()
    if patch is not None:
        patch(storage, publisher)
    clock = Clock()
    # Offset means server minus local wall time. A negative boot's local
    # boundary happens before the server boundary. The DB uses one common
    # server clock; local walls and boundary timers move together per boot.
    offsets = tuple(value/1000 for value in (clock_offsets_ms or (0,)*n))
    assert len(offsets) == n
    clock.now = START*2. + min(offsets)
    # A worker's wall is its own boot's; owner callbacks see the server clock.
    on_virtual_clock(clock, storage, publisher, wall=lambda: clock.now-(
        offsets[clock.local.index] if hasattr(clock.local, "index") else 0))
    db = Database(clock, storage, distributed=not fixed_rpc_costs, injected_ordering_fault=injected_ordering_fault,
                  microsecond_reads=microsecond_reads, bound_wait_probability=bound_wait_probability)
    db.unknown_claim_slot = START + unknown_claim_at if unknown_claim_at is not None else None
    if fail_claim_reads is not None:
        db.failed_claim_slots = set(range(START+fail_claim_reads[0], START+sum(fail_claim_reads)))
    boots = boots or [f"boot-{i}" for i in range(n)]
    assert len(boots) == n
    traces, services, futures, replies, releases = [], [], [], [], []
    stalls = random.Random(seed)  # noqa: S311 - reproducible simulation, not secrets
    held = []
    stalled = set()
    original = publisher.publish_cycle
    def cycle(*args):
        clock.local.slot = args[4].slot
        if stall_from is not None and not stalled and args[4].slot >= START+stall_from:
            health = db.rows.get((HEALTH_KIND, "local/fleet"))
            if health:
                stalled.add(json.loads(health)["publisher_boot_id"])
        if args[1] in stalled:
            args[0].session_ready = lambda: False
        observe = args[0].observe
        publish = args[0].publish
        if publication_fault is not None and \
                START+publication_fault[0] <= args[4].slot < START+sum(publication_fault[:2]):
            def faulty_publish(value, budget):
                kind = publication_fault[2]
                if kind == "order":
                    value["observed_at_ns"] = args[0].last_claim["claim_at_ns"]-1000
                    value["publisher_heartbeat_ns"] = value["observed_at_ns"]
                landed = publish(dict(value, publisher_boot_id="fence-conflict")
                                 if kind == "refused" else value, budget)
                if kind == "post_commit":
                    assert landed
                    value["observed_at_ns"] = args[0].last_claim["claim_at_ns"]-1000
                    value["publisher_heartbeat_ns"] = value["observed_at_ns"]
                return landed
            args[0].publish = faulty_publish
        if fail_observations is not None and START+fail_observations[0] <= args[4].slot < START+sum(fail_observations):
            def fail(*args, **kwargs):
                raise TimeoutError("injected observation failure")
            args[0].observe = fail
        try:
            result = original(*args)
        finally:
            args[0].observe = observe
            args[0].publish = publish
        if reject_published and result.trace["outcome"] == "published":
            # The owner's contract check fails exactly as in production.
            result.trace["claim_at_ns"] = result.trace["observed_at_ns"]+1000
        replies.append(result)
        if result.trace["outcome"] == "published" and stalls.random() < post_ack_probability:
            held.append((args[1], args[4].slot))
            clock.sleep(post_ack_seconds)
        return result
    publisher.publish_cycle = cycle

    class Loop:
        @staticmethod
        def create_future():
            return Future()

        @staticmethod
        def call_soon_threadsafe(callback, *args):
            clock.schedule(clock.now, lambda: callback(*args))

    class Executor:
        def __init__(self, pool, index):
            self.pool, self.index = pool, index

        def submit(self, callback):
            with clock.condition:
                expected = clock.ready+1
                future = self.pool.submit(clock.worker, callback, self.index)
                futures.append(future)
                # Ensure the initial worker wake is queued before advancing time.
                clock.condition.wait_for(lambda: clock.ready == expected
                    and any(index == self.index for _, index, _ in clock.events))
                return future

    def capture(day, trace):
        PUBLISHER_SLOT_TRACE(trace)
        traces.append(dict(trace))

    with ThreadPoolExecutor(max_workers=n) as pool:
        for index, boot in enumerate(boots):
            clock.now = START*2. + offsets[index]
            store = storage.ObservationStore(db, clock=lambda: clock.now,
                wall=lambda offset=offsets[index]: clock.now-offset)
            settings = Settings(environment="test", async_settle_shadow_policy=POLICY,
                async_settle_shadow_workspaces="ws", source_revision="a"*40)
            settings.async_settle_shadow_health_region = settings.effective_serving_region
            svc = publisher.Service(settings, store)
            svc.journal.boot = boot
            if admission_overshoot_seconds:
                lock = svc.admission_lock
                class AdmissionDelay:
                    def __init__(self, lock):
                        self.lock = lock
                        self.delayed_slot = None
                    def __enter__(self):
                        return self.lock.__enter__()
                    def __exit__(self, *args):
                        return self.lock.__exit__(*args)
                    def acquire(self, *, timeout):
                        slot = getattr(clock.local, "slot", None)
                        if slot != self.delayed_slot:
                            self.delayed_slot = slot
                            clock.sleep(admission_overshoot_seconds)
                        return self.lock.acquire(timeout=timeout)
                    def release(self):
                        self.lock.release()
                svc.admission_lock = AdmissionDelay(lock)
            accept = svc.accept
            def capture_release(event, *, accept=accept, boot=boot, **kwargs):
                # Observe real failure events.
                if isinstance(event, publisher.lifecycle.PublisherFailed):
                    releases.append((boot, event.slot, event.reason))
                return accept(event, **kwargs)
            svc.accept = capture_release
            # Evidence sink only: retain/validate every trace without simulating
            # GCS. Admission, counters and lifecycle still execute unchanged.
            svc.traces.append = capture
            svc.publisher_executor.shutdown(wait=True)
            svc.publisher_executor = Executor(pool, index)
            svc.loop = Loop()
            services.append(svc)
        clock.now = START*2. + min(offsets)
        if warm:
            services[0].incumbent_slot = START-1
            db.rows[CLAIM_KIND, "local/publish"] = json.dumps(dict(v=2, policy_version=POLICY,
                contract_revision="a1", authority="local", slot=START-1,
                claim_at_ns=(START-1)*2_000_000_000, owner_boot_id=boots[0]))
            db.rows[HEALTH_KIND, "local/fleet"] = json.dumps(storage.summarize([], boot=boots[0],
                region="us-central1", revision="a"*40, slot=START-1,
                observed_ns=(START-1)*2_000_000_000, age_seconds=(START-1)*2., row_limit=10000))

        no_incumbent = set()
        def tick(slot, boundary, indexes):
            if boundary:
                health = db.rows.get((HEALTH_KIND, "local/fleet"))
                body = json.loads(health) if health else None
                if body is None or body["slot"] != slot-1:
                    no_incumbent.add(slot)
                frozen = None
                if stale_holder is not None and body is not None and \
                        START+stale_holder[0] <= slot < START+stale_holder[0]+stale_holder[1]:
                    frozen = body["publisher_boot_id"]
                for svc in services:
                    if svc.journal.boot == frozen:
                        continue  # This holder's observer misses its installs.
                    # Ideal observer installation, as in round 2. Reader cache
                    # transport/session contention is not modeled here.
                    svc.observer.health = {"body": body} if body else None
            for index in indexes:
                svc = services[index]
                if index == 0 and slot-START in skip_holder_slots:
                    # Model a missed host wake without inventing a claim or
                    # mutating durable timestamps; account it on the next tick.
                    continue
                # Mirror Service.run: monotonic immediately before wall, then
                # the real tick prelude and lifecycle.
                mono = svc.store.clock()
                stamp = int(svc.store.wall()*1e6)
                for effect in svc.tick(stamp, mono=mono):
                    if isinstance(effect, publisher.lifecycle.StartPublisherCycle):
                        svc.submit_publisher(effect.slot, stamp)
        for offset in range(slots):
            slot = START+offset
            for clock_offset in sorted(set(offsets)):
                indexes = tuple(i for i, value in enumerate(offsets) if value == clock_offset)
                clock.schedule(slot*2.+clock_offset+tick_offset_seconds,
                    lambda slot=slot, indexes=indexes: tick(slot, True, indexes))
                # Each owner's watchdog also uses that boot's local wall.
                clock.schedule(slot*2.+clock_offset+.750001,
                    lambda slot=slot, indexes=indexes: tick(slot, False, indexes))
        clock.run_queue()
        for future in futures:
            future.result()
        for svc in services:
            assert svc.state.job is None
            for predicate in (publisher.lifecycle.accounted_once, publisher.lifecycle.conservation,
                              publisher.lifecycle.lifetime_coverage):
                assert predicate(svc.state)
            svc.evidence_executor.shutdown(wait=True)
            svc.session_executor.shutdown(wait=True)

    rows = {(t["boot"], t["slot"]): t for t in traces}
    assert len(rows) == len(traces) == slots*n
    measured = [t for t in traces if t["slot"] >= START+10]
    winners = {t["slot"]: t["boot"] for t in traces if t["outcome"] == "published"}
    assert len(winners) == sum(t["outcome"] == "published" for t in traces)
    following = [rows[boot, slot+1] for slot, boot in winners.items()
                 if START+9 <= slot < START+slots-1]
    claim_txs = [tx for tx in db.transactions if tx.claim and tx.slot >= START+10]
    commits = {slot: sum(tx.final_rpc in ("commit", "empty_commit")
        and tx.slot == slot for tx in claim_txs) for slot in range(START+10, START+slots)}
    all_commits = {slot: sum(tx.claim and tx.final_rpc in ("commit", "empty_commit")
        and tx.slot == slot for tx in db.transactions) for slot in range(START, START+slots)}
    absent = no_incumbent & commits.keys()
    durable = {tx.slot for tx in db.transactions if tx.final_rpc == "commit" and not tx.aborted
               and any(kind == HEALTH_KIND for kind, _ in tx.mutations)}
    rejected = {slot for _, slot, reason in releases if reason == "invalid_publisher_reply"}
    after_rejected = {slot+1 for slot in rejected} & commits.keys()
    # A rejected owner loses incumbency, but the durable claim still protects
    # slot+1. Followers can compete only in slot+2 under the unchanged fence.
    recovery_slots = {slot+2 for slot in rejected} & commits.keys()
    after_published = {slot+1 for slot in winners} & commits.keys()
    streaks, last, length = [], None, 0
    for slot in range(START+10, START+slots):
        boot = winners.get(slot)
        if boot != last or boot is None:
            if length:
                streaks.append(length)
            length = 0
        if boot is not None:
            length += 1
        last = boot
    if length:
        streaks.append(length)
    attempts = sum(t["outcome"] != "missed" for t in measured)
    published = [t for t in measured if t["outcome"] == "published"]
    def fraction(outcome):
        return sum(t["outcome"] == outcome for t in following)/max(1, len(following))
    return dict(slots=slots, measured_slots=slots-10,
        rate=sum(t["outcome"] == "published" for t in measured)/(slots-10),
        commits_per_slot=sum(commits.values())/(slots-10),
        clock_offsets_ms=[round(offset*1000) for offset in offsets],
        invalid_reply_releases=sum(reason == "invalid_publisher_reply" for _, _, reason in releases),
        invalid_reply_boots=sorted({boot for boot, _, reason in releases if reason == "invalid_publisher_reply"}),
        slots_after_rejection=len(after_rejected),
        commits_after_rejection=(sum(commits[slot] for slot in after_rejected)/len(after_rejected)
            if after_rejected else None),
        commits_after_publication=(sum(commits[slot] for slot in after_published)/len(after_published)
            if after_published else None),
        commits_in_recovery_slot=(sum(commits[slot] for slot in recovery_slots)/len(recovery_slots)
            if recovery_slots else None),
        published_rpc_us=[list(r.rpc_durations) for r in replies
                          if r.trace["outcome"] == "published"] if microsecond_reads else [],
        observation_order_gaps_ns=db.observation_order_gaps_ns,
        injected_reversals=db.injected_reversals,
        injected_observations=len(db.observation_gaps_ns),
        injected_gap_max_ms=max(db.injected_gaps_ns, default=0)/1e6,
        bound_wait_max_ms=max(db.bound_waits_ns, default=0)/1e6,
        bound_wait_mean_ms=sum(db.bound_waits_ns)/max(1, len(db.bound_waits_ns))/1e6,
        max_published_observation_ms=max(((t["observed_at_ns"]-t["slot"]*2_000_000_000)/1e6
            for t in published), default=None),
        max_published_cycle_ms=max((t["cycle_us"]/1000 for t in published), default=None),
        **claim_intervals_ms(traces, bounded=not db.distributed,
                             offsets=dict(zip(boots, offsets, strict=True))),
        empty_claim_commits=sum(tx.final_rpc == "empty_commit" for tx in claim_txs),
        rollback_claims=sum(tx.final_rpc == "rollback" for tx in claim_txs),
        early_claim_reads=sum(tx.claim_at_ns is not None and tx.claim_at_ns < tx.slot*2_000_000_000
            for tx in db.transactions if tx.claim),
        out_of_window_worker_claims=sum(r.trace["claim_at_ns"] is not None
            and not r.trace["slot"]*2_000_000_000 <= r.trace["claim_at_ns"]
                <= r.trace["slot"]*2_000_000_000+250_000_000 for r in replies),
        worker_failed_without_claim=sum(r.trace["outcome"] == "failed"
            and r.trace["claim_at_ns"] is None and r.trace["rpc_count"] > 0 for r in replies),
        no_incumbent_slots=len(absent),
        no_incumbent_commits_per_slot=sum(commits[slot] for slot in absent)/max(1, len(absent)),
        previous_winner_failures=fraction("failed"), previous_winner_missed=fraction("missed"),
        unknown_ratio=sum(t["unknown_outcome"] for t in measured)/max(1, attempts),
        attempts=attempts, median_incumbency_streak=median(streaks) if streaks else 0,
        max_60_slot_commits=max(sum(commits[s] for s in range(slot, slot+60))/60
            for slot in range(START+10, START+slots-59)),
        max_60_slot_commits_including_warmup=max(sum(all_commits[s] for s in range(slot, slot+60))/60
            for slot in range(START, START+slots-59)),
        average_claim_transaction_ms=sum(tx.ended-tx.started for tx in claim_txs)*1000/max(1, len(claim_txs)),
        claim_lock_wait_seconds=sum(tx.lock_wait for tx in claim_txs), aborts=db.aborts,
        published_claim_at_ms=median((t["claim_at_ns"]-t["slot"]*2_000_000_000)/1e6 for t in published)
            if published else None,
        published_observed_at_ms=median((t["observed_at_ns"]-t["slot"]*2_000_000_000)/1e6 for t in published)
            if published else None,
        published_ack_ms=median((t["ack_at_us"]-t["slot"]*2_000_000)/1000 for t in published)
            if published else None,
        max_claim_contenders=max(sum(tx.slot == slot for tx in claim_txs) for slot in commits),
        # Storage-side facts, independent of whether an owner accepted a reply.
        claim_transactions_by_slot=[sum(tx.slot == slot for tx in claim_txs) for slot in sorted(commits)],
        durable_publication_slots=sorted(durable),
        worker_traces=[r.trace for r in replies],
        publication_history=db.publication_history,
        claim_identities=[(tx.index, tx.slot) for tx in db.transactions if tx.claim],
        durable_publication_rate=len(durable & commits.keys())/(slots-10),
        stalled_boots=sorted(stalled),
        post_ack_stalls=len(held),
        released=sum(t["unknown_outcome"] and t["cycle_us"] == t["rpc_count"] == 0 for t in measured),
        release_reasons={reason: sum(t.get("release_reason") == reason for t in measured)
            for reason in sorted({t["release_reason"] for t in measured if "release_reason" in t})})


def run_workers(clock, *callbacks):
    with ThreadPoolExecutor(max_workers=len(callbacks)) as pool:
        futures = [pool.submit(clock.worker, callback, index)
                   for index, callback in enumerate(callbacks)]
        clock.run(len(callbacks))
        return [future.result() for future in futures]
