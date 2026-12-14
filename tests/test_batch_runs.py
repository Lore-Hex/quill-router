"""Pure store transitions for synthetic work, with no network or production setup."""
from __future__ import annotations

from dataclasses import replace

import pytest

from trusted_router.services.batch_runs import Binding, Job, Limits, Reservation, Run, RunRefused


@pytest.fixture
def run() -> Run:
    scope = Binding("example", "b" * 64, "demo", 1, 40)
    return Run(scope, 10, 30, Limits(7, 2, 90))


def batch(run: Run, *, pool: bool = False) -> Job:
    if pool:
        return Job(run.binding, "batch_pool_" + "b" * 32, "pool", 4, 50)
    return Job(run.binding, "batch_" + "a" * 32, "managed", 3, 40)


def test_lookup_uses_both_owner_fields(run: Run) -> None:
    scope = run.binding
    assert run.classify(scope.workspace_id, scope.api_key_lookup_hash, 10) == scope
    with pytest.raises(RunRefused):
        run.classify("elsewhere", scope.api_key_lookup_hash, 10)
    with pytest.raises(RunRefused):
        run.classify(scope.workspace_id, "f" * 64, 10)
    assert all(value not in repr(run) for value in ("example", "demo", "b" * 64))


@pytest.mark.parametrize("field,value", [
    ("workspace_id", " "), ("api_key_lookup_hash", "A" * 64), ("run", "Demo"),
    ("run", "d" * 41), ("generation", True), ("generation", 0), ("work_deadline", 0),
    ("generation", 1 << 64), ("work_deadline", 253_402_300_800),
])
def test_invalid_binding(run: Run, field: str, value: object) -> None:
    with pytest.raises(RunRefused):
        replace(run.binding, **{field: value})


@pytest.mark.parametrize("field,value", [
    ("kind", "native"), ("kind", "pool"), ("batch_id", "batch_" + "a" * 31),
    ("quantity", 0), ("quantity", 50_001), ("quantity", 1.0), ("body_bytes", (10 << 20) + 1),
])
def test_invalid_job(run: Run, field: str, value: object) -> None:
    with pytest.raises(RunRefused):
        replace(batch(run), **{field: value})


def test_interval_and_state_validation(run: Run) -> None:
    for delta in (
        {"submit_deadline": run.starts_at},
        {"submit_deadline": run.binding.work_deadline},
        {"halted": 0},
        {"last_permission_end": 41},
        {"outstanding_jobs": 1, "outstanding_bytes": 3},
        {"outstanding_bytes": 1},
    ):
        with pytest.raises(RunRefused):
            replace(run, **delta)
    with pytest.raises(RunRefused):
        Reservation(batch(run), closed=0)


def test_exact_limits_and_retry(run: Run) -> None:
    managed, pool = batch(run), batch(run, pool=True)
    assert managed.order_id == ""
    assert pool.order_id == "pool_" + "b" * 32
    first, one = run.reserve(managed, None, 10)
    assert first.reserve(managed, one, 11) == (first, one)
    second, two = first.reserve(pool, None, 29)
    assert (second.accepted_items, second.outstanding_jobs, second.outstanding_bytes) == (7, 2, 90)
    assert second.reserve(pool, two, 29) == (second, two)
    second.check_job(pool, two, 39)
    released, closed = second.close(pool, two)
    assert (released.accepted_items, released.outstanding_jobs, released.outstanding_bytes) == (7, 1, 40)
    assert released.close(pool, closed) == (released, closed)
    # Another open batch can account for the exact same amount of work.
    twin = replace(managed, batch_id="batch_" + "d" * 32)
    both, _ = first.reserve(twin, None, 12)
    remaining, ended = both.close(managed, one)
    with pytest.raises(RunRefused):
        remaining.reserve(managed, ended, 13)
    with pytest.raises(RunRefused):
        released.reserve(pool, closed, 29)
    with pytest.raises(RunRefused):
        released.reserve(replace(pool, batch_id="batch_pool_" + "c" * 32), None, 29)


@pytest.mark.parametrize("limits", [Limits(6, 2, 90), Limits(7, 1, 90), Limits(7, 2, 89)])
def test_each_independent_cap(run: Run, limits: Limits) -> None:
    state, _ = replace(run, limits=limits).reserve(batch(run), None, 10)
    with pytest.raises(RunRefused):
        state.reserve(batch(run, pool=True), None, 11)
    assert (state.accepted_items, state.outstanding_jobs, state.outstanding_bytes) == (3, 1, 40)


