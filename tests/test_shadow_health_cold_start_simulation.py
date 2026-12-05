"""The lock-modelling simulator's own model, and real publishers run on it.

tests/shadow_health_cold_start_simulation.py is a helper module: its name has
no test_ prefix, so pytest never collected the tests it used to hold. They
live here now. The first four check the simulator itself (FIFO locks without
reader barging, a shared lock held through its Rollback RPC, an upgrade
deadlock aborting the younger transaction through the real claim wrapper, the
fake SDK's retry backoff), which the claim-contention and health simulations
rely on. The rest run the real publisher and owner on it: a post-ack stall, a
pre-boundary server stamp, an injected observation-ordering fault, and three
real-thread asyncio owners for one wall-clock slot, rerun only when the host
stalled them.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import sys
import threading
import time
import warnings
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import Aborted

from tests.shadow_health_cold_start_simulation import (
    START,
    Clock,
    Database,
    Reader,
    modules,
    run_workers,
    simulate_lifecycle,
)
from tests.shadow_observation_hygiene import package_hygiene  # noqa: F401
from trusted_router.async_settle_shadow_v2_a1_health import (
    PUBLISHER_SLOT_TRACE,
    validate_publisher_traces,
)
from trusted_router.async_settle_shadow_v2_schema import POLICY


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
    storage, _ = modules()
    clock = Clock()
    # Use valid contemporary schema timestamps for real claim() callbacks.
    clock.now = 896313600 * 2.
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
    publisher.sleep = clock.sleep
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


# A real-thread attempt that the host stalled is discarded, never asserted on.
# Two harness-only probes, an event-loop task and an OS thread, sleep
# STALL_PROBE_SECONDS at a time (the owners' own loop cadence) and record how
# late they wake; neither touches a service or the database. A wake later than
# STALL_LATE_SECONDS is a stall. Earlier ones are timer slack: thread sleeps on
# macOS wake about 5 ms late, idle or loaded, and on Linux far less.
#
# Only the thread probe decides. It just sleeps, so it loses time only to the
# host or to a thread holding the GIL in C, as a GC pass does; both stall the
# workers too, and both show on the loop probe as well. Time lost on the loop
# probe alone means the loop thread itself was blocked, in owner code or a
# GIL-releasing call, which points at the product: that attempt is asserted on.
# A stop after the last slot ended is discarded whatever the probes saw, since
# owners may have ticked in the next slot.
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

# A test-only latency guard on the winner's observe path, from its admitted
# cycle start (the trace's claim_start_us) to its observation; the product's
# 250 ms bound from the slot boundary stays as it is. The fake serves that path
# in about 85 ms (at most 94 ms under heavy load), and this bound leaves room for
# a host stall within the probe's 30 ms budget on top. The 250 ms bound alone
# would let some 150 ms of added latency pass; this one catches about 45 ms or
# more. Measured from the owner's own start, it does not fail a correct owner
# that a loaded host starts late. It is not a production contract.
OBSERVE_PATH_WITHIN_SECONDS = .13


class HostStallWarning(UserWarning):
    """A real-thread attempt was discarded because the host stalled it."""


class StallProbe:
    """When an idle event-loop task and an idle thread woke, and how late."""

    def __init__(self):
        self.wakes = {"loop": [], "thread": []}  # (monotonic wake time, seconds late)
        self.since = float("-inf")
        self.done = threading.Event()
        self.task = asyncio.create_task(self.watch_loop())
        self.thread = threading.Thread(target=self.watch_thread, daemon=True)
        self.thread.start()

    async def watch_loop(self):
        while not self.done.is_set():
            before = time.monotonic()
            await asyncio.sleep(STALL_PROBE_SECONDS)
            woke = time.monotonic()
            self.wakes["loop"].append((woke, woke-before-STALL_PROBE_SECONDS))

    def watch_thread(self):
        while not self.done.is_set():
            before = time.monotonic()
            time.sleep(STALL_PROBE_SECONDS)
            woke = time.monotonic()
            self.wakes["thread"].append((woke, woke-before-STALL_PROBE_SECONDS))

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
    """
    late = {name: [lag for woke, lag in samples if woke >= since] for name, samples in wakes.items()}
    lost = {name: round(sum(lag for lag in lags if lag > STALL_LATE_SECONDS), 3)
            for name, lags in late.items()}
    reasons = [f"thread_probe_lost_{lost['thread']}s"] if lost["thread"] > STALL_BUDGET_SECONDS else []
    if overran:
        reasons.append("stopped_after_last_slot")
    return dict(reasons=reasons, lost_seconds=lost,
                loop_only=lost["loop"] > STALL_BUDGET_SECONDS >= lost["thread"],
                start_late_seconds=round(start_late, 3), stop_late_seconds=round(stop_late, 3),
                max_wake_late_seconds=round(max([0., *late["loop"], *late["thread"]]), 3))


