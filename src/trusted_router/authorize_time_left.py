"""How long the caller of an internal authorize still waits for its answer.

A gateway gives all its tries of one authorize 28 seconds together, and tells
each what is left of them in ``X-TR-Time-Left-Ms``. A hold made after that is
used by no request and given back by none until it expires.
"""

from __future__ import annotations

import re
import time

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from trusted_router.authorize_refusal_log import GATEWAY_AUTHORIZE_PATHS

_HEADER = "X-TR-Time-Left-Ms"
# For the way there, the answer and the way back.
_ANSWER_MARGIN_SECONDS = 0.5
_ARRIVED = "authorize_arrived"


class AuthorizeArrival:
    """Notes when an authorize arrives, before its body is read and before it
    waits for a worker: its caller's time runs meanwhile."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] in GATEWAY_AUTHORIZE_PATHS:
            scope.setdefault("state", {})[_ARRIVED] = time.monotonic()
        await self.app(scope, receive, send)


def caller_waits_until(request: Request) -> float | None:
    """When (monotonic) the work must be done for the caller to get the
    answer; None from a caller that doesn't say."""
    told = request.headers.getlist(_HEADER)
    if len(told) != 1 or re.fullmatch("[0-9]{1,6}", told[0]) is None:
        return None
    arrived: float = getattr(request.state, _ARRIVED, time.monotonic())
    return arrived + int(told[0]) / 1000 - _ANSWER_MARGIN_SECONDS
