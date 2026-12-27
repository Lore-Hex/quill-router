"""A designed retryable answer is not a Sentry error event (QUILL-ROUTER-EE, -DV, -H3).

The raise sites log the cause; the caller retries or starts over by design.
The end-to-end test runs the real Sentry SDK with the production integrations
and `before_send`, so it fails if the SDK stops handing the exception over in
the hint shape `before_send` reads.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from tests.patience import HANG
from trusted_router.config import Settings
from trusted_router.errors import ExpectedHTTPException, api_error, expected_api_error
from trusted_router.sentry_config import before_send, reset_sentry_floodgate_for_tests


@pytest.fixture(autouse=True)
def reset_budget():
    reset_sentry_floodgate_for_tests(settings=Settings(environment="test"))
    yield
    reset_sentry_floodgate_for_tests()


def _event(exc: HTTPException) -> dict[str, Any] | None:
    event: dict[str, Any] = {
        "exception": {"values": [{"type": "HTTPException", "value": str(exc.detail)}]},
        "transaction": "gateway.heartbeat",
        "transaction_info": {"source": "component"},
    }
    return before_send(event, {"exc_info": (type(exc), exc, None)})


def test_expected_answer_is_dropped_and_the_same_answer_from_api_error_is_kept() -> None:
    args = (503, "Stage D heartbeat owner unavailable; retry", "service_unavailable")
    expected = expected_api_error(*args, headers={"Retry-After": "1"})
    ordinary = api_error(*args, headers={"Retry-After": "1"})
    assert isinstance(expected, ExpectedHTTPException)
    # The client sees exactly the same response either way.
    assert (expected.status_code, expected.detail, expected.headers) == (
        ordinary.status_code, ordinary.detail, ordinary.headers,
    )
    assert _event(expected) is None
    assert _event(ordinary) is not None


# In a child process, as in test_sentry_no_module_scan.py: the integrations
# patch Starlette and FastAPI for good, and the SDK leaves a thread and its own
# marks on the process, none of which may reach the tests that run after.
_CHILD = r"""
import json

import sentry_sdk
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sentry_sdk.transport import Transport

from trusted_router.config import Settings
from trusted_router.errors import api_error, expected_api_error
from trusted_router.sentry_config import (
    SENTRY_FAILED_REQUEST_STATUS_CODES,
    before_send,
    reset_sentry_floodgate_for_tests,
)

events = []


class Captured(Transport):
    def capture_envelope(self, envelope):
        events.extend(item.payload.json for item in envelope.items if item.type == "event")


reset_sentry_floodgate_for_tests(settings=Settings(environment="test"))
app = FastAPI()


@app.get("/expected")
def expected():
    raise expected_api_error(503, "Google did not respond; please sign in again", "service_unavailable")


@app.get("/ordinary")
def ordinary():
    raise api_error(503, "Settlement durability is temporarily unavailable", "service_unavailable")


sentry_sdk.init(
    dsn="https://public@sentry.invalid/1",
    transport=Captured(),
    default_integrations=False,
    integrations=[
        integration(
            transaction_style="endpoint",
            failed_request_status_codes=SENTRY_FAILED_REQUEST_STATUS_CODES,
        )
        for integration in (StarletteIntegration, FastApiIntegration)
    ],
    before_send=before_send,
)
with TestClient(app) as http:
    statuses = [http.get(path).status_code for path in ("/expected", "/ordinary")]
sentry_sdk.flush()
print(json.dumps({
    "statuses": statuses,
    "events": [[value["value"] for value in event["exception"]["values"]] for event in events],
}))
"""


def test_the_real_sdk_drops_only_the_expected_503() -> None:
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    done = subprocess.run(  # noqa: S603 - fixed script, this interpreter, no shell
        [sys.executable, "-c", _CHILD], capture_output=True, text=True, timeout=HANG, check=False, env=env,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    assert seen["statuses"] == [503, 503]
    assert len(seen["events"]) == 1, seen
    assert any("Settlement durability" in value for value in seen["events"][0])


def test_lease_headroom_503_is_dropped_with_the_same_response() -> None:
    """QUILL-ROUTER-HX: a workspace's credits held by its own in-flight
    requests is a designed, retryable authorize answer. The INFO line
    billing.lease_headroom_unavailable (and its log-based counter) is the
    signal, so the 503 is not a Sentry error event; the enclave still gets
    the same status, body and Retry-After."""
    from types import SimpleNamespace

    from trusted_router.routes.internal import gateway

    error = gateway._lease_headroom_error(
        SimpleNamespace(id="ws-1"), reservation=82_960, estimate=82_960,
        key_id="key-hash", request_id="req-1", trace_id="-",
    )
    assert isinstance(error, HTTPException)
    ordinary = api_error(
        503, gateway.LEASE_HEADROOM_MESSAGE, "service_unavailable",
        headers={"Retry-After": "1"},
    )
    assert (error.status_code, error.detail, error.headers) == (
        ordinary.status_code, ordinary.detail, ordinary.headers,
    )
    assert error.detail["error"]["message"] == (
        "This workspace's credits are held by requests in flight; retry shortly."
    )
    assert _event(error) is None


def test_authorize_contention_503_is_dropped_with_the_same_response() -> None:
    """The escrow-conflict arm of authorize: the workspace's own concurrent
    requests exhausted OCC retries on its hot row. The raise site refunds the
    escrow and logs billing.authorize_conflict_after_escrow, so the retryable
    503 is not a Sentry error event; the response is unchanged."""
    from trusted_router.routes.internal import gateway

    error = gateway._authorize_contention_error()
    ordinary = api_error(
        503, "Authorization contention; retry shortly.", "service_unavailable",
        headers={"Retry-After": "1"},
    )
    assert (error.status_code, error.detail, error.headers) == (
        ordinary.status_code, ordinary.detail, ordinary.headers,
    )
    assert _event(error) is None
