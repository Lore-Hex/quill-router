"""Focused tests for ClassificationController and batch_exchange integration."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import FrozenInstanceError, asdict
from typing import Any

import pytest
from fastapi import Request

from trusted_router.services.batch_classification import (
    PATH as CLASSIFICATION_PATH,
)
from trusted_router.services.batch_classification import (
    Query,
    _encode,
)
from trusted_router.services.batch_controller import ClassificationController
from trusted_router.services.batch_dispatch import (
    PATH as DISPATCH_PATH,
)
from trusted_router.services.batch_dispatch import (
    PROOF_HEADER as DISPATCH_PROOF_HEADER,
)
from trusted_router.services.batch_prepare import PrepareQuery
from trusted_router.services.batch_recovery import RecoveryQuery
from trusted_router.services.batch_reply import (
    PROOF_HEADER as CLASSIFICATION_PROOF_HEADER,
)
from trusted_router.services.batch_runs import RunRefused
from trusted_router.services.batch_transport import (
    BOOT_AUTH_HEADER,
    CONTENT_LENGTH_HEADER,
    CONTENT_TYPE_HEADER,
    EXPECTED_CONTENT_TYPE,
    INTERNAL_TOKEN_HEADER,
    MAX_BODY_BYTES,
    MAX_BOOT_HEADER_LENGTH,
    MAX_PROOF_LENGTH,
    MAX_REPLY_BYTES,
    batch_exchange,
)

_LOOKUP_HASH = "a" * 64
_BOOT_ID = "b" * 32
_NONCE = "c" * 32
_BATCH_ID = "batch_" + "d" * 32
_RECORD_DIGEST = "e" * 64
_EXPIRES_AT = 1_700_000_030
_BOOT_HEADER = "kid=synthetic-boot-kid,sig=synthetic-boot-sig"
_TEST_SERVICE = "synthetic-internal-service"
_GENERIC_REFUSAL = "batch classification unavailable"


class _StrSub(str):
    pass


class _BytesSub(bytes):
    pass


class _TupleSub(tuple[Any, ...]):
    pass


class RecordingDelegate:
    def __init__(
        self,
        *,
        result: Any = (b'{"ok":true}', "synthetic-proof"),
        error: BaseException | None = None,
        on_call: Callable[[], None] | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.on_call = on_call
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        *,
        authenticate_service: Callable[[], bool],
        method: str,
        path: str,
        body: bytes,
        boot_headers: tuple[str, ...],
    ) -> tuple[bytes, str]:
        self.calls.append({
            "authenticate_service": authenticate_service,
            "method": method,
            "path": path,
            "body": body,
            "boot_headers": boot_headers,
        })
        if self.on_call is not None:
            self.on_call()
        if self.error is not None:
            raise self.error
        return self.result


def _query_obj(operation: str) -> Query | RecoveryQuery | PrepareQuery:
    if operation == "create":
        return Query(
            api_key_lookup_hash=_LOOKUP_HASH,
            boot_id=_BOOT_ID,
            expires_at=_EXPIRES_AT,
            nonce=_NONCE,
            operation="create",
            v=1,
        )
    if operation == "resume":
        return Query(
            api_key_lookup_hash=_LOOKUP_HASH,
            boot_id=_BOOT_ID,
            expires_at=_EXPIRES_AT,
            nonce=_NONCE,
            operation="resume",
            v=1,
        )
    if operation == "recover":
        return RecoveryQuery(
            api_key_lookup_hash=_LOOKUP_HASH,
            batch_id=_BATCH_ID,
            boot_id=_BOOT_ID,
            expires_at=_EXPIRES_AT,
            nonce=_NONCE,
            operation="recover",
            run_generation=1,
            v=1,
        )
    if operation == "prepare":
        return PrepareQuery(
            api_key_lookup_hash=_LOOKUP_HASH,
            batch_id=_BATCH_ID,
            boot_id=_BOOT_ID,
            expires_at=_EXPIRES_AT,
            nonce=_NONCE,
            operation="prepare",
            record_digest=_RECORD_DIGEST,
            run_generation=1,
            sequence=1,
            v=1,
        )
    if operation == "confirm":
        return PrepareQuery(
            api_key_lookup_hash=_LOOKUP_HASH,
            batch_id=_BATCH_ID,
            boot_id=_BOOT_ID,
            expires_at=_EXPIRES_AT,
            nonce=_NONCE,
            operation="confirm",
            record_digest=_RECORD_DIGEST,
            run_generation=1,
            sequence=1,
            v=1,
        )
    raise ValueError(f"unknown synthetic operation: {operation}")


def _query_bytes(operation: str) -> bytes:
    return _query_obj(operation).encode()


def _mutated_query(operation: str, /, **overrides: Any) -> bytes:
    data = asdict(_query_obj(operation))
    data.update(overrides)
    return _encode(data)


def _assert_generic_refusal(
    exc_info: pytest.ExceptionInfo[RunRefused],
    *forbidden: str,
) -> None:
    exc = exc_info.value
    assert exc.args == (_GENERIC_REFUSAL,)
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    for text in forbidden:
        assert text not in str(exc)


def _make_controller(
    *,
    identity: RecordingDelegate | None = None,
    admission: RecordingDelegate | None = None,
) -> tuple[ClassificationController, RecordingDelegate, RecordingDelegate]:
    id_delegate = (
        identity
        if identity is not None
        else RecordingDelegate(
            result=(b'{"classification":"ordinary"}', "synthetic-identity-proof"),
        )
    )
    ad_delegate = (
        admission
        if admission is not None
        else RecordingDelegate(
            result=(b'{"record_digest":"' + b"f" * 64 + b'","v":1}', "synthetic-admission-proof"),
        )
    )
    controller = ClassificationController(identity=id_delegate, admission=ad_delegate)
    return controller, id_delegate, ad_delegate


def _make_request(
    *,
    body: bytes,
    path: str = CLASSIFICATION_PATH,
    raw_path: bytes | None = None,
    method: str = "POST",
    service_token: bytes = _TEST_SERVICE.encode("ascii"),
    boot_header: bytes = _BOOT_HEADER.encode("ascii"),
    query_string: bytes = b"",
) -> Request:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii") if raw_path is None else raw_path,
        "root_path": "",
        "query_string": query_string,
        "headers": [
            (INTERNAL_TOKEN_HEADER, service_token),
            (BOOT_AUTH_HEADER, boot_header),
            (CONTENT_TYPE_HEADER, EXPECTED_CONTENT_TYPE),
            (CONTENT_LENGTH_HEADER, str(len(body)).encode("ascii")),
        ],
    }
    return Request(scope, receive)


def test_controller_construction_and_dataclass_properties() -> None:
    delegate = RecordingDelegate()
    other = RecordingDelegate()

    with pytest.raises(RunRefused):
        ClassificationController(identity=None, admission=other)  # type: ignore[arg-type]
    with pytest.raises(RunRefused):
        ClassificationController(identity=delegate, admission="bad")  # type: ignore[arg-type]
    with pytest.raises(RunRefused):
        ClassificationController(identity=delegate, admission=delegate)

    controller = ClassificationController(identity=delegate, admission=other)
    assert not hasattr(controller, "__dict__")
    assert "identity=" not in repr(controller)
    assert "admission=" not in repr(controller)

    with pytest.raises(FrozenInstanceError):
        controller.identity = other  # type: ignore[misc]
    # Check the slot directly, independently of the frozen setter.
    with pytest.raises(AttributeError):
        object.__setattr__(controller, "extra", 1)
    # Python 3.12's frozen slots can raise TypeError for undeclared fields.
    with pytest.raises((AttributeError, TypeError)):
        controller.extra = 1  # type: ignore[attr-defined]
    assert not hasattr(controller, "extra")
    assert controller.identity is delegate and controller.admission is other


@pytest.mark.parametrize(
    ("operation", "target_name"),
    [
        ("create", "identity"),
        ("resume", "identity"),
        ("recover", "identity"),
        ("prepare", "admission"),
        ("confirm", "admission"),
    ],
)
def test_routes_all_five_operations_and_forwards_exact_objects(
    operation: str,
    target_name: str,
) -> None:
    controller, identity, admission = _make_controller()
    auth_calls = 0

    def authenticate_service() -> bool:
        nonlocal auth_calls
        auth_calls += 1
        return True

    method = "POST"
    path = CLASSIFICATION_PATH
    body = _query_bytes(operation)
    boot_headers = (_BOOT_HEADER,)

    reply = controller(
        authenticate_service=authenticate_service,
        method=method,
        path=path,
        body=body,
        boot_headers=boot_headers,
    )

    selected = identity if target_name == "identity" else admission
    unused = admission if target_name == "identity" else identity
    assert reply == selected.result
    assert auth_calls == 2
    assert len(selected.calls) == 1
    assert len(unused.calls) == 0

    forwarded = selected.calls[0]
    assert forwarded["authenticate_service"] is authenticate_service
    assert forwarded["method"] is method
    assert forwarded["path"] is path
    assert forwarded["body"] is body
    assert forwarded["boot_headers"] is boot_headers


def test_accepts_exact_transport_bound_sizes() -> None:
    max_reply = (b"x" * MAX_REPLY_BYTES, "p" * MAX_PROOF_LENGTH)
    identity = RecordingDelegate(result=max_reply)
    admission = RecordingDelegate()
    controller = ClassificationController(identity=identity, admission=admission)

    result = controller(
        authenticate_service=lambda: True,
        method="POST",
        path=CLASSIFICATION_PATH,
        body=_query_bytes("create"),
        boot_headers=("h" * MAX_BOOT_HEADER_LENGTH,),
    )
    assert result == max_reply
    assert len(identity.calls) == 1
    assert len(admission.calls) == 0


@pytest.mark.parametrize(
    ("base_operation", "mismatched_operation"),
    [
        ("create", "recover"),
        ("create", "prepare"),
        ("create", "confirm"),
        ("recover", "create"),
        ("recover", "resume"),
        ("recover", "prepare"),
        ("recover", "confirm"),
        ("prepare", "create"),
        ("prepare", "resume"),
        ("prepare", "recover"),
    ],
)
def test_rejects_operation_body_mismatch(
    base_operation: str,
    mismatched_operation: str,
) -> None:
    controller, identity, admission = _make_controller()
    body = _mutated_query(base_operation, operation=mismatched_operation)

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=lambda: True,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=body,
            boot_headers=(_BOOT_HEADER,),
        )

    _assert_generic_refusal(exc_info, mismatched_operation)
    assert len(identity.calls) == 0
    assert len(admission.calls) == 0


@pytest.mark.parametrize(
    "body",
    [
        _mutated_query("create", extra=1),
        _mutated_query("recover", extra="x"),
        _mutated_query("prepare", extra=True),
        _query_bytes("create").replace(
            b'"operation":"create"',
            b'"operation":"prepare","operation":"create"',
        ),
        _query_bytes("recover").replace(b'"v":1}', b'"v":1,"v":1}'),
        json.dumps(asdict(_query_obj("create")), sort_keys=True).encode("ascii"),
        json.dumps(
            {
                "v": 1,
                "operation": "create",
                "nonce": _NONCE,
                "expires_at": _EXPIRES_AT,
                "boot_id": _BOOT_ID,
                "api_key_lookup_hash": _LOOKUP_HASH,
            },
            separators=(",", ":"),
            sort_keys=False,
        ).encode("ascii"),
        _query_bytes("create").replace(b'"create"', b'"\\u0063reate"'),
    ],
)
def test_rejects_extra_repeated_and_noncanonical_fields(body: bytes) -> None:
    controller, identity, admission = _make_controller()

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=lambda: True,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=body,
            boot_headers=(_BOOT_HEADER,),
        )

    _assert_generic_refusal(exc_info)
    assert len(identity.calls) == 0
    assert len(admission.calls) == 0


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b" " * (MAX_BODY_BYTES + 1),
        _query_bytes("create").decode("ascii"),
        bytearray(_query_bytes("create")),
        _BytesSub(_query_bytes("create")),
        None,
        b"{not-json",
        b"[]",
        b"123",
        b'{"operation":"create","x":"\xff"}',
        _encode({k: v for k, v in asdict(_query_obj("create")).items() if k != "operation"}),
        _mutated_query("create", operation=None),
        _mutated_query("create", operation=1),
        _mutated_query("create", operation=True),
        _mutated_query("create", operation=["create"]),
        _mutated_query("create", operation={"name": "create"}),
        _mutated_query("create", operation=""),
        _mutated_query("create", operation="dispatch"),
        _mutated_query("create", operation="CREATE"),
        _mutated_query("create", v=2),
        _mutated_query("create", v=True),
        _mutated_query("create", expires_at=0),
        _mutated_query("create", expires_at=True),
        _mutated_query("create", expires_at=253_402_300_800),
        _mutated_query("create", api_key_lookup_hash="A" * 64),
        _mutated_query("create", boot_id="b" * 31),
        _mutated_query("create", nonce="g" * 32),
        _mutated_query("prepare", nonce="g" * 32),
        _mutated_query("prepare", nonce="a" * 31),
        _mutated_query("confirm", nonce="A" * 32),
        _mutated_query("confirm", nonce=True),
        _mutated_query("recover", batch_id="d" * 32),
        _mutated_query("recover", run_generation=0),
        _mutated_query("recover", run_generation=True),
        _mutated_query("recover", run_generation=1 << 64),
        _mutated_query("prepare", record_digest="0" * 64),
        _mutated_query("prepare", sequence=0),
        _mutated_query("prepare", sequence=True),
        _mutated_query("prepare", sequence=1 << 64),
        _mutated_query("confirm", record_digest="z" * 64),
    ],
)
def test_rejects_invalid_fields_and_types(body: Any) -> None:
    controller, identity, admission = _make_controller()

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=lambda: True,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=body,
            boot_headers=(_BOOT_HEADER,),
        )

    _assert_generic_refusal(exc_info)
    assert len(identity.calls) == 0
    assert len(admission.calls) == 0


def test_rejects_when_parsed_encode_differs_from_original_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, identity, admission = _make_controller()
    monkeypatch.setattr(Query, "encode", lambda self: b'{"tampered":true}')

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=lambda: True,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=_query_bytes("create"),
            boot_headers=(_BOOT_HEADER,),
        )

    _assert_generic_refusal(exc_info)
    assert len(identity.calls) == 0
    assert len(admission.calls) == 0


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", CLASSIFICATION_PATH),
        ("post", CLASSIFICATION_PATH),
        ("POST ", CLASSIFICATION_PATH),
        ("", CLASSIFICATION_PATH),
        (b"POST", CLASSIFICATION_PATH),
        (_StrSub("POST"), CLASSIFICATION_PATH),
        (None, CLASSIFICATION_PATH),
        ("POST", DISPATCH_PATH),
        ("POST", CLASSIFICATION_PATH + "/"),
        ("POST", CLASSIFICATION_PATH + "?operation=prepare"),
        ("POST", CLASSIFICATION_PATH.upper()),
        ("POST", ""),
        ("POST", CLASSIFICATION_PATH.encode("ascii")),
        ("POST", _StrSub(CLASSIFICATION_PATH)),
        ("POST", None),
    ],
)
def test_rejects_wrong_method_or_path_including_dispatch(method: Any, path: Any) -> None:
    controller, identity, admission = _make_controller()

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=lambda: True,
            method=method,
            path=path,
            body=_query_bytes("create"),
            boot_headers=(_BOOT_HEADER,),
        )

    _assert_generic_refusal(exc_info)
    assert len(identity.calls) == 0
    assert len(admission.calls) == 0


@pytest.mark.parametrize(
    "boot_headers",
    [
        (),
        (_BOOT_HEADER, _BOOT_HEADER),
        [_BOOT_HEADER],
        _TupleSub((_BOOT_HEADER,)),
        ("",),
        (_BOOT_HEADER.encode("ascii"),),
        (_StrSub(_BOOT_HEADER),),
        ("h" * (MAX_BOOT_HEADER_LENGTH + 1),),
        ("kid=a, sig=b",),
        ("kid=a\tsig=b",),
        ("kid=a\r\nsig=b",),
        ("kid=a\x00sig=b",),
        ("kid=a\x7fsig=b",),
        ("kid=a,sig=\xe9",),
    ],
)
def test_rejects_bad_boot_headers(boot_headers: Any) -> None:
    controller, identity, admission = _make_controller()

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=lambda: True,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=_query_bytes("create"),
            boot_headers=boot_headers,
        )

    _assert_generic_refusal(exc_info)
    assert len(identity.calls) == 0
    assert len(admission.calls) == 0


@pytest.mark.parametrize(
    "authenticate_service",
    [
        None,
        True,
        "token",
        lambda: False,
        lambda: None,
        lambda: 1,
        lambda: "true",
        lambda: (_ for _ in ()).throw(RuntimeError("pre-auth-secret")),
    ],
)
def test_rejects_missing_or_invalid_pre_service_check(authenticate_service: Any) -> None:
    controller, identity, admission = _make_controller()

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=authenticate_service,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=_query_bytes("create"),
            boot_headers=(_BOOT_HEADER,),
        )

    _assert_generic_refusal(exc_info, "pre-auth-secret")
    assert len(identity.calls) == 0
    assert len(admission.calls) == 0


@pytest.mark.parametrize("post_outcome", [False, None, 1, "true", RuntimeError("stale-secret")])
def test_rejects_stale_service_after_delegate_return(post_outcome: Any) -> None:
    controller, identity, admission = _make_controller()
    checks = 0

    def authenticate_service() -> Any:
        nonlocal checks
        checks += 1
        if checks == 1:
            return True
        if isinstance(post_outcome, BaseException):
            raise post_outcome
        return post_outcome

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=authenticate_service,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=_query_bytes("prepare"),
            boot_headers=(_BOOT_HEADER,),
        )

    _assert_generic_refusal(exc_info, "stale-secret")
    assert checks == 2
    assert len(admission.calls) == 1
    assert len(identity.calls) == 0


@pytest.mark.parametrize(
    ("operation", "target_name", "error"),
    [
        ("create", "identity", RuntimeError("identity-secret-detail")),
        ("recover", "identity", RunRefused("specific-recovery-detail")),
        ("prepare", "admission", ValueError("admission-secret-detail")),
        ("confirm", "admission", RunRefused("specific-prepare-detail")),
    ],
)
def test_delegate_exceptions_translated_without_retry_or_fallback(
    operation: str,
    target_name: str,
    error: Exception,
) -> None:
    failing = RecordingDelegate(error=error)
    standby = RecordingDelegate()
    controller = (
        ClassificationController(identity=failing, admission=standby)
        if target_name == "identity"
        else ClassificationController(identity=standby, admission=failing)
    )

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=lambda: True,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=_query_bytes(operation),
            boot_headers=(_BOOT_HEADER,),
        )

    _assert_generic_refusal(exc_info, str(error))
    assert len(failing.calls) == 1
    assert len(standby.calls) == 0


@pytest.mark.parametrize("stage", ["pre_auth", "delegate", "post_auth"])
def test_does_not_swallow_cancellation(stage: str) -> None:
    checks = 0

    def authenticate_service() -> bool:
        nonlocal checks
        checks += 1
        if stage == "pre_auth" and checks == 1:
            raise asyncio.CancelledError()
        if stage == "post_auth" and checks == 2:
            raise asyncio.CancelledError()
        return True

    identity = RecordingDelegate(
        error=asyncio.CancelledError() if stage == "delegate" else None,
    )
    admission = RecordingDelegate()
    controller = ClassificationController(identity=identity, admission=admission)

    with pytest.raises(asyncio.CancelledError):
        controller(
            authenticate_service=authenticate_service,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=_query_bytes("create"),
            boot_headers=(_BOOT_HEADER,),
        )

    assert len(identity.calls) == (0 if stage == "pre_auth" else 1)
    assert len(admission.calls) == 0


@pytest.mark.parametrize(
    "bad_reply",
    [
        None,
        b'{"ok":true}',
        [b'{"ok":true}', "proof"],
        _TupleSub((b'{"ok":true}', "proof")),
        (),
        (b'{"ok":true}',),
        (b'{"ok":true}', "proof", "extra"),
        (b"", "proof"),
        (b"x" * (MAX_REPLY_BYTES + 1), "proof"),
        ('{"ok":true}', "proof"),
        (bytearray(b'{"ok":true}'), "proof"),
        (_BytesSub(b'{"ok":true}'), "proof"),
        (b'{"ok":true}', ""),
        (b'{"ok":true}', "p" * (MAX_PROOF_LENGTH + 1)),
        (b'{"ok":true}', b"proof"),
        (b'{"ok":true}', _StrSub("proof")),
        (b'{"ok":true}', "proof,second"),
        (b'{"ok":true}', "proof space"),
        (b'{"ok":true}', "proof\ttab"),
        (b'{"ok":true}', "proof\nlf"),
        (b'{"ok":true}', "proof\rcr"),
        (b'{"ok":true}', "proof\x7fdel"),
        (b'{"ok":true}', "proof\xe9"),
    ],
)
def test_rejects_invalid_replies(bad_reply: Any) -> None:
    identity = RecordingDelegate(result=bad_reply)
    admission = RecordingDelegate()
    controller = ClassificationController(identity=identity, admission=admission)

    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=lambda: True,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=_query_bytes("resume"),
            boot_headers=(_BOOT_HEADER,),
        )

    _assert_generic_refusal(exc_info)
    assert len(identity.calls) == 1
    assert len(admission.calls) == 0


@pytest.mark.parametrize(
    ("operation", "target_name"),
    [
        ("create", "identity"),
        ("resume", "identity"),
        ("recover", "identity"),
        ("prepare", "admission"),
        ("confirm", "admission"),
    ],
)
def test_asgi_batch_exchange_routes_all_five_operations(
    operation: str,
    target_name: str,
) -> None:
    controller, identity, admission = _make_controller()
    dispatch = RecordingDelegate(result=(b'{"dispatched":true}', "synthetic-dispatch-proof"))
    request = _make_request(body=_query_bytes(operation))

    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=_TEST_SERVICE,
            classify=controller,
            dispatch=dispatch,
        ),
    )

    selected = identity if target_name == "identity" else admission
    unused = admission if target_name == "identity" else identity
    expected_body, expected_proof = selected.result

    assert response.status_code == 200
    assert response.body == expected_body
    assert response.media_type == "application/json"
    assert response.headers[CLASSIFICATION_PROOF_HEADER] == expected_proof
    assert response.headers["cache-control"] == "no-store"
    assert DISPATCH_PROOF_HEADER not in response.headers
    assert len(selected.calls) == 1
    assert len(unused.calls) == 0
    assert len(dispatch.calls) == 0


def test_asgi_batch_exchange_keeps_spend_dispatch_separate() -> None:
    controller, identity, admission = _make_controller()
    dispatch_reply = (b'{"dispatched":true}', "synthetic-dispatch-proof")
    dispatch = RecordingDelegate(result=dispatch_reply)
    request = _make_request(body=b'{"spend":"synthetic"}', path=DISPATCH_PATH)

    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=_TEST_SERVICE,
            classify=controller,
            dispatch=dispatch,
        ),
    )

    assert response.status_code == 200
    assert response.body == dispatch_reply[0]
    assert response.media_type == "application/json"
    assert response.headers[DISPATCH_PROOF_HEADER] == dispatch_reply[1]
    assert response.headers["cache-control"] == "no-store"
    assert CLASSIFICATION_PROOF_HEADER not in response.headers
    assert len(dispatch.calls) == 1
    assert len(identity.calls) == 0
    assert len(admission.calls) == 0


@pytest.mark.parametrize(
    ("request_kwargs", "identity_kwargs", "admission_kwargs", "expected_counts"),
    [
        ({"body": _mutated_query("create", operation="prepare")}, {}, {}, (0, 0)),
        ({"body": _encode({"operation": "dispatch"})}, {}, {}, (0, 0)),
        ({"body": _query_bytes("create"), "query_string": b"operation=prepare"}, {}, {}, (0, 0)),
        ({"body": _query_bytes("create"), "service_token": b"wrong-service"}, {}, {}, (0, 0)),
        ({"body": _query_bytes("create")}, {"error": RuntimeError("delegate-boom")}, {}, (1, 0)),
        ({"body": _query_bytes("prepare")}, {}, {"error": RuntimeError("admit-boom")}, (0, 1)),
        ({"body": _query_bytes("create")}, {"result": (b'{"ok":true}', "bad,proof")}, {}, (1, 0)),
    ],
)
def test_asgi_batch_exchange_empty_refusals_with_no_store(
    request_kwargs: dict[str, Any],
    identity_kwargs: dict[str, Any],
    admission_kwargs: dict[str, Any],
    expected_counts: tuple[int, int],
) -> None:
    identity = RecordingDelegate(**identity_kwargs)
    admission = RecordingDelegate(**admission_kwargs)
    dispatch = RecordingDelegate()
    controller = ClassificationController(identity=identity, admission=admission)
    request = _make_request(**request_kwargs)

    response = asyncio.run(
        batch_exchange(
            request,
            expected_service=_TEST_SERVICE,
            classify=controller,
            dispatch=dispatch,
        ),
    )

    assert response.status_code == 403
    assert response.body == b""
    assert response.headers["cache-control"] == "no-store"
    assert CLASSIFICATION_PROOF_HEADER not in response.headers
    assert DISPATCH_PROOF_HEADER not in response.headers
    assert (len(identity.calls), len(admission.calls)) == expected_counts
    assert len(dispatch.calls) == 0


@pytest.mark.parametrize(
    ("operation", "query_type"),
    [
        ("create", Query),
        ("resume", Query),
        ("recover", RecoveryQuery),
        ("prepare", PrepareQuery),
        ("confirm", PrepareQuery),
    ],
)
def test_changed_encoding_after_parsing_a_valid_request(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    query_type: type[Query] | type[RecoveryQuery] | type[PrepareQuery],
) -> None:
    controller, identity, admission = _make_controller()
    original = _query_bytes(operation)
    assert query_type.parse(original).encode() == original
    seen: list[str] = []

    def changed_encoding(query: Query | RecoveryQuery | PrepareQuery) -> bytes:
        seen.append(query.operation)
        return original + b" "

    monkeypatch.setattr(query_type, "encode", changed_encoding)
    with pytest.raises(RunRefused) as exc_info:
        controller(
            authenticate_service=lambda: True,
            method="POST",
            path=CLASSIFICATION_PATH,
            body=original,
            boot_headers=(_BOOT_HEADER,),
        )
    _assert_generic_refusal(exc_info)
    assert seen == [operation]
    assert not identity.calls and not admission.calls
