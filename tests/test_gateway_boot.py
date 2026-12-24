from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import json
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import cbor2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from tests.fakes.postgres import postgres_store_on, sqlite_postgres_conn
from trusted_router import receipt_keys
from trusted_router.config import Settings
from trusted_router.gateway_boot import (
    GATEWAY_BOOT_KIND,
    BootAuthHeader,
    GatewayBoot,
    boot_auth_digest,
    parse_boot_auth_header,
    verify_boot_auth,
)
from trusted_router.receipt_keys import (
    RECEIPT_KEY_GCP_NONCE_LABEL,
    b64url_encode,
    receipt_key_commitment,
    receipt_kid,
)
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest, GatewayBootRegistrationRequest
from trusted_router.storage import STORE
from trusted_router.storage_errors import StoreConflict
from trusted_router.storage_models import decode_auth_record


def _boot_auth_fixture() -> tuple[Ed25519PrivateKey, GatewayBoot, bytes, BootAuthHeader]:
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes_raw()
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(public)}
    boot = GatewayBoot(
        kid="boot-kid",
        jwk=jwk,
        approved=True,
        verified=True,
        image_digest="sha256:" + "11" * 32,
        attestation_kind="gcp-cs-jwt",
        registered_at="2026-08-27T00:00:00Z",
    )
    body: dict[str, object] = {
        "api_key_lookup_hash": "lookup",
        "model": "vendor/model",
        "estimated_input_tokens": 10,
    }
    raw_body = json.dumps(body, separators=(",", ":")).encode()
    signature = private.sign(boot_auth_digest("POST", "/v1/internal/gateway/authorize", raw_body))
    auth = BootAuthHeader(kid=boot.kid, signature=b64url_encode(signature))
    return private, boot, raw_body, auth


def test_boot_auth_verifies_exact_body_bytes_and_resolved_lookup_hash() -> None:
    _private, boot, raw_body, auth = _boot_auth_fixture()
    assert verify_boot_auth(
        boot=boot,
        auth=auth,
        method="POST",
        path="/v1/internal/gateway/authorize",
        exact_body_bytes=raw_body,
        signed_lookup_hash="lookup",
        resolved_lookup_hash="lookup",
        accepted_image_digests={boot.image_digest},
    )
    assert not verify_boot_auth(
        boot=boot,
        auth=auth,
        method="POST",
        path="/v1/internal/gateway/authorize",
        exact_body_bytes=raw_body,
        signed_lookup_hash="lookup",
        resolved_lookup_hash="different",
        accepted_image_digests={boot.image_digest},
    )


def test_boot_auth_digest_matches_v1_wire_formula_and_uppercases_method() -> None:
    raw_body = b'{ "model": "vendor/model" }'
    path = "/v1/internal/gateway/authorize"
    expected = hashlib.sha256(
        b"tr-authorize-v1" + b"POST" + path.encode() + hashlib.sha256(raw_body).digest()
    ).digest()
    assert boot_auth_digest("post", path, raw_body) == expected


def test_boot_auth_rejects_one_byte_tamper_inside_received_body() -> None:
    _private, boot, raw_body, auth = _boot_auth_fixture()
    mutated = bytearray(raw_body)
    target = b'"estimated_input_tokens":10'
    changed_byte = raw_body.index(target) + len(target) - 1
    mutated[changed_byte] = ord("1")
    assert not verify_boot_auth(
        boot=boot,
        auth=auth,
        method="POST",
        path="/v1/internal/gateway/authorize",
        exact_body_bytes=bytes(mutated),
        signed_lookup_hash="lookup",
        resolved_lookup_hash="lookup",
        accepted_image_digests={boot.image_digest},
    )


def test_boot_auth_refuses_unknown_digest_even_if_persisted_approved() -> None:
    _private, boot, raw_body, auth = _boot_auth_fixture()
    assert boot.approved is True
    assert not verify_boot_auth(
        boot=boot,
        auth=auth,
        method="POST",
        path="/v1/internal/gateway/authorize",
        exact_body_bytes=raw_body,
        signed_lookup_hash="lookup",
        resolved_lookup_hash="lookup",
        accepted_image_digests={"sha256:" + "22" * 32},
    )


def test_boot_auth_empty_current_accepted_set_refuses_every_digest() -> None:
    _private, boot, raw_body, auth = _boot_auth_fixture()
    assert not verify_boot_auth(
        boot=boot,
        auth=auth,
        method="POST",
        path="/v1/internal/gateway/authorize",
        exact_body_bytes=raw_body,
        signed_lookup_hash="lookup",
        resolved_lookup_hash="lookup",
        accepted_image_digests=frozenset(),
    )


def test_boot_auth_unverified_or_mismatched_boot_is_refused() -> None:
    _private, boot, raw_body, auth = _boot_auth_fixture()
    unverified = GatewayBoot(**{**boot.__dict__, "verified": False})
    assert not verify_boot_auth(
        boot=unverified,
        auth=auth,
        method="POST",
        path="/v1/internal/gateway/authorize",
        exact_body_bytes=raw_body,
        signed_lookup_hash="lookup",
        resolved_lookup_hash="lookup",
        accepted_image_digests={boot.image_digest},
    )
    assert not verify_boot_auth(
        boot=None,
        auth=auth,
        method="POST",
        path="/v1/internal/gateway/authorize",
        exact_body_bytes=raw_body,
        signed_lookup_hash="lookup",
        resolved_lookup_hash="lookup",
        accepted_image_digests={boot.image_digest},
    )
    assert not verify_boot_auth(
        boot=boot,
        auth=BootAuthHeader(kid="other-kid", signature=auth.signature),
        method="POST",
        path="/v1/internal/gateway/authorize",
        exact_body_bytes=raw_body,
        signed_lookup_hash="lookup",
        resolved_lookup_hash="lookup",
        accepted_image_digests={boot.image_digest},
    )