LOOP_ONLY_NOTE = ("only the event loop lost time, so the loop thread itself was blocked "
                  "(owner code or a GIL-releasing call), not the host")


@pytest.mark.asyncio
async def test_real_threads_asyncio_owner_smoke(caplog):
    # One slot suffices: three real workers can claim, publish, lose and deliver
    # to each owner in that slot.
    await real_threads_asyncio_owner(caplog, slots=1)


def canned_attempt(attempt, *, loop=0., thread=0., overran=False, fails=False):
    """An attempt result with these probe losses, classified by stall_summary, in no real time."""
    wakes = {"loop": [(1., loop)], "thread": [(1., thread)]}
    return SimpleNamespace(result=dict(attempt=attempt, stall=stall_summary(wakes, since=float("-inf"), overran=overran)),
                           fails=fails)


STALLED, LOOP_ONLY = dict(loop=.3, thread=.3), dict(loop=.3)


@pytest.mark.asyncio
@pytest.mark.parametrize("script, raises, runs, checked, warned", [
    pytest.param([STALLED, {}], None, 2, [2], 1, id="stalled_then_clean"),
    pytest.param([dict(fails=True), {}], AssertionError, 1, [1], 0, id="clean_failure_is_not_retried"),
    pytest.param([STALLED]*STALL_ATTEMPTS, pytest.fail.Exception, STALL_ATTEMPTS, [], STALL_ATTEMPTS,
                 id="every_attempt_stalled"),
    pytest.param([dict(LOOP_ONLY, fails=True), {}], AssertionError, 1, [1], 0, id="loop_only_loss_is_asserted"),
    pytest.param([dict(LOOP_ONLY, overran=True), {}], None, 2, [2], 1, id="overrun_is_discarded"),
    pytest.param([dict(LOOP_ONLY, overran=True)]*STALL_ATTEMPTS, pytest.fail.Exception, STALL_ATTEMPTS, [],
                 STALL_ATTEMPTS, id="every_attempt_overran_with_loop_only_loss"),
])
async def test_real_threads_asyncio_owner_retries_only_stalled_attempts(
        monkeypatch, caplog, script, raises, runs, checked, warned):
    """The retry policy, on canned attempts: a clean attempt is asserted on, pass or fail.

    Each script carries a clean, passing attempt after the one that must be
    asserted on, so retrying a clean failure would pass instead of raising.
    """
    module = sys.modules[__name__]
    ran, seen = [], []

    async def run(caplog, *, slots, attempt, stall=None):
        ran.append(attempt)
        return canned_attempt(attempt, **script[attempt-1])

    def check(run):
        seen.append(run.result["attempt"])
        assert not run.fails, "canned failing attempt"

    monkeypatch.setattr(module, "real_threads_asyncio_run", run)
    monkeypatch.setattr(module, "check_real_threads_asyncio_owner", check)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        if raises is None:
            final, discarded = await real_threads_asyncio_owner(caplog, slots=1)
            assert final.result["attempt"] == runs and len(discarded) == runs-1
        else:
            with pytest.raises(raises) as error:
                await real_threads_asyncio_owner(caplog, slots=1)
            if script[0].get("loop") and not script[0].get("thread"):
                assert LOOP_ONLY_NOTE in "".join(getattr(error.value, "__notes__", [str(error.value)]))
    assert ran == list(range(1, runs+1)) and seen == checked
    stalls = [str(w.message) for w in caught if issubclass(w.category, HostStallWarning)]
    assert len(stalls) == warned
    if script[0].get("overran"):
        assert LOOP_ONLY_NOTE in stalls[0]


