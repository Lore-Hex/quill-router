"""Name the check that refused an internal authorize with a 400.

The edge's decide shadow pages when Python refuses an authorize the edge would
have answered (``edge_would_admit_python_refused``,
docs/runbooks/fastpath-alerts.md), and Python's answer is all it sees. The
exception handlers note where Python refused; ``AuthorizeRefusalLog``, outside
the request body limit, writes the line only when a 400 is the answer actually
sent, so an answer the limit replaced (a 413 or a 408) is not taken for one.
The line names a file and line or a schema field, never a value from the
request.
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

GATEWAY_AUTHORIZE_PATHS = frozenset({"/internal/gateway/authorize", "/v1/internal/gateway/authorize"})
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
_STATE_KEY = "authorize_refusal"
_UNKNOWN = ("unknown", "unknown")


def raise_site(exc: BaseException) -> str:
    """The deepest line of this package the exception came through: the line
    that raised it. One raised outside the package (FastAPI's own 400 for a
    body it cannot parse) is named by the module and line that raised it."""
    site, last = "unknown", "unknown"
    tb = exc.__traceback__
    while tb is not None:
        path = os.path.normpath(os.path.abspath(tb.tb_frame.f_code.co_filename))
        if path.startswith(_PACKAGE_DIR + os.sep):
            site = f"{os.path.relpath(path, os.path.dirname(_PACKAGE_DIR))}:{tb.tb_lineno}"
        module = tb.tb_frame.f_globals.get("__name__")
        if isinstance(module, str):
            last = f"{module}:{tb.tb_lineno}"
        tb = tb.tb_next
    return site if site != "unknown" else last


def schema_site(error: dict[str, Any]) -> str:
    """The request field the schema refused and pydantic's error type: only a
    field the authorize schema declares, so a key or value from the request
    never reaches the line."""
    from trusted_router.schemas import GatewayAuthorizeRequest

    parts = [part for part in error.get("loc", ()) if part != "body"]
    field = parts[0] if parts and parts[0] in GatewayAuthorizeRequest.model_fields else "body"
    return f"schema:{field}:{_name(error.get('type'))}"


def _name(value: Any) -> str:
    return value if isinstance(value, str) and value.isidentifier() else "unknown"


def note_refusal(request: Request, status: int, error_type: Any, site: Callable[[], str]) -> None:
    """Keep where Python refused an internal authorize with a 400, for the line
    written if that 400 is the answer sent. Nothing is worked out otherwise."""
    if status == 400 and _is_authorize(request.scope):
        setattr(request.state, _STATE_KEY, (_name(error_type), site()))


def _is_authorize(scope: Scope) -> bool:
    return (
        scope.get("type") == "http"
        and scope.get("method") == "POST"
        and scope.get("path") in GATEWAY_AUTHORIZE_PATHS
    )


class AuthorizeRefusalLog:
    """Writes ``gateway.authorize_refused status=400 type=<type> at=<where>``
    when an internal authorize is answered 400, with what the handler noted
    (``unknown`` when no handler noted it), unless the caller had left. It is
    the outermost middleware where the route is served, so the status it sees
    is the one sent, and it writes the line only once that start was sent;
    the answer goes out whatever happens to the line."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _is_authorize(scope):
            await self.app(scope, receive, send)
            return

        # A caller that left reads as an http.disconnect, which the
        # application can answer with a 400 the server then discards; that
        # 400 is not a refusal. Only messages the application read are seen.
        disconnected = False

        async def watched_receive() -> Message:
            nonlocal disconnected
            message = await receive()
            if message.get("type") == "http.disconnect":
                disconnected = True
            return message

        async def logged_send(message: Message) -> None:
            await send(message)
            if (
                message.get("type") == "http.response.start"
                and message.get("status") == 400
                and not disconnected
            ):
                state = scope.get("state")
                noted = state.get(_STATE_KEY, _UNKNOWN) if isinstance(state, dict) else _UNKNOWN
                with contextlib.suppress(Exception):
                    logger.info("gateway.authorize_refused status=400 type=%s at=%s", *noted)

        await self.app(scope, watched_receive, logged_send)