def test_boot_auth_header_parser_rejects_ambiguous_values() -> None:
    assert parse_boot_auth_header("kid=boot,sig=abc") == BootAuthHeader("boot", "abc")
    assert parse_boot_auth_header("kid=one,kid=two,sig=abc") is None
    assert parse_boot_auth_header("kid=boot,sig=abc,extra=value") is None
    assert parse_boot_auth_header("kid=boot") is None
    assert parse_boot_auth_header(None) is None


# ---- boot registration: the attested enclave's one-time identity handshake --

REGISTER_PATH = "/v1/internal/gateway/spend-lease/register-boot"


def _request(path: str = REGISTER_PATH) -> Request:
    return Request({"type": "http", "method": "POST", "path": path, "headers": []})


def _jwk(private: Ed25519PrivateKey) -> dict[str, str]:
    return {
        "kty": "OKP",
        "crv": "Ed25519",
        "x": b64url_encode(private.public_key().public_bytes_raw()),
    }


def _registration_settings(digest: str) -> Settings:
    return Settings(environment="test", spend_lease_accepted_gcp_image_digests=digest)


def test_boot_registration_accepts_verified_gcp_approved_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    digest = "sha256:" + "11" * 32
    jwk = _jwk(Ed25519PrivateKey.generate())
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)
    monkeypatch.setattr(gateway, "gcp_attestation_image_digest", lambda _att: digest)
    response = gateway._register_gateway_boot_sync(  # noqa: SLF001
        _request(),
        GatewayBootRegistrationRequest(
            kid=receipt_kid(jwk),
            receipt_public_key=jwk,
            attestation_evidence="signed-gcp-evidence",
            attestation_kind="gcp",
        ),
        _registration_settings(digest),
    )
    assert response == {"data": {"verified": True}}
    stored = STORE.get_gateway_boot(receipt_kid(jwk))
    assert stored is not None and stored.verified is True and stored.approved is True
    assert stored.image_digest == digest


def test_boot_registration_kid_must_match_the_receipt_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    jwk = _jwk(Ed25519PrivateKey.generate())
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    with pytest.raises(HTTPException, match="kid does not match"):
        gateway._register_gateway_boot_sync(  # noqa: SLF001
            _request(),
            GatewayBootRegistrationRequest(
                kid="someone-else",
                receipt_public_key=jwk,
                attestation_evidence="signed-gcp-evidence",
                attestation_kind="gcp",
            ),
            _registration_settings("sha256:" + "11" * 32),
        )
    assert STORE.get_gateway_boot(receipt_kid(jwk)) is None


def test_boot_registration_rejects_evidence_that_does_not_commit_to_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    jwk = _jwk(Ed25519PrivateKey.generate())
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: False)
    with pytest.raises(HTTPException, match="does not commit"):
        gateway._register_gateway_boot_sync(  # noqa: SLF001
            _request(),
            GatewayBootRegistrationRequest(
                kid=receipt_kid(jwk),
                receipt_public_key=jwk,
                attestation_evidence="unbound",
                attestation_kind="gcp",
            ),
            _registration_settings("sha256:" + "11" * 32),
        )
    assert STORE.get_gateway_boot(receipt_kid(jwk)) is None


def test_boot_registration_requires_labelled_gcp_commitment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    digest = "sha256:" + "11" * 32
    jwk = _jwk(Ed25519PrivateKey.generate())
    kid = receipt_kid(jwk)
    commitment_hex = receipt_key_commitment(jwk).hex()
    header = b64url_encode(json.dumps({"alg": "RS256", "kid": "issuer-key"}).encode())

    def gcp_token(nonces: list[str]) -> str:
        payload = b64url_encode(json.dumps({"eat_nonce": nonces}).encode())
        return f"{header}.{payload}.c2ln"

    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)
    monkeypatch.setattr(gateway, "gcp_attestation_image_digest", lambda _att: digest)

    old_shape = gcp_token(["11" * 32, "22" * 32, commitment_hex])
    with pytest.raises(HTTPException) as exc_info:
        gateway._register_gateway_boot_sync(  # noqa: SLF001
            _request(),
            GatewayBootRegistrationRequest(
                kid=kid,
                receipt_public_key=jwk,
                attestation_evidence=old_shape,
                attestation_kind="gcp",
            ),
            _registration_settings(digest),
        )
    assert exc_info.value.status_code == 400
    assert STORE.get_gateway_boot(kid) is None

    new_shape = gcp_token(
        [
            "11" * 32,
            "22" * 32,
            commitment_hex,
            f"{RECEIPT_KEY_GCP_NONCE_LABEL}{commitment_hex}",
        ]
    )
    response = gateway._register_gateway_boot_sync(  # noqa: SLF001
        _request(),
        GatewayBootRegistrationRequest(
            kid=kid,
            receipt_public_key=jwk,
            attestation_evidence=new_shape,
            attestation_kind="gcp",
        ),
        _registration_settings(digest),
    )
    assert response == {"data": {"verified": True}}
    stored = STORE.get_gateway_boot(kid)
    assert stored is not None and stored.verified is True and stored.approved is True
    assert stored.image_digest == digest