@pytest.mark.asyncio
async def test_stall_probe_tells_a_host_stall_from_a_blocked_loop():
    """A GIL held in C stalls both probes; a GIL-releasing block stalls only the loop's."""
    libc = ctypes.PyDLL(None)  # PyDLL calls keep the GIL held, as a GC pass does.

    async def probe(block):
        watch = StallProbe()
        await asyncio.sleep(.03)
        block()
        await asyncio.sleep(.03)
        await watch.stop()
        return watch.summary()

    held = await probe(lambda: libc.usleep(150_000))
    assert held["lost_seconds"]["loop"] > STALL_BUDGET_SECONDS
    assert held["lost_seconds"]["thread"] > STALL_BUDGET_SECONDS
    assert held["reasons"] and not held["loop_only"]

    blocked = await probe(lambda: time.sleep(.15))
    assert blocked["lost_seconds"]["loop"] > STALL_BUDGET_SECONDS
    assert blocked["lost_seconds"]["thread"] <= STALL_BUDGET_SECONDS
    assert not blocked["reasons"] and blocked["loop_only"]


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
    # count from anywhere else. Canned wakes replace the stopped probe's own.
    # A loop blocked across the boundary, as a stall would, must not move it:
    # counting from the late wake instead would drop the stall's long wake.
    watch = StallProbe()
    await watch.stop()
    before = time.monotonic()
    boundary = time.time()+.02
    after = time.monotonic()
    asyncio.get_running_loop().call_later(.01, time.sleep, .1)
    await watch.sleep_until(boundary)
    assert time.monotonic() > after+.1
    assert before+.018 <= watch.since <= after+.022
    watch.wakes = {"loop": [(watch.since-.05, .3)], "thread": [(watch.since-.05, .3), (watch.since+.12, .2)]}
    assert watch.summary()["lost_seconds"] == {"loop": 0, "thread": .2}


class SteppedClock:
    """Wall and monotonic clocks that move only when slept on.

    Each ``wall_lag`` entry holds the wall clock back by that much on one
    sleep, as NTP slewing or a step back would; later sleeps move both alike.
    """

    def __init__(self, *wall_lag):
        self.wall, self.mono, self.wall_lag, self.sleeps = 1024., 64., list(wall_lag), []

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.mono += seconds
        self.wall += seconds-(self.wall_lag.pop(0) if self.wall_lag else 0)


