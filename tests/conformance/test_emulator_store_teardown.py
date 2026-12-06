"""An emulator store closes its gRPC channels when its test ends.

A SpannerStore watches its channel's connectivity, and gRPC closes a watched
channel only after the watch's current poll (up to 200 ms) returns. A store
left open is freed later by the cyclic garbage collector, inside whichever
test triggers the collection, and that test's thread waits for every watched
close: the native shadow observation tests lost their real-time deadlines to
such pauses. See close_store_channels in spanner_emulator.py.
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.conformance.spanner_emulator import emulator_store


def _recording_store(monkeypatch, calls, *, sessions_error=None):
    class Transport:
        def close(self):
            calls.append("channels")

    class Database:
        spanner_api = SimpleNamespace(transport=Transport())

        def close(self):
            calls.append("sessions")
            if sessions_error is not None:
                raise sessions_error

    class Store:
        def __init__(self, **kwargs):
            self._database = Database()

    monkeypatch.setattr("trusted_router.storage_gcp.SpannerStore", Store)


@pytest.mark.parametrize("failure", [None, "body", "sessions"])
def test_teardown_closes_channels_after_sessions_on_every_exit(monkeypatch, failure):
    calls: list[str] = []
    _recording_store(monkeypatch, calls,
                     sessions_error=RuntimeError("sessions") if failure == "sessions" else None)
    if failure is None:
        with emulator_store("offline"):
            pass
    else:
        with pytest.raises(RuntimeError, match=failure), emulator_store("offline"):
            if failure == "body":
                raise RuntimeError("body")
    # Sessions are deleted over the open channel first; the channels close
    # even when the body or the session cleanup failed.
    assert calls == ["sessions", "channels"]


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
