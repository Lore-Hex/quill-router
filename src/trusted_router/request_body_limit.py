"""Bounded ASGI request-body admission.

The middleware rejects unsafe framing and oversized declared bodies before a
route runs, then counts streamed bytes without prebuffering them.  Slow uploads
also have a total deadline and share process-wide upload-concurrency and memory
budgets.  A separate outer wrapper closes HTTP/1 connections whenever a route
returns without consuming a possible body; this prevents early 401/429/404
responses from leaving attacker-controlled bytes on a reusable backend socket.
It first reads and discards that body, within small bounds: closing a socket
that holds unread bytes resets it, which destroys the answer on its way out.
"""

from __future__ import annotations

import asyncio
import threading
from asyncio import Event
from dataclasses import dataclass

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from trusted_router.errors import error_response
from trusted_router.types import ErrorType

_MAX_CONTENT_LENGTH_DIGITS = 20
_DEFER_BODY_RESERVATION_METHODS = frozenset(
    {"GET", "HEAD", "DELETE", "OPTIONS"}
)

# What a response sent before its request's body was read may read and discard
# first. Cloud Run passes on no HTTP/1 request above 32 MiB, so any body that
# arrives within the time is read whole. A sender that pauses for the idle time has left nothing
# unread for a close to reset, so its response need wait no longer: an upload
# that stops holds its request for a second, and one that trickles for five.
_DISCARD_MAX_BYTES = 33 * 1024 * 1024
_DISCARD_MAX_SECONDS = 5.0
_DISCARD_IDLE_SECONDS = 1.0
# At most this many requests discard at once, a quarter of the 16 that Cloud Run
# gives an instance; any more are answered and closed as they stand.
_DISCARD_MAX_CONCURRENT = 4


@dataclass(frozen=True)
class _BodyFraming:
    declared_length: int | None
    transfer_encoded: bool
    error: tuple[int, str, str] | None = None

    @property
    def possible_body(self) -> bool:
        # HTTP/2 and direct ASGI requests may carry DATA without either
        # Content-Length or Transfer-Encoding. Treat that shape as unknown,
        # not empty; only an explicit Content-Length: 0 proves there is no
        # upload to admit before route work begins.
        return self.declared_length is None or bool(self.declared_length)

    @property
    def unknown_length(self) -> bool:
        return self.declared_length is None and not self.transfer_encoded