async def test_boundary_wait_ends_at_the_boundary_and_never_past_its_cap():
    """A controlled clock, so a descheduled host cannot fail it: the wait ends
    exactly at the wall-clock boundary, waits out a sleep the wall clock cut
    short, and never runs more than 50 ms past the boundary on the monotonic
    clock. The offsets are binary fractions, so the clock arithmetic is exact.
    """
    watch = StallProbe()
    await watch.stop()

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
    """Assert fully on the first attempt that the host did not stall.

    The slots are real, so a host that stops running this process for a while
    makes owners miss their admission windows or tick past the last slot, and
    no assertion can tell that from a defect. StallProbe measures it. A stalled
    attempt is printed and warned about, then rerun, at most ``attempts``
    times in all; if every attempt stalled, the test fails. Any other attempt
    is asserted on, pass or fail.
    """
    discarded = []
    for attempt in range(1, attempts+1):
        run = await real_threads_asyncio_run(caplog, slots=slots, attempt=attempt, stall=stall)
        print(json.dumps(run.result))  # Captured: shown when the test fails.
        verdict = run.result["stall"]
        note = f" ({LOOP_ONLY_NOTE})" if verdict["loop_only"] else ""
        if not verdict["reasons"]:
            try:
                check_real_threads_asyncio_owner(run)
            except AssertionError as error:
                if note:
                    error.add_note(f"real-thread attempt {attempt}: {LOOP_ONLY_NOTE}")
                raise
            return run, discarded
        warnings.warn(f"real-thread attempt {attempt} discarded, stalled host{note}: "
                      f"{json.dumps(verdict)}", HostStallWarning, stacklevel=2)
        discarded.append(run)
    loop_only = any(run.result["stall"]["loop_only"] for run in discarded)
    pytest.fail(f"every one of {attempts} real-thread attempts stalled, so none was asserted on"
                + (f"; in some {LOOP_ONLY_NOTE}" if loop_only else "") + ": "
                + json.dumps([run.result["stall"] for run in discarded]))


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
    probe = None
    def capture(day, trace):
        PUBLISHER_SLOT_TRACE(trace)
        traces.append(dict(trace))

    # Begin at an actual UTC slot boundary, with ordinary wall/monotonic clocks
    # throughout. No patched sleeps or owner-loop facsimile. The services are
    # built before the boundary, so the only work between the boundary and
    # their first ticks is starting three tasks: building them inside the
    # 250 ms admission window could make every candidate miss on a loaded
    # runner.
    try:
        for _ in range(3):
            settings = Settings(environment="test", async_settle_shadow_policy=POLICY,
                async_settle_shadow_workspaces="ws", source_revision="a"*40)
            settings.async_settle_shadow_health_region = settings.effective_serving_region
            svc = RecordingService(settings, storage.ObservationStore(db))
            svc.traces.append = capture
            # This reproduction isolates publishers: no evidence persistence,
            # session-recovery transport or admission observer traffic.
            svc.next_flush = float("inf")
            services.append(svc)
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
        # Probe from before the boundary, so a stall spanning it is seen.
        probe = StallProbe()
        await probe.sleep_until(first_slot*2)
        started = time.monotonic()
        if stall is not None:
            stall(attempt, asyncio.get_running_loop())
        for svc in services:
            tasks.append(asyncio.create_task(svc.run()))
        start_late = time.time()-first_slot*2
        stop_at = (first_slot+slots-1)*2+.8
        await asyncio.sleep(stop_at-time.time())
    finally:
        stopped_at = time.time()
        for svc in services:
            svc.stopped.set()
        if probe is not None:
            await probe.stop()
        await asyncio.gather(*tasks)
        for svc in services:
            if svc.publisher_job is not None:
                await asyncio.wait_for(svc.publisher_job, 3)
            for executor in (svc.publisher_executor, svc.evidence_executor, svc.session_executor):
                executor.shutdown(wait=True, cancel_futures=True)
            await svc.runtime_stop.close()  # Its poller would outlive a discarded attempt.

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
        publisher=publisher, first_slot=first_slot, slots=slots, releases=releases, diagnostics=diagnostics)


def check_real_threads_asyncio_owner(run):
    """Every smoke assertion, for an attempt the host did not stall."""
    traces, db, services, deliveries = run.traces, run.db, run.services, run.deliveries
    publisher, first_slot, slots = run.publisher, run.first_slot, run.slots
    releases, diagnostics = run.releases, run.diagnostics
    assert len(traces) == len({(t["boot"], t["slot"]) for t in traces}) == len(services)*slots
    assert {t["slot"] for t in traces} == set(range(first_slot, first_slot+slots))
    assert len(db.worker_threads) >= 2 and threading.get_ident() not in db.worker_threads
    published = [t for t in traces if t["outcome"] == "published"]
    assert len(published) == len({t["slot"] for t in published}) > 0
    slow = [(t["boot"], (t["observed_at_ns"]-t["claim_start_us"]*1000)/1e6) for t in published
            if t["observed_at_ns"]-t["claim_start_us"]*1000 > round(OBSERVE_PATH_WITHIN_SECONDS*1e9)]
    assert not slow, f"observe paths over {OBSERVE_PATH_WITHIN_SECONDS}s from the admitted start (ms): {slow}"
    assert db.claim_commits > 0
    assert any(t["outcome"] == "lost_claim" for t in traces)
    assert len(diagnostics) >= len(releases)
    for svc in services:
        assert deliveries.get(svc.journal.boot)
        assert set(deliveries[svc.journal.boot]) == {threading.get_ident()}
        assert svc.state.job is None and not svc.publisher_worker_active.is_set()
        for predicate in (publisher.lifecycle.accounted_once, publisher.lifecycle.conservation,
                          publisher.lifecycle.lifetime_coverage):
            assert predicate(svc.state)
        for day in svc.state.days:
            rows = [t for t in traces if t["boot"] == svc.journal.boot and t["day"] == day.day]
            validate_publisher_traces(dict(svc.counters[day.day]["publisher"]), rows,
                day=day.day, boot=svc.journal.boot, first_slot=rows[0]["slot"], last_slot=rows[-1]["slot"])
