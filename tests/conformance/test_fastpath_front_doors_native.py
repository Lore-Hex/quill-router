"""Which of the fast path's members the router takes for front doors, on the
native Spanner emulator."""

from __future__ import annotations

from typing import Any

import pytest
from google.cloud.spanner_v1 import COMMIT_TIMESTAMP

from tests.conformance.spanner_emulator import emulator_store
from trusted_router.services.fastpath_frontdoor import SpannerFrontDoors

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")


@pytest.mark.parametrize("backend", ["spanner-emulator"], ids=lambda backend: f"backend={backend}")
def test_only_serving_front_doors_are_called(backend: str, native_emulator_resources: Any) -> None:
    """A node can serve with other roles alone: an auditor by itself joins under a
    name that is no address."""
    assert backend == "spanner-emulator"
    members = [
        ("10.0.0.1:8080", ["owner", "frontdoor", "auditor"], "serving"),
        ("10.0.0.2:8080", ["frontdoor"], "serving"),
        ("10.0.0.3:8080", ["owner", "frontdoor"], "leaving"),
        ("10.0.0.4:8080", ["owner"], "serving"),
        ("auditor-1", ["auditor"], "serving"),
    ]
    _, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        with store._database.batch() as batch:
            batch.insert(
                "tr_fastpath_member",
                columns=("address", "epoch", "roles", "state", "started_at", "heartbeat_at"),
                values=[(at, 1, roles, state, COMMIT_TIMESTAMP, COMMIT_TIMESTAMP) for at, roles, state in members],
            )
        assert SpannerFrontDoors(store._database)() == ("10.0.0.1:8080", "10.0.0.2:8080")