def test_first_uncertain_write_is_still_charged(run: Run) -> None:
    job = batch(run, pool=True)
    state, saved = run.reserve(job, None, 10)
    for other in (batch(run), replace(job, quantity=3), replace(job, body_bytes=4)):
        with pytest.raises(RunRefused):
            state.reserve(other, saved, 12)
        with pytest.raises(RunRefused):
            state.close(other, saved)
    assert state.reserve(job, saved, 12) == (state, saved)


def test_a_new_run_cannot_inherit_old_work(run: Run) -> None:
    job = batch(run)
    state, saved = run.reserve(job, None, 10)
    for binding in (
        replace(run.binding, generation=2), replace(run.binding, run="another"),
        replace(run.binding, work_deadline=41),
    ):
        other = replace(state, binding=binding)
        with pytest.raises(RunRefused):
            other.reserve(job, None, 10)
        with pytest.raises(RunRefused):
            other.check_job(job, saved, 10)
        with pytest.raises(RunRefused):
            other.record_permission(job.binding, 15, 16)
        with pytest.raises(RunRefused):
            other.close(job, saved)


def test_deadlines_are_exclusive(run: Run) -> None:
    job = batch(run)
    with pytest.raises(RunRefused):
        run.reserve(job, None, 9)
    with pytest.raises(RunRefused):
        run.reserve(job, None, 30)
    state, saved = run.reserve(job, None, 29)
    state.check_job(job, saved, 30)
    with pytest.raises(RunRefused):
        state.check_job(job, saved, 40)
    for invalid_end in (30, 41):
        with pytest.raises(RunRefused):
            state.record_permission(job.binding, 30, invalid_end)


def test_halt_fences_cached_dispatch_but_keeps_cleanup(run: Run) -> None:
    job = batch(run)
    state, saved = run.reserve(job, None, 10)
    state = state.record_permission(job.binding, 12, 26).record_permission(job.binding, 13, 20)
    assert not state.stop_confirmed(job.binding, earliest_boot_time=26, stub_closed=True)
    stopped = state.halt()
    assert stopped.halt() == stopped
    for check in (
        lambda: stopped.reserve(job, saved, 14),
        lambda: stopped.reserve(batch(run, pool=True), None, 14),
        lambda: stopped.check_job(job, saved, 14),
        lambda: stopped.record_permission(job.binding, 14, 30),
    ):
        with pytest.raises(RunRefused):
            check()
    assert not stopped.stop_confirmed(job.binding, earliest_boot_time=25, stub_closed=True)
    assert not stopped.stop_confirmed(job.binding, earliest_boot_time=26, stub_closed=False)
    assert not stopped.stop_confirmed(job.binding, earliest_boot_time=26, stub_closed=1)
    assert stopped.stop_confirmed(job.binding, earliest_boot_time=26, stub_closed=True)
    end, closed = stopped.close(job, saved)
    assert closed.closed and end.halted
    assert (end.accepted_items, end.outstanding_jobs, end.outstanding_bytes) == (3, 0, 0)


def test_confirmation_requires_evidence_for_the_same_run(run: Run) -> None:
    first = run.halt()
    assert first.stop_confirmed(run.binding, stub_closed=True, earliest_boot_time=None)
    issued = run.record_permission(run.binding, 11, 14).halt()
    assert not issued.stop_confirmed(run.binding, stub_closed=True, earliest_boot_time=None)
    assert not issued.stop_confirmed(replace(run.binding, generation=2),
                                     stub_closed=True, earliest_boot_time=20)


@pytest.mark.parametrize("delta", [
    {},
    {"accepted_items": 2, "outstanding_jobs": 1, "outstanding_bytes": 40},
    {"accepted_items": 3, "outstanding_jobs": 1, "outstanding_bytes": 41},
    {"accepted_items": 4, "outstanding_jobs": 2, "outstanding_bytes": 40},
    {"accepted_items": 3, "outstanding_jobs": 2, "outstanding_bytes": 41},
])
def test_unaccounted_reservation(run: Run, delta: dict[str, int]) -> None:
    job = batch(run) if delta else replace(batch(run), quantity=1, body_bytes=1)
    saved = Reservation(job)
    snapshot = replace(run, **delta)
    with pytest.raises(RunRefused):
        snapshot.check_job(job, saved, 12)
    with pytest.raises(RunRefused):
        snapshot.close(job, saved)
