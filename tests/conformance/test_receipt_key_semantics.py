"""Append-only receipt-key semantics shared by every storage backend."""

from __future__ import annotations

import base64
import hashlib
import json
import logging

import cbor2

from trusted_router.receipt_keys import (
    RECEIPT_KEY_GCP_NONCE_LABEL,
    b64url_encode,
    receipt_attestation_sha256,
    receipt_key_commitment,
)
from trusted_router.storage_models import ReceiptKey
from trusted_router.store_protocol import Store


def _jwk(seed: str) -> dict[str, str]:
    public_key = hashlib.sha256(seed.encode()).digest()
    return {"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(public_key)}


def _kid(jwk: dict[str, str]) -> str:
    raw = base64.urlsafe_b64decode(jwk["x"] + "==")
    return b64url_encode(hashlib.sha256(raw).digest())


def _gcp_att(jwk: dict[str, str], marker: str) -> str:
    commitment_hex = receipt_key_commitment(jwk).hex()
    header = b64url_encode(json.dumps({"alg": "RS256"}).encode())
    payload = b64url_encode(
        json.dumps(
            {
                "eat_nonce": [
                    "11" * 32,
                    "22" * 32,
                    commitment_hex,
                    f"{RECEIPT_KEY_GCP_NONCE_LABEL}{commitment_hex}",
                ],
                "marker": marker,
            }
        ).encode()
    )
    return f"{header}.{payload}.c2ln"


def test_receipt_key_log_keeps_every_attestation_version(
    store: Store,
    unique: str,
    caplog,
) -> None:
    jwk = _jwk(unique)
    kid = _kid(jwk)
    first = ReceiptKey(
        kid=kid,
        jwk=jwk,
        att=_gcp_att(jwk, "first"),
        att_kind="gcp-cs-jwt",
        plane="api.example",
        first_seen="2026-08-26T00:00:00Z",
        last_seen="2026-08-26T00:00:00Z",
        verified=False,
    )
    second_version = ReceiptKey(
        kid=kid,
        jwk={**jwk, "d": "must-never-be-stored"},
        att=_gcp_att(jwk, "refreshed"),
        att_kind="gcp-cs-jwt",
        plane="attacker.example",
        first_seen="2099-01-01T00:00:00Z",
        last_seen="2026-08-26T00:05:00Z",
        verified=True,
    )

    assert store.observe_receipt_key(first) == "appended"
    assert store.observe_receipt_key(second_version) == "appended"

    rows = store.list_receipt_keys(kid=kid)
    assert len(rows) == 2
    expected_hashes = sorted(
        [
            receipt_attestation_sha256(first.att, first.att_kind),
            receipt_attestation_sha256(second_version.att, second_version.att_kind),
        ]
    )
    assert [row.att_sha256 for row in rows] == expected_hashes
    assert {row.first_seen for row in rows} == {
        first.first_seen,
        second_version.first_seen,
    }

    same_document = ReceiptKey(
        kid=kid,
        jwk={**jwk, "d": "must-never-be-stored"},
        att=first.att,
        att_kind=first.att_kind,
        plane="attacker.example",
        first_seen="2099-01-01T00:00:00Z",
        last_seen="2026-08-26T00:10:00Z",
        verified=True,
    )
    assert (
        store.observe_receipt_key(same_document, refresh_last_seen=False)
        == "unchanged"
    )
    assert store.list_receipt_keys(kid=kid) == rows

    assert store.observe_receipt_key(same_document) == "refreshed"
    rows = store.list_receipt_keys(kid=kid)
    assert len(rows) == 2
    refreshed = next(row for row in rows if row.att == first.att)
    assert refreshed.att == first.att
    assert refreshed.jwk == jwk
    assert refreshed.plane == first.plane
    assert refreshed.first_seen == first.first_seen
    assert refreshed.last_seen == same_document.last_seen
    assert refreshed.verified is True

    collision = ReceiptKey(
        kid=kid,
        jwk=_jwk(f"{unique}-different"),
        att=_gcp_att(_jwk(f"{unique}-different"), "collision"),
        att_kind="gcp-cs-jwt",
        plane="api.example",
        first_seen="2026-08-26T00:10:00Z",
        last_seen="2026-08-26T00:10:00Z",
    )
    with caplog.at_level(logging.ERROR, logger="trusted_router.receipt_keys"):
        assert store.observe_receipt_key(collision) == "conflict"
    assert "ALERT receipt_key_kid_collision" in caplog.text
    assert store.list_receipt_keys(kid=kid) == rows


def test_receipt_key_log_refuses_gcp_token_with_only_bare_commitment(
    store: Store,
    unique: str,
) -> None:
    jwk = _jwk(f"{unique}-bare-only")
    kid = _kid(jwk)
    header = b64url_encode(json.dumps({"alg": "RS256"}).encode())
    payload = b64url_encode(
        json.dumps(
            {
                "eat_nonce": ["11" * 32, "22" * 32, receipt_key_commitment(jwk).hex()],
                "marker": "old-shape",
            }
        ).encode()
    )
    old_shape = ReceiptKey(
        kid=kid,
        jwk=jwk,
        att=f"{header}.{payload}.c2ln",
        att_kind="gcp-cs-jwt",
        plane="api.example",
        first_seen="2026-08-26T00:00:00Z",
        last_seen="2026-08-26T00:00:00Z",
        verified=False,
    )

    assert store.observe_receipt_key(old_shape) == "invalid"
    assert store.list_receipt_keys(kid=kid) == []


def test_receipt_key_log_refuses_deeply_nested_gcp_token(
    store: Store,
    unique: str,
) -> None:
    jwk = _jwk(f"{unique}-deep-json")
    kid = _kid(jwk)
    header = b64url_encode(json.dumps({"alg": "RS256"}).encode())
    payload = b64url_encode(b'{"eat_nonce":' + b"[" * 100_000 + b"]" * 100_000 + b"}")
    deep_token = ReceiptKey(
        kid=kid,
        jwk=jwk,
        att=f"{header}.{payload}.c2ln",
        att_kind="gcp-cs-jwt",
        plane="api.example",
        first_seen="2026-08-26T00:00:00Z",
        last_seen="2026-08-26T00:00:00Z",
        verified=False,
    )

    assert store.observe_receipt_key(deep_token) == "invalid"
    assert store.list_receipt_keys(kid=kid) == []


def _raw_token(payload: bytes, header: bytes = b'{"alg":"RS256"}') -> str:
    return f"{b64url_encode(header)}.{b64url_encode(payload)}.c2ln"


def _nested_json(value: bytes, depth: int) -> bytes:
    return b"[" * depth + value + b"]" * depth


def test_receipt_key_log_refuses_unreadable_documents_and_stays_usable(
    store: Store,
    unique: str,
) -> None:
    # None of these may escape the store as an exception (a RecursionError
    # from walking a deeply nested value, an AttributeError from a payload
    # that is not an object): each is "invalid", nothing is kept, and the
    # same store still appends a good document for the same key afterwards.
    jwk = _jwk(f"{unique}-unreadable")
    kid = _kid(jwk)
    commitment_hex = receipt_key_commitment(jwk).hex()
    labelled = json.dumps(f"{RECEIPT_KEY_GCP_NONCE_LABEL}{commitment_hex}").encode()
    deep_runtime = b'{"receipt_key_fp":' + _nested_json(b'"x"', 1_500) + b"}"
    aws_claims = {"user_data": bytes(96) + receipt_key_commitment(jwk)}

    def azure_with_runtime(runtime: bytes) -> str:
        return _raw_token(
            json.dumps({"x-ms-runtime": base64.b64encode(runtime).decode("ascii")}).encode()
        )

    documents = {
        "gcp eat_nonce 1,500 deep holding the entry": (
            _raw_token(b'{"eat_nonce":' + _nested_json(labelled, 1_500) + b"}"),
            "gcp-cs-jwt",
        ),
        "gcp payload is a list": (_raw_token(b"[" + labelled + b"]"), "gcp-cs-jwt"),
        "gcp header is a list": (
            _raw_token(b'{"eat_nonce":[' + labelled + b"]}", header=b"[]"),
            "gcp-cs-jwt",
        ),
        "azure receipt_key_fp 1,500 deep, inline": (
            _raw_token(b'{"x-ms-runtime":' + deep_runtime + b"}"),
            "azure-maa-jwt",
        ),
        "azure receipt_key_fp 1,500 deep, base64": (
            azure_with_runtime(deep_runtime),
            "azure-maa-jwt",
        ),
        "azure receipt_key_fp 100,000 deep, base64": (
            azure_with_runtime(b'{"receipt_key_fp":' + _nested_json(b'"x"', 100_000) + b"}"),
            "azure-maa-jwt",
        ),
        "azure runtime with a 5,000-digit integer": (
            azure_with_runtime(b'{"x":' + b"1" * 5_000 + b"}"),
            "azure-maa-jwt",
        ),
        "azure payload is a list": (_raw_token(b'["x"]'), "azure-maa-jwt"),
        "aws payload is a list holding the claims": (
            b64url_encode(cbor2.dumps([b"protected", {}, cbor2.dumps([aws_claims]), b"signature"])),
            "aws-nitro-cose",
        ),
        "aws third part is the claims, not bytes": (
            b64url_encode(cbor2.dumps([b"protected", {}, aws_claims, b"signature"])),
            "aws-nitro-cose",
        ),
        "aws three parts": (
            b64url_encode(cbor2.dumps([b"protected", {}, cbor2.dumps(aws_claims)])),
            "aws-nitro-cose",
        ),
        "aws document cut short": (
            b64url_encode(
                cbor2.dumps([b"protected", {}, cbor2.dumps(aws_claims), b"signature"])[:-1]
            ),
            "aws-nitro-cose",
        ),
        "aws arrays 100,000 deep": (
            b64url_encode(b"\x81" * 100_000 + b"\x00"),
            "aws-nitro-cose",
        ),
    }
    for name, (att, att_kind) in documents.items():
        record = ReceiptKey(
            kid=kid,
            jwk=jwk,
            att=att,
            att_kind=att_kind,
            plane="api.example",
            first_seen="2026-08-26T00:00:00Z",
            last_seen="2026-08-26T00:00:00Z",
            verified=False,
        )
        outcome = "RecursionError"
        try:
            outcome = store.observe_receipt_key(record)
        except RecursionError:
            # Fail on the comparison below, in one line: pytest takes about
            # ten seconds to render a RecursionError whose frames hold deeply
            # nested lists.
            pass
        assert outcome == "invalid", name
        assert store.list_receipt_keys(kid=kid) == [], name

    good = ReceiptKey(
        kid=kid,
        jwk=jwk,
        att=_gcp_att(jwk, "after-the-unreadable-ones"),
        att_kind="gcp-cs-jwt",
        plane="api.example",
        first_seen="2026-08-26T00:01:00Z",
        last_seen="2026-08-26T00:01:00Z",
        verified=True,
    )
    assert store.observe_receipt_key(good) == "appended"
    assert [row.att for row in store.list_receipt_keys(kid=kid)] == [good.att]