def test_boot_registration_rejects_deeply_nested_gcp_token_with_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    digest = "sha256:" + "11" * 32
    jwk = _jwk(Ed25519PrivateKey.generate())
    kid = receipt_kid(jwk)
    header = b64url_encode(json.dumps({"alg": "RS256", "kid": "issuer-key"}).encode())
    payload = b64url_encode(b'{"eat_nonce":' + b"[" * 100_000 + b"]" * 100_000 + b"}")
    deep_token = f"{header}.{payload}.c2ln"

    def _fail_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network fetch must not happen for a deeply nested token")

    monkeypatch.setattr(receipt_keys, "_fetch_gcp_jwks", _fail_network)
    monkeypatch.setattr(receipt_keys.httpx, "Client", _fail_network)

    with pytest.raises(HTTPException) as exc_info:
        gateway._register_gateway_boot_sync(  # noqa: SLF001
            _request(),
            GatewayBootRegistrationRequest(
                kid=kid,
                receipt_public_key=jwk,
                attestation_evidence=deep_token,
                attestation_kind="gcp",
            ),
            _registration_settings(digest),
        )
    assert exc_info.value.status_code == 400
    assert STORE.get_gateway_boot(kid) is None


def _raw_token(payload: bytes, header: bytes = b'{"alg":"RS256","kid":"issuer-key"}') -> str:
    return f"{b64url_encode(header)}.{b64url_encode(payload)}.c2ln"


def _nested_json(value: bytes, depth: int) -> bytes:
    return b"[" * depth + value + b"]" * depth


def _without_recursing(call: Callable[[], Any]) -> Any:
    """The call's result, with a RecursionError turned into a one-line failure.

    Left to propagate, it makes pytest compare the locals of a thousand
    frames, each holding a deeply nested list, to find where the recursion
    repeats: about ten seconds for every failing case.
    """
    try:
        return call()
    except RecursionError:
        pass
    # Outside the handler, so the failure does not carry the RecursionError
    # as its context (pytest would render that too).
    pytest.fail("RecursionError: a deeply nested value was walked by recursion", pytrace=False)


def _unreadable_boot_evidence(jwk: dict[str, str]) -> dict[str, tuple[str, str]]:
    """Evidence no caller may crash on, by name: (wire attestation kind, evidence)."""
    commitment_hex = receipt_key_commitment(jwk).hex()
    labelled = json.dumps(f"{RECEIPT_KEY_GCP_NONCE_LABEL}{commitment_hex}").encode()
    deep_runtime = b'{"receipt_key_fp":' + _nested_json(b'"x"', 1_500) + b"}"
    big_int_runtime = b'{"x":' + b"1" * 5_000 + b"}"
    aws_claims = {"user_data": bytes(96) + receipt_key_commitment(jwk)}

    def azure_with_runtime(runtime: bytes) -> str:
        return _raw_token(
            json.dumps({"x-ms-runtime": base64.b64encode(runtime).decode("ascii")}).encode()
        )

    return {
        "gcp-eat-nonce-1500-deep-holding-the-entry": (
            "gcp",
            _raw_token(b'{"eat_nonce":' + _nested_json(labelled, 1_500) + b"}"),
        ),
        "gcp-payload-is-a-list": ("gcp", _raw_token(b"[" + labelled + b"]")),
        "gcp-header-is-a-list": (
            "gcp",
            _raw_token(b'{"eat_nonce":[' + labelled + b"]}", header=b"[]"),
        ),
        "azure-receipt-key-fp-1500-deep-inline": (
            "azure",
            _raw_token(b'{"x-ms-runtime":' + deep_runtime + b"}"),
        ),
        "azure-receipt-key-fp-1500-deep-base64": ("azure", azure_with_runtime(deep_runtime)),
        "azure-receipt-key-fp-100000-deep-base64": (
            "azure",
            azure_with_runtime(
                b'{"receipt_key_fp":' + _nested_json(b'"x"', 100_000) + b"}"
            ),
        ),
        "azure-runtime-with-a-5000-digit-integer": ("azure", azure_with_runtime(big_int_runtime)),
        "azure-payload-is-a-list": ("azure", _raw_token(b'["x"]')),
        "aws-payload-is-a-list-holding-the-claims": (
            "aws",
            b64url_encode(cbor2.dumps([b"protected", {}, cbor2.dumps([aws_claims]), b"signature"])),
        ),
        "aws-third-part-is-the-claims-not-bytes": (
            "aws",
            b64url_encode(cbor2.dumps([b"protected", {}, aws_claims, b"signature"])),
        ),
        "aws-three-parts": (
            "aws",
            b64url_encode(cbor2.dumps([b"protected", {}, cbor2.dumps(aws_claims)])),
        ),
        "aws-document-cut-short": (
            "aws",
            b64url_encode(
                cbor2.dumps([b"protected", {}, cbor2.dumps(aws_claims), b"signature"])[:-1]
            ),
        ),
        "aws-arrays-100000-deep": ("aws", b64url_encode(b"\x81" * 100_000 + b"\x00")),
    }