class _InFlightBodyBudget:
    """Small non-blocking weighted admission counter shared by one process."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self._in_flight = 0
        self._lock = threading.Lock()

    def reserve(self, amount: int) -> bool:
        if amount <= 0:
            return True
        with self._lock:
            if self._in_flight + amount > self.max_bytes:
                return False
            self._in_flight += amount
            return True

    def release(self, amount: int) -> None:
        if amount <= 0:
            return
        with self._lock:
            self._in_flight -= amount
            if self._in_flight < 0:  # pragma: no cover - invariant guard
                self._in_flight = 0
                raise RuntimeError("request-body budget released more bytes than reserved")

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight


class RequestBodyLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int,
        max_in_flight_bytes: int | None = None,
        max_concurrent_bodies: int = 16,
        read_timeout_seconds: float = 30.0,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.max_in_flight_bytes = max_in_flight_bytes or max(max_bytes, 64 * 1024 * 1024)
        self.max_concurrent_bodies = max_concurrent_bodies
        self.read_timeout_seconds = read_timeout_seconds
        self._budget = _InFlightBodyBudget(self.max_in_flight_bytes)
        self._body_slots = threading.BoundedSemaphore(max_concurrent_bodies)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        framing = _body_framing(scope, self.max_bytes)
        if framing.error is not None:
            await _send_rejection(scope, receive, send, *framing.error)
            return
        seen = 0
        reserved = 0
        body_slot_acquired = False
        failure: str | None = None
        response_started = False
        body_complete = False
        # The upload clock starts when the application first asks for body
        # bytes, not when this middleware admits the request. Route matching,
        # dependencies and auth before that read are server time: charging
        # them to the client answered a body that had already fully arrived
        # with a 408 that blames the upload. A slow upload is still bounded,
        # in total across every later read, from the first one.
        deadline: float | None = None

        def release_body_slot() -> None:
            nonlocal body_slot_acquired
            if body_slot_acquired:
                self._body_slots.release()
                body_slot_acquired = False

        def acquire_body_slot() -> bool:
            nonlocal body_slot_acquired
            if body_slot_acquired:
                return True
            body_slot_acquired = self._body_slots.acquire(blocking=False)
            return body_slot_acquired

        def reserve_to(total: int) -> bool:
            nonlocal reserved
            additional = total - reserved
            if additional <= 0:
                return True
            if not self._budget.reserve(additional):
                return False
            reserved += additional
            return True

        # A declared, transfer-encoded, or unsafe unknown-length upload
        # consumes a slot before route/auth work can wait for its first byte.
        # Reserve declared memory up front as well; a lying client cannot
        # overcommit every worker by advertising several simultaneous
        # maximum-size bodies.
        method = str(scope.get("method") or "").upper()
        defer_unknown_safe_body = (
            method in _DEFER_BODY_RESERVATION_METHODS and framing.unknown_length
        )
        if framing.possible_body and method not in _DEFER_BODY_RESERVATION_METHODS:
            if not acquire_body_slot() or not reserve_to(framing.declared_length or 0):
                release_body_slot()
                if reserved:
                    self._budget.release(reserved)
                await _send_capacity_rejection(scope, receive, send)
                return

        async def limited_receive() -> Message:
            nonlocal seen, failure, body_complete, deadline
            if failure is not None:
                return {"type": "http.disconnect"}
            if body_complete:
                # StreamingResponse on ASGI 2.3 keeps a second receive task
                # open solely to notice client disconnect after the request
                # body has completed. That is not another upload: do not
                # reacquire a body slot or apply the original body deadline,
                # which would truncate long-but-healthy streaming responses.
                return await receive()
            # Known CL/TE safe-method bodies reserve before waiting for their
            # first byte. With unknown framing, first inspect the ASGI message:
            # ordinary HTTP/2 GET/HEAD/DELETE/OPTIONS requests deliver an empty
            # terminal body and must not compete with uploads for a slot.
            if framing.possible_body and not defer_unknown_safe_body:
                if not acquire_body_slot() or not reserve_to(
                    framing.declared_length or 0
                ):
                    failure = "capacity"
                    return {"type": "http.request", "body": b"", "more_body": False}
            now = asyncio.get_running_loop().time()
            if deadline is None:
                deadline = now + self.read_timeout_seconds
            remaining = deadline - now
            if remaining <= 0:
                failure = "timeout"
                return {"type": "http.request", "body": b"", "more_body": False}
            try:
                message = await asyncio.wait_for(receive(), timeout=remaining)
            except TimeoutError:
                failure = "timeout"
                return {"type": "http.request", "body": b"", "more_body": False}
            if message["type"] != "http.request":
                release_body_slot()
                return message

            body = message.get("body", b"")
            more_body = bool(message.get("more_body", False))
            if (body or more_body) and not acquire_body_slot():
                failure = "capacity"
                return {"type": "http.request", "body": b"", "more_body": False}

            seen += len(body)
            if seen > self.max_bytes:
                failure = "too_large"
                return {"type": "http.request", "body": b"", "more_body": False}
            if not reserve_to(seen):
                failure = "capacity"
                return {"type": "http.request", "body": b"", "more_body": False}
            if not more_body:
                body_complete = True
                release_body_slot()
            return message

        async def limited_send(message: Message) -> None:
            nonlocal response_started
            if failure is not None:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            try:
                await self.app(scope, limited_receive, limited_send)
            except Exception:
                if failure is None:
                    raise
        finally:
            release_body_slot()
            if reserved:
                self._budget.release(reserved)

        if failure is None:
            return
        if response_started:
            # The outer unread-body wrapper already forced Connection: close
            # before any partial response began. A second response is invalid.
            return
        if failure == "too_large":
            await _send_rejection(
                scope,
                receive,
                send,
                413,
                "Request body is too large",
                "payload_too_large",
            )
        elif failure == "timeout":
            await _send_rejection(
                scope,
                receive,
                send,
                408,
                "Request body timed out",
                ErrorType.BAD_REQUEST,
            )
        else:
            await _send_capacity_rejection(scope, receive, send)


class UnreadRequestBodyCloseMiddleware:
    """Close early responses that leave a possible HTTP/1 request body unread.

    This wrapper performs no admission or rejection itself, so the inner source
    limiter still counts malformed/oversized requests. It only observes whether
    the application consumed the body and injects ``Connection: close`` into
    an early 401/404/429/etc. response when bytes may remain on the socket.

    Such a response first waits while the body is read and thrown away, within
    the ``_DISCARD_*`` bounds. A close with bytes unread resets the connection,
    and a reset destroys a response its peer has not read yet: on 2026-12-08
    Cloud Run logged a 503 of its own for a 413 that this application had sent.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_discard_bytes: int = _DISCARD_MAX_BYTES,
        max_discard_seconds: float = _DISCARD_MAX_SECONDS,
        discard_idle_seconds: float = _DISCARD_IDLE_SECONDS,
        max_concurrent_discards: int = _DISCARD_MAX_CONCURRENT,
    ) -> None:
        self.app = app
        self.max_discard_bytes = max_discard_bytes
        self.max_discard_seconds = max_discard_seconds
        self.discard_idle_seconds = discard_idle_seconds
        self._discard_slots = threading.BoundedSemaphore(max_concurrent_discards)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _scope_has_possible_body(scope):
            await self.app(scope, receive, send)
            return

        body_complete = False
        client_gone = False
        # The application's own reads now waiting. A streaming response listens
        # for the client's disconnect while it sends, which reads the body too;
        # a second reader would race it for the body's end.
        reads_waiting = 0
        # Set while a body is being discarded, when the application's reads wait
        # for the same reason.
        discarding: Event | None = None
        # The end of a body discarded here, owed to the application's next
        # read: a disconnect listener that never sees it waits out the upload
        # deadline inside the limiter and cuts its own stream off.
        end_owed = False

        async def observed_receive() -> Message:
            nonlocal body_complete, client_gone, reads_waiting, end_owed
            if discarding is not None:
                await discarding.wait()
            if end_owed:
                end_owed = False
                return {"type": "http.request", "body": b"", "more_body": False}
            reads_waiting += 1
            try:
                message = await receive()
            finally:
                reads_waiting -= 1
            if message["type"] != "http.request":
                client_gone = True
            elif not message.get("more_body", False):
                body_complete = True
            return message

        async def discard_body() -> None:
            nonlocal client_gone, end_owed
            clock = asyncio.get_running_loop().time
            deadline = clock() + self.max_discard_seconds
            discarded = 0
            while discarded <= self.max_discard_bytes:
                patience = min(self.discard_idle_seconds, deadline - clock())
                if patience <= 0:
                    return
                try:
                    message = await asyncio.wait_for(receive(), timeout=patience)
                except TimeoutError:
                    return
                if message["type"] != "http.request":
                    client_gone = True
                    return
                if not message.get("more_body", False):
                    end_owed = True
                    return
                discarded += len(message.get("body", b""))

        async def close_unread_send(message: Message) -> None:
            nonlocal discarding
            if message["type"] == "http.response.start" and not body_complete:
                if (
                    not client_gone
                    and not reads_waiting
                    and self._discard_slots.acquire(blocking=False)
                ):
                    discarding = Event()
                    try:
                        await discard_body()
                    finally:
                        discarding.set()
                        self._discard_slots.release()
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"connection"
                ]
                headers.append((b"connection", b"close"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, observed_receive, close_unread_send)


async def _send_rejection(
    scope: Scope,
    receive: Receive,
    send: Send,
    status_code: int,
    message: str,
    error_type: str,
) -> None:
    response = error_response(status_code, message, error_type)
    response.headers["Connection"] = "close"
    await response(scope, receive, send)


async def _send_capacity_rejection(scope: Scope, receive: Receive, send: Send) -> None:
    response = error_response(
        503,
        "Request body capacity is temporarily unavailable",
        ErrorType.SERVICE_UNAVAILABLE,
    )
    response.headers["Retry-After"] = "1"
    response.headers["Connection"] = "close"
    await response(scope, receive, send)


def _body_framing(scope: Scope, max_bytes: int) -> _BodyFraming:
    headers = scope.get("headers", ())
    lengths = [value for name, value in headers if name.lower() == b"content-length"]
    transfer_encodings = [
        value for name, value in headers if name.lower() == b"transfer-encoding"
    ]
    if len(lengths) > 1 or (lengths and transfer_encodings):
        return _BodyFraming(
            None,
            bool(transfer_encodings),
            (400, "Invalid Content-Length framing", ErrorType.BAD_REQUEST),
        )
    if transfer_encodings:
        if (
            len(transfer_encodings) != 1
            or transfer_encodings[0].strip().lower() != b"chunked"
        ):
            return _BodyFraming(
                None,
                True,
                (400, "Unsupported Transfer-Encoding", ErrorType.BAD_REQUEST),
            )
    if not lengths:
        return _BodyFraming(None, bool(transfer_encodings))
    try:
        raw = lengths[0].decode("ascii")
    except UnicodeDecodeError:
        return _BodyFraming(
            None,
            False,
            (400, "Invalid Content-Length", ErrorType.BAD_REQUEST),
        )
    # Stay strict at the ASGI boundary: whitespace is not part of a decimal
    # field value. Both deployed HTTP parsers normalize ordinary OWS first.
    # Bound the digit count before int() so pathological direct-ASGI input can
    # never trip Python's large-integer conversion limit or amplify CPU.
    if (
        not raw
        or len(raw) > _MAX_CONTENT_LENGTH_DIGITS
        or not raw.isascii()
        or not raw.isdecimal()
    ):
        return _BodyFraming(
            None,
            False,
            (400, "Invalid Content-Length", ErrorType.BAD_REQUEST),
        )
    try:
        declared = int(raw)
    except (ValueError, OverflowError):
        return _BodyFraming(
            None,
            False,
            (400, "Invalid Content-Length", ErrorType.BAD_REQUEST),
        )
    if declared > max_bytes:
        return _BodyFraming(
            declared,
            False,
            (413, "Request body is too large", "payload_too_large"),
        )
    return _BodyFraming(declared, False)


def _scope_has_possible_body(scope: Scope) -> bool:
    headers = scope.get("headers", ())
    has_content_length = False
    for name, value in headers:
        lowered = name.lower()
        if lowered == b"transfer-encoding":
            return True
        if lowered == b"content-length":
            has_content_length = True
            if value.strip(b" \t0"):
                return True
    if has_content_length:
        return False
    method = str(scope.get("method") or "").upper()
    return method not in _DEFER_BODY_RESERVATION_METHODS


def _declared_length_error(
    scope: Scope,
    max_bytes: int,
) -> tuple[int, str, str] | None:
    """Compatibility shim retained for focused parser tests/callers."""

    return _body_framing(scope, max_bytes).error
