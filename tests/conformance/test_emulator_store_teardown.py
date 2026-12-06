"""An emulator store closes its gRPC channels when its test ends.

A SpannerStore watches its channel's connectivity, and gRPC closes a watched
channel only after the watch's current poll (up to 200 ms) returns. A store
left open is freed later by the cyclic garbage collector, inside whichever
test triggers the collection, and that test's thread waits for every watched
close: the native shadow observation tests lost their real-time deadlines to
such pauses. See close_store_channels in spanner_emulator.py.
"""
from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.conformance.spanner_emulator import emulator_store


def _recording_store(monkeypatch, calls, failing):
    def step(name):
        calls.append(name)
        if name in failing:
            raise RuntimeError(name)

    class Transport:
        def close(self):
            step("channels")

    class Database:
        spanner_api = SimpleNamespace(transport=Transport())

        def close(self):
            step("sessions")

    class Store:
        def __init__(self, **kwargs):
            self._database = Database()

    def reader(**kwargs):
        if "reader" in failing:
            raise RuntimeError("reader")
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr("trusted_router.storage_gcp.SpannerStore", Store)
    monkeypatch.setattr("tests.fakes.analytics_pipeline.OutboxAnalyticsReader", reader)


# Each case lists the failing steps in the order they happen: the reader is
# built before the body runs, the sessions close after it, the channels last.
@pytest.mark.parametrize("failing", [
    (),
    ("reader",),
    ("body",),
    ("sessions",),
    ("channels",),
    ("reader", "channels"),
    ("body", "sessions"),
    ("body", "channels"),
    ("sessions", "channels"),
    ("body", "sessions", "channels"),
], ids=lambda failing: "+".join(failing) or "clean")
def test_teardown_closes_channels_and_raises_the_first_failure(monkeypatch, failing):
    calls: list[str] = []
    _recording_store(monkeypatch, calls, failing)
    with ExitStack() as stack:
        raised = stack.enter_context(pytest.raises(RuntimeError)) if failing else None
        with emulator_store("offline"):
            if "body" in failing:
                raise RuntimeError("body")
    # Sessions are deleted over the open channel first. The channels close
    # whatever failed, including a store that failed before its test began.
    assert calls == ["sessions", "channels"]
    if raised is not None:
        # The first failure propagates; each later teardown failure rides on
        # it as a note instead of replacing it.
        assert str(raised.value) == failing[0]
        assert getattr(raised.value, "__notes__", []) == [
            f"emulator_store teardown also failed: {RuntimeError(later)!r}" for later in failing[1:]
        ]


@pytest.mark.xdist_group("conformance-spanner-emulator")
@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_exited_store_refuses_calls_on_its_watched_channel(native_emulator_resources, backend):
    _, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        assert store.get_user("absent-" + uuid4().hex) is None
        api = store._database.spanner_api
        session = store._database.name + "/sessions/absent"
    # The real SDK transport reaches the store's channels: nothing is left
    # open for the garbage collector to close in a later test.
    with pytest.raises(ValueError, match="[Cc]losed"):
        api.get_session(name=session, timeout=1)