@pytest.mark.parametrize(
    "name",
    sorted(
        _unreadable_boot_evidence(
            {"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(bytes(32))}
        )
    ),
)
def test_boot_registration_answers_400_for_unreadable_evidence(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    digest = "sha256:" + "11" * 32
    jwk = _jwk(Ed25519PrivateKey.generate())
    kid = receipt_kid(jwk)
    wire_kind, evidence = _unreadable_boot_evidence(jwk)[name]

    def _fail_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("no network fetch for evidence that names no key")

    monkeypatch.setattr(receipt_keys, "_fetch_gcp_jwks", _fail_network)
    monkeypatch.setattr(receipt_keys.httpx, "Client", _fail_network)

    def register() -> dict[str, Any]:
        return gateway._register_gateway_boot_sync(  # noqa: SLF001
            _request(),
            GatewayBootRegistrationRequest(
                kid=kid,
                receipt_public_key=jwk,
                attestation_evidence=evidence,
                attestation_kind=wire_kind,
            ),
            _registration_settings(digest),
        )

    with pytest.raises(HTTPException) as exc_info:
        _without_recursing(register)
    assert exc_info.value.status_code == 400
    assert STORE.get_gateway_boot(kid) is None


@pytest.mark.parametrize("depth", [3, 1_100, 1_500, 5_000])
@pytest.mark.parametrize("place", ["top-level", "container"])
def test_boot_registration_reads_a_deeply_nested_image_digest_like_a_shallow_one(
    depth: int,
    place: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The token carries the labelled entry, so the commitment check passes and
    # the image digest is read next. A digest claim nested this deep parses in
    # the JSON decoder; reading it must give the shallow list's answer (the
    # digest, or 400 for a malformed one), never an unhandled RecursionError.
    digest = "sha256:" + "11" * 32
    jwk = _jwk(Ed25519PrivateKey.generate())
    kid = receipt_kid(jwk)
    labelled = json.dumps(
        f"{RECEIPT_KEY_GCP_NONCE_LABEL}{receipt_key_commitment(jwk).hex()}"
    ).encode()
    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)

    def evidence(digest_value: str) -> str:
        nested = _nested_json(json.dumps(digest_value).encode(), depth)
        if place == "top-level":
            claims = b'"image_digest":' + nested
        else:
            claims = b'"submods":{"container":{"image_digest":' + nested + b"}}"
        return _raw_token(b'{"eat_nonce":[' + labelled + b"]," + claims + b"}")

    def register(token: str) -> dict[str, Any]:
        return gateway._register_gateway_boot_sync(  # noqa: SLF001
            _request(),
            GatewayBootRegistrationRequest(
                kid=kid,
                receipt_public_key=jwk,
                attestation_evidence=token,
                attestation_kind="gcp",
            ),
            _registration_settings(digest),
        )

    STORE.reset()
    with pytest.raises(HTTPException) as exc_info:
        _without_recursing(lambda: register(evidence("sha256:short")))
    assert exc_info.value.status_code == 400
    assert "image digest is malformed" in str(exc_info.value.detail)
    assert STORE.get_gateway_boot(kid) is None

    assert _without_recursing(lambda: register(evidence(digest))) == {"data": {"verified": True}}
    stored = STORE.get_gateway_boot(kid)
    assert stored is not None and stored.verified is True and stored.approved is True
    assert stored.image_digest == digest


def test_boot_registration_records_wrong_gcp_image_digest_as_unapproved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    configured = "sha256:" + "11" * 32
    observed = "sha256:" + "22" * 32
    jwk = _jwk(Ed25519PrivateKey.generate())
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)
    monkeypatch.setattr(gateway, "gcp_attestation_image_digest", lambda _att: observed)
    response = gateway._register_gateway_boot_sync(  # noqa: SLF001
        _request(),
        GatewayBootRegistrationRequest(
            kid=receipt_kid(jwk),
            receipt_public_key=jwk,
            attestation_evidence="signed-gcp-evidence",
            attestation_kind="gcp",
        ),
        _registration_settings(configured),
    )
    # Verified (the chain is good) but not approved: acceptance is decided at
    # authorize time against the live digest set, never at registration.
    assert response == {"data": {"verified": True}}
    stored = STORE.get_gateway_boot(receipt_kid(jwk))
    assert stored is not None and stored.approved is False and stored.image_digest == observed


def test_boot_registration_rejects_bad_gcp_chain_without_storing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    jwk = _jwk(Ed25519PrivateKey.generate())
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)

    def bad_chain(_att: str) -> None:
        raise ValueError("bad chain")

    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", bad_chain)
    with pytest.raises(HTTPException, match="bad chain"):
        gateway._register_gateway_boot_sync(  # noqa: SLF001
            _request(),
            GatewayBootRegistrationRequest(
                kid=receipt_kid(jwk),
                receipt_public_key=jwk,
                attestation_evidence="forged",
                attestation_kind="gcp",
            ),
            _registration_settings("sha256:" + "11" * 32),
        )
    assert STORE.get_gateway_boot(receipt_kid(jwk)) is None


def test_boot_registration_records_aws_as_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    jwk = _jwk(Ed25519PrivateKey.generate())
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    response = gateway._register_gateway_boot_sync(  # noqa: SLF001
        _request(),
        GatewayBootRegistrationRequest(
            kid=receipt_kid(jwk),
            receipt_public_key=jwk,
            attestation_evidence="bound-aws-cose",
            attestation_kind="aws",
        ),
        _registration_settings("sha256:" + "11" * 32),
    )
    assert response == {"data": {"verified": False}}
    stored = STORE.get_gateway_boot(receipt_kid(jwk))
    assert stored is not None and stored.verified is False and stored.approved is False


