"""Which of the fast path's members the router takes for front doors, on the
native Spanner emulator."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from google.cloud.spanner_v1 import COMMIT_TIMESTAMP

from tests.conformance.spanner_emulator import emulator_store
from trusted_router.services import fastpath_frontdoor as fd

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")

LONG_AGO = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


@pytest.mark.parametrize("backend", ["spanner-emulator"], ids=lambda backend: f"backend={backend}")
def test_only_serving_front_doors_are_called(
    backend: str, native_emulator_resources: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A node can serve with other roles alone: an auditor by itself joins under a
    name that is no address. One that stopped without leaving still says `serving`,
    and is told from the others by its heartbeat."""
    assert backend == "spanner-emulator"
    # A day in place of the seconds, so that a heartbeat written in this test is
    # recent however long the test takes.
    recent = "INTERVAL 10 SECOND"
    assert fd.FAST_PATH_FRONT_DOORS.count(recent) == 1
    monkeypatch.setattr(fd, "FAST_PATH_FRONT_DOORS", fd.FAST_PATH_FRONT_DOORS.replace(recent, "INTERVAL 86400 SECOND"))
    members = [
        ("10.0.0.1:8080", ["owner", "frontdoor", "auditor"], "serving"),
        ("10.0.0.2:8080", ["frontdoor"], "serving"),
        ("10.0.0.3:8080", ["owner", "frontdoor"], "leaving"),
        ("10.0.0.4:8080", ["owner"], "serving"),
        ("auditor-1", ["auditor"], "serving"),
    ]
    columns = ("address", "epoch", "roles", "state", "started_at", "heartbeat_at")
    _, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        with store._database.batch() as batch:
            batch.insert(
                "tr_fastpath_member",
                columns=columns,
                values=[(at, 1, roles, state, LONG_AGO, LONG_AGO) for at, roles, state in members],
            )
        assert fd.SpannerFrontDoors(store._database)() == fd.FrontDoors(others=("10.0.0.1:8080", "10.0.0.2:8080"))
        with store._database.batch() as batch:
            batch.update(
                "tr_fastpath_member",
                columns=("address", "heartbeat_at"),
                values=[(at, COMMIT_TIMESTAMP) for at, _, _ in members if at != "10.0.0.1:8080"],
            )
        assert fd.SpannerFrontDoors(store._database)() == fd.FrontDoors(("10.0.0.2:8080",), ("10.0.0.1:8080",))
