"""tests/spanner_races.py must let a test fail for each thing it promises."""

from __future__ import annotations

import threading
import time

import pytest

from tests.fakes.spanner import make_fake_store
from tests.spanner_races import freeze_spanner_clock, run_threads
from trusted_router import storage_gcp_io


def test_a_failure_in_any_worker_is_the_tests() -> None:
    ran = threading.Event()

    def fail() -> None:
        raise ValueError("lost")

    with pytest.raises(ValueError, match="lost"):
        run_threads([ran.set, fail], within=1)
    assert ran.is_set()


@pytest.mark.parametrize("through_the_transport", [False, True])
def test_a_workers_sleeps_take_no_time_and_are_held_to_its_limit(
    monkeypatch: pytest.MonkeyPatch, through_the_transport: bool,
) -> None:
    clock = freeze_spanner_clock(monkeypatch)
    started = clock.monotonic()

    def backoff() -> None:
        for _ in range(3):
            (storage_gcp_io.time if through_the_transport else time).sleep(1_000_000)

    run_threads([backoff, backoff], within=3_000_000)
    with pytest.raises(AssertionError, match="a worker slept 3000000.000s, over 2999999s"):
        run_threads([backoff], within=2_999_999)
    assert clock.monotonic() - started == (9_000_000 if through_the_transport else 0)


def test_a_race_whose_workers_never_meet_fails() -> None:
    _store, db = make_fake_store()
    with pytest.raises(AssertionError, match="never met"):
        run_threads([lambda: None, lambda: None], within=1, db=db)
    assert db._ready_barrier is None


def test_a_worker_that_fails_before_the_meeting_does_not_hold_up_the_others() -> None:
    _store, db = make_fake_store()

    def fail() -> None:
        raise ValueError("before it commits")

    with pytest.raises(ValueError, match="before it commits"):
        run_threads([lambda: db.run_in_transaction(lambda _transaction: None), fail], within=1, db=db)
    assert db._ready_barrier is None