def test_boot_registration_wire_contract_accepts_literal_enclave_body(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire_fixture = (
        '{"kid":"testkid","receipt_public_key":{"kty":"OKP","crv":"Ed25519",'
        '"x":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="},'
        '"attestation_evidence":"<...>","attestation_kind":"gcp"}'
    )
    monkeypatch.setattr(gateway, "receipt_kid", lambda _jwk: "testkid")
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)
    monkeypatch.setattr(gateway, "gcp_attestation_image_digest", lambda _att: "")

    response = client.post(
        "/internal/gateway/spend-lease/register-boot",
        content=wire_fixture,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"data"}
    assert set(payload["data"]) == {"verified"}
    assert isinstance(payload["data"]["verified"], bool)


def _register(
    monkeypatch: pytest.MonkeyPatch,
    jwk: dict[str, str],
    capabilities: dict[str, Any] | None,
) -> GatewayBoot:
    digest = "sha256:" + "11" * 32
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)
    monkeypatch.setattr(gateway, "gcp_attestation_image_digest", lambda _att: digest)
    body: dict[str, Any] = {
        "kid": receipt_kid(jwk),
        "receipt_public_key": jwk,
        "attestation_evidence": "signed-gcp-evidence",
        "attestation_kind": "gcp",
    }
    if capabilities is not None:
        body["capabilities"] = capabilities
    gateway._register_gateway_boot_sync(  # noqa: SLF001
        _request(),
        GatewayBootRegistrationRequest(**body),
        _registration_settings(digest),
    )
    stored = STORE.get_gateway_boot(receipt_kid(jwk))
    assert stored is not None
    return stored


@pytest.mark.parametrize(
    ("capabilities", "usage", "stream_open", "key_source", "outbox"),
    [
        # An enclave built before the declaration existed sends none.
        (None, False, False, False, False),
        ({}, False, False, False, False),
        ({"usage_heartbeat": True}, True, False, False, False),
        ({"usage_heartbeat": True, "stream_open_heartbeat": True}, True, True, False, False),
        ({"usage_heartbeat": False, "stream_open_heartbeat": True}, False, True, False, False),
        # A capability this release does not know is ignored, not refused.
        ({"usage_heartbeat": True, "a_later_capability": True}, True, False, False, False),
        # E4 R2: the two declarations the enclave's outbox work adds, each
        # stored on its own, independent of the heartbeat declarations.
        ({"idempotency_key_source": True}, False, False, True, False),
        ({"settle_outbox": True}, False, False, False, True),
        ({"usage_heartbeat": True, "idempotency_key_source": True, "settle_outbox": True},
         True, False, True, True),
        ({"idempotency_key_source": False, "settle_outbox": False}, False, False, False, False),
    ],
)
def test_boot_registration_stores_what_the_boot_declares(
    monkeypatch: pytest.MonkeyPatch,
    capabilities: dict[str, Any] | None,
    usage: bool,
    stream_open: bool,
    key_source: bool,
    outbox: bool,
) -> None:
    STORE.reset()
    stored = _register(monkeypatch, _jwk(Ed25519PrivateKey.generate()), capabilities)
    assert stored.declares_usage_heartbeat is usage
    assert stored.declares_stream_open_heartbeat is stream_open
    assert stored.declares_idempotency_key_source is key_source
    assert stored.declares_settle_outbox is outbox


def test_boot_reregistration_replaces_the_declarations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A declaration is what the latest registration says, never the union of
    # every registration: one that omits it withdraws it.
    STORE.reset()
    jwk = _jwk(Ed25519PrivateKey.generate())
    declared = _register(
        monkeypatch, jwk, {
            "usage_heartbeat": True, "stream_open_heartbeat": True,
            "idempotency_key_source": True, "settle_outbox": True,
        },
    )
    assert declared.declares_usage_heartbeat and declared.declares_stream_open_heartbeat
    assert declared.declares_idempotency_key_source and declared.declares_settle_outbox

    withdrawn = _register(monkeypatch, jwk, None)
    assert withdrawn.declares_usage_heartbeat is False
    assert withdrawn.declares_stream_open_heartbeat is False
    assert withdrawn.declares_idempotency_key_source is False
    assert withdrawn.declares_settle_outbox is False
    # The identity and its verification are still merged upward, as before.
    assert withdrawn.verified is True and withdrawn.approved is True

    again = _register(monkeypatch, jwk, {"usage_heartbeat": True, "settle_outbox": True})
    assert again.declares_usage_heartbeat is True
    assert again.declares_stream_open_heartbeat is False
    assert again.declares_idempotency_key_source is False
    assert again.declares_settle_outbox is True


@pytest.mark.parametrize("value", ["true", 1, "yes", None, [True]])
@pytest.mark.parametrize(
    "capability",
    [
        "usage_heartbeat",
        "stream_open_heartbeat",
        "idempotency_key_source",
        "settle_outbox",
        "messages_heartbeat",
    ],
)
def test_boot_registration_refuses_a_declaration_that_is_not_a_boolean(
    capability: str, value: object,
) -> None:
    # "true" or 1 read as a declaration would let a malformed registration
    # claim heartbeats. Only a JSON boolean declares anything.
    with pytest.raises(ValueError):
        GatewayBootRegistrationRequest(
            kid="kid",
            receipt_public_key={"kty": "OKP"},
            attestation_evidence="evidence",
            attestation_kind="gcp",
            capabilities={capability: value},
        )


