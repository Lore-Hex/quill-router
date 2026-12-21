"""Unit tests for the internal batch HTTP transport adapter."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import Response

from trusted_router.services.batch_transport import (
    CLASSIFICATION_PATH,
    CLASSIFICATION_PROOF_HEADER,
    DISPATCH_PATH,
    DISPATCH_PROOF_HEADER,
    MAX_BODY_BYTES,
    MAX_PROOF_LENGTH,
    batch_exchange,
)

SYNTHETIC_CREDENTIAL = "synthetic-service-credential-01"
SYNTHETIC_BOOT_HEADER = "kid=synthetic-boot-kid,sig=synthetic-boot-sig"
SYNTHETIC_BODY = b'{ "v" : 1 }'


def _base_headers(
    body_len: int = len(SYNTHETIC_BODY),
    *,
    token: bytes = SYNTHETIC_CREDENTIAL.encode("ascii"),
    boot: bytes = SYNTHETIC_BOOT_HEADER.encode("ascii"),
    content_type: bytes = b"application/json",
    content_length: bytes | None = None,
) -> list[tuple[bytes, bytes]]:
    length_bytes = str(body_len).encode("ascii") if content_length is None else content_length
    return [
        (b"x-trustedrouter-internal-token", token),
        (b"x-tr-boot-auth", boot),
        (b"content-type", content_type),
        (b"content-length", length_bytes),
    ]


def _make_request(
    *,
    path: str = CLASSIFICATION_PATH,
    raw_path: bytes | None = None,
    include_raw_path: bool = True,
    method: str = "POST",
    root_path: str = "",
    query_string: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
    events: list[dict[str, Any]] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
) -> tuple[Request, list[int]]:
    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "path": path,
        "root_path": root_path,
        "query_string": query_string,
        "headers": _base_headers() if headers is None else headers,
        "client": client,
    }
    if include_raw_path:
        scope["raw_path"] = path.encode("ascii") if raw_path is None else raw_path

    queue = (
        [{"type": "http.request", "body": SYNTHETIC_BODY, "more_body": False}]
        if events is None
        else list(events)
    )
    reads: list[int] = []

    async def receive() -> dict[str, Any]:
        reads.append(1)
        if not queue:
            return {"type": "http.disconnect"}
        return queue.pop(0)

    return Request(scope, receive), reads


def _unused_exchange(called: list[str], label: str) -> Callable[..., tuple[bytes, str]]:
    def _exchange(**kwargs: Any) -> tuple[bytes, str]:
        called.append(label)
        return b'{"ok":true}', "unused.proof.value"

    return _exchange


def _assert_refused(response: Response) -> None:
    assert response.status_code == 403
    assert response.body == b""
    assert CLASSIFICATION_PROOF_HEADER.lower() not in response.headers
    assert DISPATCH_PROOF_HEADER.lower() not in response.headers
    assert "content-type" not in response.headers


def test_classification_200_exact_forwarding_and_threadpool() -> None:
    caller_thread = threading.get_ident()
    observed: dict[str, Any] = {}
    unused: list[str] = []
    reply_bytes = b'{"classification":"ordinary","v":1}'
    proof = "header.payload.signature"

    def classify(
        *,
        authenticate_service: Callable[[], bool],
        method: str,
        path: str,
        body: bytes,
        boot_headers: tuple[str, ...],
    ) -> tuple[bytes, str]:
        observed["thread"] = threading.get_ident()
        observed["auth"] = authenticate_service()
        observed["method"] = method
        observed["path"] = path
        observed["body"] = body
        observed["boot_headers"] = boot_headers
        return reply_bytes, proof

    events = [
        {"type": "http.request", "body": SYNTHETIC_BODY[:4], "more_body": True},
        {"type": "http.request", "body": b"", "more_body": True},
        {"type": "http.request", "body": SYNTHETIC_BODY[4:], "more_body": False},
    ]
    request, reads = _make_request(path=CLASSIFICATION_PATH, events=events)

    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=SYNTHETIC_CREDENTIAL,
            classify=classify,
            dispatch=_unused_exchange(unused, "dispatch"),
        )
    )

    assert response.status_code == 200
    assert response.body == reply_bytes
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers[CLASSIFICATION_PROOF_HEADER.lower()] == proof
    assert DISPATCH_PROOF_HEADER.lower() not in response.headers
    assert unused == []
    assert len(reads) == 3
    assert observed == {
        "thread": observed["thread"],
        "auth": True,
        "method": "POST",
        "path": CLASSIFICATION_PATH,
        "body": SYNTHETIC_BODY,
        "boot_headers": (SYNTHETIC_BOOT_HEADER,),
    }
    assert observed["thread"] != caller_thread


def test_dispatch_200_at_exact_max_boundaries() -> None:
    max_body = b"x" * MAX_BODY_BYTES
    max_reply = b"y" * MAX_BODY_BYTES
    max_proof = "p" * MAX_PROOF_LENGTH
    seen: list[tuple[str, str, bytes, tuple[str, ...], bool]] = []
    unused: list[str] = []

    def dispatch(
        *,
        authenticate_service: Callable[[], bool],
        method: str,
        path: str,
        body: bytes,
        boot_headers: tuple[str, ...],
    ) -> tuple[bytes, str]:
        seen.append((method, path, body, boot_headers, authenticate_service()))
        return max_reply, max_proof

    events = [
        {"type": "http.request", "body": max_body[:512], "more_body": True},
        {"type": "http.request", "body": max_body[512:], "more_body": True},
        {"type": "http.request", "body": b"", "more_body": False},
    ]
    request, reads = _make_request(
        path=DISPATCH_PATH,
        headers=_base_headers(len(max_body)),
        events=events,
    )

    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=SYNTHETIC_CREDENTIAL,
            classify=_unused_exchange(unused, "classify"),
            dispatch=dispatch,
        )
    )

    assert response.status_code == 200
    assert response.body == max_reply
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers[DISPATCH_PROOF_HEADER.lower()] == max_proof
    assert CLASSIFICATION_PROOF_HEADER.lower() not in response.headers
    assert unused == []
    assert len(reads) == 3
    assert seen == [("POST", DISPATCH_PATH, max_body, (SYNTHETIC_BOOT_HEADER,), True)]


@pytest.mark.parametrize(
    "overrides",
    [
        {"method": "GET"},
        {"method": "post"},
        {"path": "/internal/gateway/other"},
        {"include_raw_path": False},
        {"raw_path": b"/internal/gateway/batch%2Dclassification"},
        {"raw_path": b"/internal/gateway/../gateway/batch-classification"},
        {"raw_path": b"/internal/gateway/batch-classification/"},
        {"raw_path": DISPATCH_PATH.encode("ascii")},
        {"root_path": "/internal"},
        {"query_string": b"a=1"},
    ],
)
def test_request_line_refusals_before_reading_body(overrides: dict[str, Any]) -> None:
    called: list[str] = []
    request, reads = _make_request(**overrides)

    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=SYNTHETIC_CREDENTIAL,
            classify=_unused_exchange(called, "classify"),
            dispatch=_unused_exchange(called, "dispatch"),
        )
    )

    _assert_refused(response)
    assert reads == []
    assert called == []


@pytest.mark.parametrize(
    ("headers", "expected_service"),
    [
        (
            [h for h in _base_headers() if h[0] != b"x-trustedrouter-internal-token"],
            SYNTHETIC_CREDENTIAL,
        ),
        (_base_headers(token=b"wrong-service-credential"), SYNTHETIC_CREDENTIAL),
        (_base_headers(token=b""), SYNTHETIC_CREDENTIAL),
        (_base_headers(token=b""), ""),
        (_base_headers(), ""),
        (_base_headers(), "   "),
        (_base_headers(token=b" " + SYNTHETIC_CREDENTIAL.encode("ascii")), SYNTHETIC_CREDENTIAL),
        (
            _base_headers()
            + [(b"X-TrustedRouter-Internal-Token", SYNTHETIC_CREDENTIAL.encode("ascii"))],
            SYNTHETIC_CREDENTIAL,
        ),
        (
            _base_headers() + [(b"Authorization", b"Bearer synthetic-token")],
            SYNTHETIC_CREDENTIAL,
        ),
        (
            [h for h in _base_headers() if h[0] != b"x-tr-boot-auth"],
            SYNTHETIC_CREDENTIAL,
        ),
        (_base_headers(boot=b""), SYNTHETIC_CREDENTIAL),
        (_base_headers(boot=b" " + SYNTHETIC_BOOT_HEADER.encode("ascii")), SYNTHETIC_CREDENTIAL),
        (
            _base_headers() + [(b"X-TR-Boot-Auth", SYNTHETIC_BOOT_HEADER.encode("ascii"))],
            SYNTHETIC_CREDENTIAL,
        ),
    ],
)
def test_credential_authorization_and_boot_header_refusals(
    headers: list[tuple[bytes, bytes]],
    expected_service: str,
) -> None:
    called: list[str] = []
    request, reads = _make_request(headers=headers, client=("127.0.0.1", 50000))

    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=expected_service,
            classify=_unused_exchange(called, "classify"),
            dispatch=_unused_exchange(called, "dispatch"),
        )
    )

    _assert_refused(response)
    assert reads == []
    assert called == []


@pytest.mark.parametrize(
    "headers",
    [
        [h for h in _base_headers() if h[0] != b"content-type"],
        _base_headers() + [(b"Content-Type", b"application/json")],
        _base_headers(content_type=b"text/plain"),
        _base_headers(content_type=b"application/json; charset=utf-8"),
        [h for h in _base_headers() if h[0] != b"content-length"],
        _base_headers() + [(b"Content-Length", str(len(SYNTHETIC_BODY)).encode("ascii"))],
        _base_headers(content_length=b"0"),
        _base_headers(content_length=b"011"),
        _base_headers(content_length=b"+11"),
        _base_headers(content_length=b"1_1"),
        _base_headers(content_length=str(MAX_BODY_BYTES + 1).encode("ascii")),
        _base_headers() + [(b"Transfer-Encoding", b"chunked")],
        _base_headers() + [(b"Content-Encoding", b"gzip")],
        _base_headers() + [(b"Trailer", b"X-Checksum")],
        _base_headers() + [(b"Trailers", b"X-Checksum")],
        _base_headers() + [(b"TE", b"trailers")],
    ],
)
def test_framing_refusals_before_reading_body(headers: list[tuple[bytes, bytes]]) -> None:
    called: list[str] = []
    request, reads = _make_request(headers=headers)

    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=SYNTHETIC_CREDENTIAL,
            classify=_unused_exchange(called, "classify"),
            dispatch=_unused_exchange(called, "dispatch"),
        )
    )

    _assert_refused(response)
    assert reads == []
    assert called == []


@pytest.mark.parametrize(
    ("content_length", "events", "expected_reads"),
    [
        (
            8,
            [
                {"type": "http.request", "body": b"123456789", "more_body": True},
                {"type": "http.request", "body": b"never-read", "more_body": False},
            ],
            1,
        ),
        (
            8,
            [
                {"type": "http.request", "body": b"12345678", "more_body": True},
                {"type": "http.request", "body": b"9", "more_body": True},
                {"type": "http.request", "body": b"never-read", "more_body": False},
            ],
            2,
        ),
        (
            8,
            [{"type": "http.request", "body": b"1234", "more_body": False}],
            1,
        ),
        (
            8,
            [
                {"type": "http.request", "body": b"1234", "more_body": True},
                {"type": "http.disconnect"},
            ],
            2,
        ),
        (
            8,
            [
                {"type": "http.request", "body": b"12345678", "more_body": True},
                {"type": "http.disconnect"},
            ],
            2,
        ),
    ],
)
def test_bounded_streaming_refusals(
    content_length: int,
    events: list[dict[str, Any]],
    expected_reads: int,
) -> None:
    called: list[str] = []
    request, reads = _make_request(
        headers=_base_headers(content_length),
        events=events,
    )

    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=SYNTHETIC_CREDENTIAL,
            classify=_unused_exchange(called, "classify"),
            dispatch=_unused_exchange(called, "dispatch"),
        )
    )

    _assert_refused(response)
    assert len(reads) == expected_reads
    assert called == []


def test_exchange_exception_refused_without_retry() -> None:
    attempts = 0
    unused: list[str] = []

    def failing_classify(**kwargs: Any) -> tuple[bytes, str]:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("refused")

    request, _ = _make_request(path=CLASSIFICATION_PATH)
    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=SYNTHETIC_CREDENTIAL,
            classify=failing_classify,
            dispatch=_unused_exchange(unused, "dispatch"),
        )
    )

    _assert_refused(response)
    assert attempts == 1
    assert unused == []


@pytest.mark.parametrize(
    "bad_result",
    [
        None,
        [b'{"ok":true}', "proof"],
        (b'{"ok":true}',),
        ('{"ok":true}', "proof"),
        (bytearray(b'{"ok":true}'), "proof"),
        (b"", "proof"),
        (b"a" * (MAX_BODY_BYTES + 1), "proof"),
        (b'{"ok":true}', b"proof"),
        (b'{"ok":true}', ""),
        (b'{"ok":true}', "p" * (MAX_PROOF_LENGTH + 1)),
        (b'{"ok":true}', "proof one"),
        (b'{"ok":true}', "proof\r\nheader: x"),
        (b'{"ok":true}', "proof1,proof2"),
        (b'{"ok":true}', "proof-\u00e9"),
    ],
)
def test_invalid_exchange_reply_and_proof_refused(bad_result: Any) -> None:
    unused: list[str] = []

    def bad_dispatch(**kwargs: Any) -> Any:
        return bad_result

    request, _ = _make_request(path=DISPATCH_PATH)
    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=SYNTHETIC_CREDENTIAL,
            classify=_unused_exchange(unused, "classify"),
            dispatch=bad_dispatch,
        )
    )

    _assert_refused(response)
    assert unused == []
