"""Spend a warm-drain pass budget only with time a test injects.

drain_pass and its slots measure the pass budget with
settle_outbox_worker.time.monotonic. In production a pass that runs out of
budget leaves its due rows to the worker's next pass. A test that asserts on
one pass or one slot must not let runner load spend that budget: a shard
worker that stalls past it ends the pass before it reaches the row, as on
main's CI run 47524385283.

injected_pass_time(monkeypatch) pins that clock for a block and yields the
clock a test must compute its slot deadlines from. A test that patches
time.monotonic still drives the pass, because the patched function wins over
the fixed instant. A test that installed its own settle_outbox_worker.time
keeps it, before or inside the block.
"""
from __future__ import annotations

import datetime as dt
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from trusted_router import storage_gcp_settle_outbox
from trusted_router.services import settle_outbox_drain, settle_outbox_worker


def is_real_monotonic(clock: Any) -> bool:
    # Recognize the interpreter's clock by what it is. A reference taken at
    # import would be a test's patch if one was active then.
    return (isinstance(clock, types.BuiltinFunctionType) and clock.__name__ == 'monotonic'
            and getattr(clock, '__self__', None) is time)


class PassClock:
    """A fixed instant, until a test patches time.monotonic: then that patch."""

    instant = 0.0

    def monotonic(self) -> float:
        current = time.monotonic
        return self.instant if is_real_monotonic(current) else current()

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


@contextmanager
def injected_pass_time(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Pin the worker's pass clock; pass the test's function-scoped monkeypatch.

    The pin is recorded in that monkeypatch, ahead of anything the test patches
    inside the block. Its teardown undoes those later patches first and this
    record last, so the test always ends on the real time module, even when it
    patched settle_outbox_worker.time inside the block (that patch saved this
    pin as its value to restore).
    """
    if settle_outbox_worker.time is not time:
        # The test already controls the worker's clock; never replace it.
        yield settle_outbox_worker.time
        return
    clock = PassClock()
    monkeypatch.setattr(settle_outbox_worker, 'time', clock)
    try:
        yield clock
    finally:
        # Unpin at once, unless the test installed its own clock inside the block.
        if settle_outbox_worker.time is clock:
            settle_outbox_worker.time = time


@contextmanager
def injected_claim_time() -> Iterator[None]:
    """One UTC instant for a claim and every check of its lease in a block, and
    one instant for the drain's own pass budget (settle_outbox_drain._monotonic).

    The outbox stamps a claim's end with its own UTC clock, and the drain, the
    worker, the resolve and the zero-reap records read that end against UTC
    again. A pass that stalls past the lease (30 s in the tests) gives the row
    up, by design; a test that asserts on one pass must not let the runner
    decide it. A test that set the outbox's clock itself keeps it.
    """
    stamp = storage_gcp_settle_outbox._iso_now
    if (stamp.__module__, stamp.__qualname__) != (storage_gcp_settle_outbox.__name__, "_iso_now"):
        yield
        return
    instant = dt.datetime.now(dt.UTC).replace(microsecond=0)

    class Pinned(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:  # type: ignore[override]
            return instant.astimezone(tz)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage_gcp_settle_outbox, "_iso_now", lambda: instant.isoformat().replace("+00:00", "Z"),
        )
        if is_real_monotonic(settle_outbox_drain._monotonic):
            patch.setattr(settle_outbox_drain, "_monotonic", PassClock().monotonic)
        for reader in (settle_outbox_drain, settle_outbox_worker):
            if reader.dt is dt:
                patch.setattr(reader, "dt", types.SimpleNamespace(
                    UTC=dt.UTC, datetime=Pinned, timedelta=dt.timedelta, timezone=dt.timezone,
                ))
        yield


def pin_every_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each drain tick of the test, the route's too, at the instant it
    starts (injected_claim_time). Not one instant for the test: a row stamped a
    second later by another clock would not be due.

    The drain's budget clock stands still for the whole test (PassClock), since
    the leased pass that follows a drain reads it too. A clock the test sets
    itself is the one read."""
    from trusted_router.routes.internal import gateway

    if is_real_monotonic(settle_outbox_drain._monotonic):
        monkeypatch.setattr(settle_outbox_drain, "_monotonic", PassClock().monotonic)
    drain = settle_outbox_drain.drain_settle_outbox

    def drain_at_one_instant(*args: Any, **kwargs: Any) -> dict[str, Any]:
        with injected_claim_time():
            return drain(*args, **kwargs)

    monkeypatch.setattr(settle_outbox_drain, "drain_settle_outbox", drain_at_one_instant)
    monkeypatch.setattr(gateway, "drain_settle_outbox", drain_at_one_instant)