def test_boot_registration_wire_contract_accepts_declared_capabilities(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire_fixture = (
        '{"kid":"testkid","receipt_public_key":{"kty":"OKP","crv":"Ed25519",'
        '"x":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="},'
        '"attestation_evidence":"<...>","attestation_kind":"gcp",'
        '"capabilities":{"usage_heartbeat":true,"stream_open_heartbeat":false,'
        '"idempotency_key_source":true,"settle_outbox":true}}'
    )
    monkeypatch.setattr(gateway, "receipt_kid", lambda _jwk: "testkid")
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)
    monkeypatch.setattr(gateway, "gcp_attestation_image_digest", lambda _att: "")

    response = client.post(
        "/internal/gateway/spend-lease/register-boot",
        content=wire_fixture,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 200, response.text
    # The answer is unchanged: an enclave that declares decodes what it did before.
    assert response.json() == {"data": {"verified": True}}
    stored = STORE.get_gateway_boot("testkid")
    assert stored is not None
    assert stored.declares_usage_heartbeat is True
    assert stored.declares_stream_open_heartbeat is False
    assert stored.declares_idempotency_key_source is True
    assert stored.declares_settle_outbox is True


def test_boot_registration_wire_contract_without_the_e4_declarations(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The enclave at quill-cloud-proxy #588 sends only usage_heartbeat; its
    # body is byte-identical before and after R2 and reads as undeclared for
    # the two R2 capabilities.
    wire_fixture = (
        '{"kid":"testkid","receipt_public_key":{"kty":"OKP","crv":"Ed25519",'
        '"x":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="},'
        '"attestation_evidence":"<...>","attestation_kind":"gcp",'
        '"capabilities":{"usage_heartbeat":true}}'
    )
    monkeypatch.setattr(gateway, "receipt_kid", lambda _jwk: "testkid")
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)
    monkeypatch.setattr(gateway, "gcp_attestation_image_digest", lambda _att: "")

    response = client.post(
        "/internal/gateway/spend-lease/register-boot",
        content=wire_fixture,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"data": {"verified": True}}
    stored = STORE.get_gateway_boot("testkid")
    assert stored is not None
    assert stored.declares_usage_heartbeat is True
    assert stored.declares_idempotency_key_source is False
    assert stored.declares_settle_outbox is False


@pytest.mark.parametrize(
    "absent",
    [
        # A body written before #1519.
        {
            "declares_usage_heartbeat", "declares_stream_open_heartbeat",
            "declares_idempotency_key_source", "declares_settle_outbox",
            "declares_messages_heartbeat",
        },
        # A body written by the release before R2.
        {
            "declares_idempotency_key_source",
            "declares_settle_outbox",
            "declares_messages_heartbeat",
        },
        # A body written before step 15 increment 1.
        {"declares_messages_heartbeat"},
    ],
)
def test_boot_record_stored_before_the_declaration_reads_as_undeclared(
    absent: set[str],
) -> None:
    _private, boot, _raw_body, _auth = _boot_auth_fixture()
    legacy = {key: value for key, value in boot.__dict__.items() if key not in absent}
    decoded = decode_auth_record(json.dumps(legacy), GatewayBoot)
    assert decoded.declares_usage_heartbeat is False
    assert decoded.declares_stream_open_heartbeat is False
    assert decoded.declares_idempotency_key_source is False
    assert decoded.declares_settle_outbox is False
    assert decoded.declares_messages_heartbeat is False


def test_boot_registration_route_stores_messages_heartbeat_and_defaults_false(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)
    monkeypatch.setattr(gateway, "gcp_attestation_image_digest", lambda _att: "sha256:" + "11" * 32)

    def post_boot(capabilities: dict[str, Any] | None) -> tuple[str, Any]:
        jwk = _jwk(Ed25519PrivateKey.generate())
        kid = receipt_kid(jwk)
        payload: dict[str, Any] = {
            "kid": kid,
            "receipt_public_key": jwk,
            "attestation_evidence": "<...>",
            "attestation_kind": "gcp",
        }
        if capabilities is not None:
            payload["capabilities"] = capabilities
        resp = client.post(
            "/internal/gateway/spend-lease/register-boot",
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )
        return kid, resp

    declared_kid, declared_resp = post_boot(
        {"usage_heartbeat": True, "messages_heartbeat": True}
    )
    assert declared_resp.status_code == 200, declared_resp.text
    declared_boot = STORE.get_gateway_boot(declared_kid)
    assert declared_boot is not None
    assert declared_boot.declares_usage_heartbeat is True
    assert declared_boot.declares_messages_heartbeat is True

    without_field_kid, without_field_resp = post_boot({"usage_heartbeat": True})
    assert without_field_resp.status_code == 200, without_field_resp.text
    without_field_boot = STORE.get_gateway_boot(without_field_kid)
    assert without_field_boot is not None
    assert without_field_boot.declares_usage_heartbeat is True
    assert without_field_boot.declares_messages_heartbeat is False

    older_body_kid, older_body_resp = post_boot(None)
    assert older_body_resp.status_code == 200, older_body_resp.text
    older_body_boot = STORE.get_gateway_boot(older_body_kid)
    assert older_body_boot is not None
    assert older_body_boot.declares_messages_heartbeat is False


def test_boot_registration_route_answers_400_on_messages_heartbeat_collision(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    STORE.reset()
    monkeypatch.setattr(gateway, "attestation_commits_to_jwk", lambda *_args: True)
    monkeypatch.setattr(gateway, "verify_gcp_attestation_chain", lambda _att: None)
    monkeypatch.setattr(gateway, "gcp_attestation_image_digest", lambda _att: "sha256:" + "11" * 32)

    def post_boot(jwk: dict[str, str], capabilities: dict[str, Any] | None) -> Any:
        payload: dict[str, Any] = {
            "kid": receipt_kid(jwk),
            "receipt_public_key": jwk,
            "attestation_evidence": "<...>",
            "attestation_kind": "gcp",
        }
        if capabilities is not None:
            payload["capabilities"] = capabilities
        return client.post(
            "/internal/gateway/spend-lease/register-boot",
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )

    jwk_declared = _jwk(Ed25519PrivateKey.generate())
    kid_declared = receipt_kid(jwk_declared)
    first = post_boot(jwk_declared, {"usage_heartbeat": True, "messages_heartbeat": True})
    assert first.status_code == 200, first.text

    same = post_boot(jwk_declared, {"usage_heartbeat": True, "messages_heartbeat": True})
    assert same.status_code == 200, same.text

    changed_other = post_boot(jwk_declared, {"usage_heartbeat": False, "messages_heartbeat": True})
    assert changed_other.status_code == 400
    assert "spend-lease boot kid collision" in changed_other.text

    withdrawn = post_boot(jwk_declared, {"usage_heartbeat": True})
    assert withdrawn.status_code == 400
    assert "spend-lease boot kid collision" in withdrawn.text

    kept = STORE.get_gateway_boot(kid_declared)
    assert kept is not None
    assert kept.declares_usage_heartbeat is True
    assert kept.declares_messages_heartbeat is True

    jwk_legacy = _jwk(Ed25519PrivateKey.generate())
    kid_legacy = receipt_kid(jwk_legacy)
    assert post_boot(jwk_legacy, {"usage_heartbeat": True}).status_code == 200
    added = post_boot(jwk_legacy, {"usage_heartbeat": True, "messages_heartbeat": True})
    assert added.status_code == 400
    assert "spend-lease boot kid collision" in added.text
    legacy_kept = STORE.get_gateway_boot(kid_legacy)
    assert legacy_kept is not None and legacy_kept.declares_messages_heartbeat is False


class _RacingBootConn:
    """Connection wrapper that hides a configured number of boot reads.

    The winning boot row is already committed in the underlying SQLite table.
    Hiding the first SELECT reproduces a concurrent first registration that
    commits after the loser's initial FOR UPDATE read: the real ON CONFLICT
    DO NOTHING insert sees the winner and returns rowcount 0, the second
    FOR UPDATE read sees the winner, and a rollback on collision leaves the
    winner committed in the table.
    """

    def __init__(self, inner: Any, *, hidden_reads: int = 1) -> None:
        self._inner = inner
        self._hidden_reads = hidden_reads
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    def transaction(self) -> Any:
        @contextlib.contextmanager
        def _txn() -> Iterator[_RacingBootConn]:
            with self._inner.transaction():
                yield self

        return _txn()

    def execute(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any) -> Any:
        self.statements.append((sql, params))
        if (
            self._hidden_reads > 0
            and sql.startswith("SELECT body FROM tr_entities")
            and params[:1] == (GATEWAY_BOOT_KIND,)
        ):
            self._hidden_reads -= 1
            return SimpleNamespace(fetchone=lambda: None)
        return self._inner.execute(sql, params, **kwargs)


def _assert_first_registration_race_sql(statements: list[tuple[str, tuple[Any, ...]]]) -> None:
    assert len(statements) >= 3
    assert statements[0][0].startswith("SELECT body FROM tr_entities")
    assert statements[0][0].endswith("FOR UPDATE")
    assert "ON CONFLICT (kind, id) DO NOTHING" in statements[1][0]
    assert statements[2][0].startswith("SELECT body FROM tr_entities")
    assert statements[2][0].endswith("FOR UPDATE")


@pytest.mark.parametrize("winner_verdicts", [(False, True), (True, False), (False, False)])
@pytest.mark.parametrize("incoming_verdicts", [(False, True), (True, False)])
def test_postgres_observe_gateway_boot_race_merges_upward(
    winner_verdicts: tuple[bool, bool],
    incoming_verdicts: tuple[bool, bool],
) -> None:
    _private, base_boot, _raw_body, _auth = _boot_auth_fixture()
    winner = dataclasses.replace(
        base_boot,
        approved=winner_verdicts[0],
        verified=winner_verdicts[1],
        registered_at="2026-10-19T00:00:00Z",
        declares_usage_heartbeat=True,
        declares_messages_heartbeat=True,
    )
    incoming = dataclasses.replace(
        winner, approved=incoming_verdicts[0], verified=incoming_verdicts[1], registered_at="2026-10-19T00:05:00Z",
    )

    raw_conn = sqlite_postgres_conn()
    try:
        seed_store = postgres_store_on(raw_conn)
        assert seed_store.observe_gateway_boot(winner) == winner

        racing_conn = _RacingBootConn(raw_conn, hidden_reads=1)
        racing_store = postgres_store_on(racing_conn)
        merged = racing_store.observe_gateway_boot(incoming)

        expected = dataclasses.replace(
            winner,
            approved=winner_verdicts[0] or incoming_verdicts[0],
            verified=winner_verdicts[1] or incoming_verdicts[1],
        )
        assert merged == expected
        assert seed_store.get_gateway_boot(base_boot.kid) == expected
        _assert_first_registration_race_sql(racing_conn.statements)
        assert len(racing_conn.statements) == 4
        assert "ON CONFLICT (kind, id) DO UPDATE" in racing_conn.statements[3][0]
    finally:
        raw_conn._raw.close()


def test_postgres_observe_gateway_boot_race_refuses_another_jwk() -> None:
    _private, winner, _raw_body, _auth = _boot_auth_fixture()
    other_jwk = _jwk(Ed25519PrivateKey.generate())
    incoming = dataclasses.replace(winner, jwk=other_jwk)

    raw_conn = sqlite_postgres_conn()
    try:
        seed_store = postgres_store_on(raw_conn)
        assert seed_store.observe_gateway_boot(winner) == winner

        racing_conn = _RacingBootConn(raw_conn, hidden_reads=1)
        racing_store = postgres_store_on(racing_conn)
        with pytest.raises(ValueError, match="spend-lease boot kid collision"):
            racing_store.observe_gateway_boot(incoming)

        assert seed_store.get_gateway_boot(winner.kid) == winner
        _assert_first_registration_race_sql(racing_conn.statements)
        assert len(racing_conn.statements) == 3
    finally:
        raw_conn._raw.close()


@pytest.mark.parametrize(
    ("winner_changes", "incoming_changes"),
    [
        # Winner declares messages_heartbeat and incoming changes another capability.
        (
            {"declares_usage_heartbeat": True, "declares_messages_heartbeat": True},
            {"declares_usage_heartbeat": False, "declares_messages_heartbeat": True},
        ),
        # Winner declares messages_heartbeat and incoming omits it.
        (
            {"declares_usage_heartbeat": True, "declares_messages_heartbeat": True},
            {"declares_usage_heartbeat": True, "declares_messages_heartbeat": False},
        ),
        # Winner omits messages_heartbeat and incoming declares it.
        (
            {"declares_usage_heartbeat": True, "declares_messages_heartbeat": False},
            {"declares_usage_heartbeat": True, "declares_messages_heartbeat": True},
        ),
    ],
)
def test_postgres_observe_gateway_boot_race_refuses_capability_collision(
    winner_changes: dict[str, bool],
    incoming_changes: dict[str, bool],
) -> None:
    _private, base_boot, _raw_body, _auth = _boot_auth_fixture()
    winner = dataclasses.replace(base_boot, **winner_changes)
    incoming = dataclasses.replace(base_boot, **incoming_changes)

    raw_conn = sqlite_postgres_conn()
    try:
        seed_store = postgres_store_on(raw_conn)
        assert seed_store.observe_gateway_boot(winner) == winner

        racing_conn = _RacingBootConn(raw_conn, hidden_reads=1)
        racing_store = postgres_store_on(racing_conn)
        with pytest.raises(ValueError, match="spend-lease boot kid collision"):
            racing_store.observe_gateway_boot(incoming)

        assert seed_store.get_gateway_boot(winner.kid) == winner
        _assert_first_registration_race_sql(racing_conn.statements)
        assert len(racing_conn.statements) == 3
    finally:
        raw_conn._raw.close()


def test_postgres_observe_gateway_boot_missing_after_conflict_fails_closed() -> None:
    _private, winner, _raw_body, _auth = _boot_auth_fixture()
    other_jwk = _jwk(Ed25519PrivateKey.generate())
    incoming = dataclasses.replace(winner, jwk=other_jwk)

    raw_conn = sqlite_postgres_conn()
    try:
        seed_store = postgres_store_on(raw_conn)
        assert seed_store.observe_gateway_boot(winner) == winner

        racing_conn = _RacingBootConn(raw_conn, hidden_reads=2)
        racing_store = postgres_store_on(racing_conn)
        with pytest.raises(StoreConflict, match="missing after insert conflict"):
            racing_store.observe_gateway_boot(incoming)

        assert seed_store.get_gateway_boot(winner.kid) == winner
        _assert_first_registration_race_sql(racing_conn.statements)
        assert len(racing_conn.statements) == 3
    finally:
        raw_conn._raw.close()


def test_authorize_gateway_forwards_exact_cached_body_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The boot signature covers the request bytes exactly as the enclave sent
    # them. The async endpoint must hand those cached bytes, not a
    # re-serialization of the parsed model, to the verifier.
    raw_body = b'{ "api_key_lookup_hash" : "lookup", "model" : "model" }'
    body = GatewayAuthorizeRequest(**json.loads(raw_body))
    received = False

    async def receive() -> dict[str, Any]:
        nonlocal received
        if received:
            return {"type": "http.request", "body": b"", "more_body": False}
        received = True
        return {"type": "http.request", "body": raw_body, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/internal/gateway/authorize",
            "headers": [],
        },
        receive,
    )
    captured: dict[str, bytes] = {}

    def authorize_sync(
        _request: Request,
        _body: GatewayAuthorizeRequest,
        _settings: Settings,
        exact_body_bytes: bytes,
    ) -> dict[str, Any]:
        captured["body"] = exact_body_bytes
        return {"data": {"authorization_id": "gwa-exact-body"}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync", authorize_sync)
    result = asyncio.run(gateway.authorize_gateway(request, body, Settings(environment="test")))
    assert result["data"]["authorization_id"] == "gwa-exact-body"
    assert captured["body"] == raw_body
