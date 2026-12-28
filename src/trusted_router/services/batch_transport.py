"""HTTP transport adapter for signed internal batch classification and dispatch.

Validate the exact ASGI request metadata, fixed service credential, single boot
header, canonical content framing and bounded raw body stream before invoking
the partially bound blocking exchange in Starlette's threadpool. Return exact
reply bytes with the corresponding proof header, JSON media type and no-store
caching only after a validated exchange. Answer every ordinary refusal with an
empty 403 response containing no detail.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import aclosing
from typing import Protocol

from fastapi import Request, Response
from starlette.concurrency import run_in_threadpool

from trusted_router.security import constant_time_equal
from trusted_router.services.batch_classification import PATH as CLASSIFICATION_PATH
from trusted_router.services.batch_dispatch import (
    PATH as DISPATCH_PATH,
)
from trusted_router.services.batch_dispatch import (
    PROOF_HEADER as DISPATCH_PROOF_HEADER,
)
from trusted_router.services.batch_reply import (
    PROOF_HEADER as CLASSIFICATION_PROOF_HEADER,
)

INTERNAL_TOKEN_HEADER = b"x-trustedrouter-internal-token"
BOOT_AUTH_HEADER = b"x-tr-boot-auth"
CONTENT_TYPE_HEADER = b"content-type"
CONTENT_LENGTH_HEADER = b"content-length"
EXPECTED_CONTENT_TYPE = b"application/json"
MAX_BODY_BYTES = 1536
MAX_REPLY_BYTES = 1536
MAX_PROOF_LENGTH = 1024
MAX_BOOT_HEADER_LENGTH = 1024

_HEADER_NAME_RE = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_CONTENT_LENGTH_RE = re.compile(rb"[1-9][0-9]{0,3}")
_FORBIDDEN_HEADERS = frozenset({
    b"authorization",
    b"transfer-encoding",
    b"content-encoding",
    b"trailer",
    b"trailers",
    b"te",
})
_ROUTES = {
    (CLASSIFICATION_PATH, CLASSIFICATION_PATH.encode("ascii")): (
        "classify",
        CLASSIFICATION_PROOF_HEADER,
    ),
    (DISPATCH_PATH, DISPATCH_PATH.encode("ascii")): (
        "dispatch",
        DISPATCH_PROOF_HEADER,
    ),
}


class Exchange(Protocol):
    def __call__(
        self,
        *,
        authenticate_service: Callable[[], bool],
        method: str,
        path: str,
        body: bytes,
        boot_headers: tuple[str, ...],
    ) -> tuple[bytes, str]: ...


def _refuse() -> Response:
    return Response(
        content=b"",
        status_code=403,
        headers={"Cache-Control": "no-store"},
    )


def _is_visible_ascii(value: object, *, max_length: int | None = None) -> bool:
    if type(value) is not str or not value:
        return False
    if max_length is not None and len(value) > max_length:
        return False
    return all(0x21 <= ord(ch) <= 0x7E for ch in value)


def _parse_headers(raw_headers: object) -> tuple[str, str, int] | None:
    if not isinstance(raw_headers, (list, tuple)):
        return None

    tokens: list[bytes] = []
    boot_headers: list[bytes] = []
    content_types: list[bytes] = []
    content_lengths: list[bytes] = []

    for entry in raw_headers:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            return None
        raw_name, raw_value = entry
        if type(raw_name) is not bytes or type(raw_value) is not bytes:
            return None
        if _HEADER_NAME_RE.fullmatch(raw_name) is None:
            return None
        if not all(byte == 0x09 or 0x20 <= byte <= 0x7E for byte in raw_value):
            return None

        name = raw_name.lower()
        if name in _FORBIDDEN_HEADERS:
            return None
        if name == INTERNAL_TOKEN_HEADER:
            tokens.append(raw_value)
        elif name == BOOT_AUTH_HEADER:
            boot_headers.append(raw_value)
        elif name == CONTENT_TYPE_HEADER:
            content_types.append(raw_value)
        elif name == CONTENT_LENGTH_HEADER:
            content_lengths.append(raw_value)

    if (
        len(tokens) != 1
        or len(boot_headers) != 1
        or len(content_types) != 1
        or len(content_lengths) != 1
    ):
        return None

    if content_types[0] != EXPECTED_CONTENT_TYPE:
        return None

    raw_length = content_lengths[0]
    if _CONTENT_LENGTH_RE.fullmatch(raw_length) is None:
        return None
    content_length = int(raw_length)
    if not 1 <= content_length <= MAX_BODY_BYTES:
        return None

    try:
        token = tokens[0].decode("ascii")
        boot_header = boot_headers[0].decode("ascii")
    except UnicodeDecodeError:
        return None

    if not _is_visible_ascii(token):
        return None
    if not _is_visible_ascii(boot_header, max_length=MAX_BOOT_HEADER_LENGTH):
        return None

    return token, boot_header, content_length


async def _read_exact_body(request: Request, content_length: int) -> bytes | None:
    if not 1 <= content_length <= MAX_BODY_BYTES:
        return None

    buf = bytearray()
    try:
        async with aclosing(request.stream()) as stream:
            async for chunk in stream:
                if type(chunk) is not bytes or len(buf) + len(chunk) > content_length:
                    return None
                buf.extend(chunk)
    except Exception:
        return None

    if len(buf) != content_length:
        return None
    return bytes(buf)


async def batch_exchange(
    request: Request,
    *,
    expected_service: str,
    classify: Exchange,
    dispatch: Exchange,
) -> Response:
    """Handle one signed internal batch classification or dispatch request."""
    if (
        not isinstance(request, Request)
        or not _is_visible_ascii(expected_service)
        or not callable(classify)
        or not callable(dispatch)
    ):
        return _refuse()

    scope = request.scope
    if not isinstance(scope, dict) or scope.get("type") != "http":
        return _refuse()

    method = scope.get("method")
    if type(method) is not str or method != "POST":
        return _refuse()

    root_path = scope.get("root_path", "")
    if type(root_path) is not str or root_path != "":
        return _refuse()

    query_string = scope.get("query_string", b"")
    if type(query_string) is not bytes or query_string != b"":
        return _refuse()

    path = scope.get("path")
    raw_path = scope.get("raw_path")
    if type(path) is not str or type(raw_path) is not bytes:
        return _refuse()

    route = _ROUTES.get((path, raw_path))
    if route is None:
        return _refuse()
    route_kind, proof_header = route

    parsed = _parse_headers(scope.get("headers"))
    if parsed is None:
        return _refuse()
    presented_token, boot_header, content_length = parsed

    def authenticate_service() -> bool:
        if not _is_visible_ascii(expected_service) or not _is_visible_ascii(presented_token):
            return False
        try:
            return constant_time_equal(presented_token, expected_service) is True
        except Exception:
            return False

    if authenticate_service() is not True:
        return _refuse()

    body = await _read_exact_body(request, content_length)
    if body is None:
        return _refuse()

    exchange = classify if route_kind == "classify" else dispatch
    try:
        result = await run_in_threadpool(
            exchange,
            authenticate_service=authenticate_service,
            method=method,
            path=path,
            body=body,
            boot_headers=(boot_header,),
        )
    except Exception:
        return _refuse()

    if type(result) is not tuple or len(result) != 2:
        return _refuse()
    reply_body, proof = result
    if type(reply_body) is not bytes or not 1 <= len(reply_body) <= MAX_REPLY_BYTES:
        return _refuse()
    if not _is_visible_ascii(proof, max_length=MAX_PROOF_LENGTH) or "," in proof:
        return _refuse()

    return Response(
        content=reply_body,
        status_code=200,
        media_type="application/json",
        headers={
            proof_header: proof,
            "Cache-Control": "no-store",
        },
    )
