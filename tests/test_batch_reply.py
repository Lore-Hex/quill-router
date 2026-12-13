"""Synthetic cross-language vectors over the real read-only classification."""

from __future__ import annotations

import hashlib
import unittest
from dataclasses import replace
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests import test_batch_classification as cases
from trusted_router.detached_jws import TrustedKey, b64encode, canonical, verify
from trusted_router.gateway_boot import GATEWAY_BOOT_KIND, boot_auth_digest
from trusted_router.receipt_keys import receipt_kid
from trusted_router.services.batch_classification import PATH, Classification, Query
from trusted_router.services.batch_reply import PURPOSE, ReplyIssuer, signed_classification
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_codec import json_body


def _issuer(public: bytes) -> ReplyIssuer:
    return ReplyIssuer(public, b64encode(hashlib.sha256(public).digest()), PURPOSE, 5, 20)


class TestBatchReply(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = f = cases.TestClassification()
        f.setUp()
        f.signer = Ed25519PrivateKey.from_private_bytes(bytes([1]) * 32)
        boot = f.signer.public_key().public_bytes_raw()
        jwk = {"kty": "OKP", "crv": "Ed25519", "x": b64encode(boot)}
        f.db.rows.pop(f.address)
        f.boot = replace(f.boot, jwk=jwk, kid=receipt_kid(jwk))
        f.pin = replace(f.pin, kid=f.boot.kid)
        f.db.rows[GATEWAY_BOOT_KIND, f.boot.kid] = json_body(f.boot)
        self.signer = Ed25519PrivateKey.from_private_bytes(bytes([2]) * 32)
        self.issuer = _issuer(self.signer.public_key().public_bytes_raw())
        self.auth = f.sign(cases._QUERY.encode())
        self.field = f"kid={self.auth.kid},sig={self.auth.signature}"
        self.inputs: list[bytes] = []

    def sign(self, material: bytes) -> bytes:
        self.inputs.append(material)
        return self.signer.sign(material)

    def reply(self, query: Query = cases._QUERY, **updates: Any) -> tuple[bytes, str]:
        f = self.fixture
        body = query.encode()
        auth = f.sign(body)
        args = dict(
            runs=f.api, authenticate_service=lambda: True, method="POST", path=PATH, body=body,
            boot_headers=(f"kid={auth.kid},sig={auth.signature}",), pins=(f.pin,),
            accepted_images=frozenset({cases._IMAGE}), issuer=self.issuer,
            sign=self.sign, clock=lambda: f.now,
        )
        return signed_classification(**(args | updates))

    def test_exchange(self) -> None:
        # Pinned also in Go. Each digest covers the exact query, boot header,
        # response and compact proof, separated by one zero byte.
        for ordinary, want_create, want_resume in (
            (False, "814f481e47b8492ed516e1af74ca36baed0902c025c9b539b587580088dacb1b", "f2f37b028d3d9b93faeaaee0590f3638ac27061fe8aae349234c1f1570d34dc3"),
            (True, "7784884895575f156502c29e1380c5176195af9568340d3e921463afb9c56eb1", "befa3981394e17f3800510c720ea40263dd507355ca4b4d98be732cc0de8e22b"),
        ):
            if ordinary:
                self.fixture.ordinary()
            previous = None
            before = self.fixture.db.rows.copy()
            for query, want in (
                (cases._QUERY, want_create),
                (replace(cases._QUERY, operation="resume", nonce="d" * 32), want_resume),
            ):
                body, proof = self.reply(query)
                pin = self.issuer
                trusted = TrustedKey(pin.kid, PURPOSE, b64encode(pin.public))
                _, _, payload = verify(proof, (trusted,), PURPOSE + "+jws", PURPOSE)
                auth = self.fixture.sign(query.encode())
                self.assertEqual(payload, canonical({
                    "boot_kid": auth.kid,
                    "request_sha256": boot_auth_digest("POST", PATH, query.encode()).hex(),
                    "response_sha256": hashlib.sha256(body).hexdigest(),
                }))
                result = Classification.from_authenticated(body, query, 10, previous=previous)
                self.assertEqual(result.kind, "ordinary" if ordinary else "restricted")
                self.assertEqual(result.binding, None if ordinary else cases._BINDING)
                previous = result
                field = f"kid={auth.kid},sig={auth.signature}".encode()
                wire = b"\x00".join((query.encode(), field, body, proof.encode()))
                self.assertEqual(hashlib.sha256(wire).hexdigest(), want)
                self.assertEqual(before, self.fixture.db.rows)
        self.assertEqual(len(self.inputs), 4)

    def test_issuer(self) -> None:
        for public in (b"", bytes(32), bytes([1]) + bytes(31)):
            with self.subTest(length=len(public)), self.assertRaises(RunRefused):
                _issuer(public)
        for name, value in (
            ("kid", self.auth.kid), ("purpose", "other"), ("valid_from", True),
            ("valid_from", 0), ("valid_from", 20), ("valid_until", 21.0),
            ("valid_until", 253_402_300_800),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(RunRefused):
                replace(self.issuer, **{name: value})

    def test_header(self) -> None:
        reverse = f"sig={self.auth.signature},kid={self.auth.kid}"
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        variant = self.field[:-1] + alphabet[alphabet.index(self.field[-1]) + 1]
        for headers in (
            (), (self.field, self.field), (reverse,), (self.field + " ",),
            (self.field.replace(",sig=", ",SIG="),), (variant,), [self.field],
        ):
            with self.subTest(size=len(headers)), self.assertRaises(RunRefused):
                self.reply(boot_headers=headers)
        self.assertEqual(self.inputs, [])

    def test_no_signing(self) -> None:
        same = _issuer(self.fixture.signer.public_key().public_bytes_raw())
        for name, value in (
            ("issuer", same), ("issuer", replace(self.issuer, valid_from=11)),
            ("issuer", replace(self.issuer, valid_until=14)),
            ("authenticate_service", lambda: False), ("method", "post"), ("path", PATH + "/"),
            ("pins", ()), ("accepted_images", frozenset()), ("clock", lambda: 15),
            ("body", replace(cases._QUERY, nonce="d" * 32).encode()),
        ):
            with self.subTest(name=name), self.assertRaises(RunRefused):
                self.reply(**{name: value})
        self.fixture.db.rows.pop(cases._ROLE)
        with self.assertRaises(RunRefused):
            self.reply()
        self.assertEqual(self.inputs, [])

    def test_uncertain_response(self) -> None:
        def failed(_: bytes) -> bytes:
            raise RuntimeError("fixture detail")

        for name, value in (
            ("sign", failed), ("sign", self.fixture.signer.sign),
            ("sign", lambda _: b""), ("sign", lambda data: bytearray(self.signer.sign(data))),
            ("clock", iter((10, 9)).__next__), ("clock", iter((10, 15)).__next__),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(RunRefused, "^batch classification unavailable$"):
                self.reply(**{name: value})

    def test_boundary(self) -> None:
        self.reply(issuer=replace(self.issuer, valid_from=10, valid_until=15))
        self.assertEqual(len(self.inputs), 1)
