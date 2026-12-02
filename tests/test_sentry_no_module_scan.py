"""The first Sentry event must not list installed distributions.

Sentry's default modules integration reads every installed distribution's
METADATA file while it builds the first event, on the thread that builds it.
For a request Starlette reports that thread is the event loop, and the reads
happen before `before_send` can drop the event. On a fresh instance they have
stopped the loop for seconds. `init_sentry` turns the integration off.

This runs the production `init_sentry` with the real SDK in a child process:
the default integrations patch the interpreter for good, which must not leak
into the rest of the suite.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_CHILD = r"""
import importlib.metadata as metadata
import json

scans = 0
_distributions = metadata.distributions


def _counting(*args, **kwargs):
    global scans
    scans += 1
    return _distributions(*args, **kwargs)


metadata.distributions = _counting

import sentry_sdk
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sentry_sdk.transport import Transport

import trusted_router.sentry_config as sentry_config
from trusted_router.config import Settings

# The child inherits PYTEST_CURRENT_TEST, which keeps Settings off the
# developer machine's local key file as it does in the suite. init_sentry
# reads the same sign as "do nothing", so that one check is answered here.
sentry_config._running_under_pytest = lambda _settings: False

events = []


class Captured(Transport):
    def capture_envelope(self, envelope):
        events.extend(item.payload.json for item in envelope.items if item.type == "event")


_init = sentry_sdk.init
sentry_sdk.init = lambda **kwargs: _init(transport=Captured(), **kwargs)
sentry_config.init_sentry(
    Settings(
        environment="staging",
        service_surface="observer",
        observer_internal_token="observer-staging-token",
        sentry_dsn="https://public@sentry.invalid/1",
    )
)
sentry_sdk.init = _init
initialized = sentry_sdk.get_client().is_active()
scans_at_init = scans

app = FastAPI()


@app.get("/only-get")
def only_get():
    return {}


# The production trigger: a public wrong-method request. Starlette answers
# 405, the SDK builds an event for it, and before_send then drops it.
with TestClient(app) as http:
    status = http.post("/only-get").status_code
scans_at_405 = scans - scans_at_init
# An event that is kept, to read what a built event carries.
sentry_sdk.capture_message("kept")
sentry_sdk.flush()
print(json.dumps({
    "initialized": initialized,
    "status": status,
    "scans_at_405": scans_at_405,
    "scans_at_events": scans - scans_at_init,
    "events": [event.get("message") for event in events],
    "modules": ["modules" in event for event in events],
}))
"""


def test_first_event_reads_no_distribution_metadata() -> None:
    # The child imports this checkout's package, whatever the environment's
    # installed copy points at.
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    done = subprocess.run(  # noqa: S603 - fixed script, this interpreter, no shell
        [sys.executable, "-c", _CHILD], capture_output=True, text=True, timeout=120, check=False, env=env,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    # The child really initialized the SDK and really took the 405 path.
    assert seen["initialized"] is True
    assert seen["status"] == 405
    # The kept event proves events are built; the 405 was dropped as public.
    assert seen["events"] == ["kept"]
    # No event listed the installed distributions, and none was scanned for.
    assert seen["modules"] == [False]
    assert seen["scans_at_405"] == 0
    assert seen["scans_at_events"] == 0
