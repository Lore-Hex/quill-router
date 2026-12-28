"""Offline tests for authenticated, read-only signed batch admission recovery."""

from __future__ import annotations

import hashlib
import json
import unittest
from dataclasses import asdict, replace
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests import test_batch_dispatch as cases
from tests.test_storage_batch_runs import (
    _BINDING,
    _BOOT,
    _MANAGED,
    _OTHER,
    _OWNER,
    _POOL,
    _job,
    _slot,
)
from trusted_router.detached_jws import JWSError, TrustedKey, b64encode, verify
from trusted_router.gateway_boot import GATEWAY_BOOT_KIND, boot_auth_digest
from trusted_router.receipt_keys import (
    GCP_ATTESTATION_KIND,
    b64url_decode,
    b64url_encode,
    receipt_kid,
)
from trusted_router.services.batch_classification import Classification, Pin, Query
from trusted_router.services.batch_recovery import (
    PATH,
    PROOF_HEADER,
    PURPOSE,
    RecoveryQuery,
    RecoveryReply,
    signed_identity,
    signed_recovery,
)
from trusted_router.services.batch_reply import ReplyIssuer, signed_classification
from trusted_router.services.batch_runs import Job, RunRefused
from trusted_router.storage_batch_runs import BatchRuns, Shape, Slot
from trusted_router.storage_codec import json_body
from trusted_router.storage_models import GatewayBoot

_DIGEST = "1" * 64
_OTHER_DIGEST = "2" * 64


def _managed_size(shape: Shape, quantity: int) -> int:
    header: dict[str, Any] = {
        "endpoint": "/v1/chat/completions",
        "requests": [],
        "model": "trustedrouter/stand-in-chat",
    }
    item = {
        "custom_id": f"trload-{shape.job}-0",
        "body": {"messages": [{"role": "user", "content": ""}], "max_tokens": shape.max_tokens},
    }
    size = len(json_body(header)) + quantity - 1
    size += quantity * (len(json_body(item)) + shape.text_bytes)
    size += sum(max(0, quantity - n) for n in (10, 100, 1000, 10000))
    return size


class TestBatchRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.case = cases.TestBatchDispatch("setUp")
        self.case.setUp()
        public = self.case.issuer_signer.public_key().public_bytes_raw()
        kid = b64encode(hashlib.sha256(public).digest())
        self.issuer = ReplyIssuer(public, kid, PURPOSE, 10, 45)

    def query(self, **changes: Any) -> RecoveryQuery:
        base = RecoveryQuery(
            api_key_lookup_hash=_OWNER,
            batch_id=self.case.job.batch_id,
            boot_id=_BOOT,
            expires_at=16,
            nonce="3" * 32,
            operation="recover",
            run_generation=_BINDING.generation,
            v=1,
        )
        return replace(base, **changes) if changes else base

    def boot_header(
        self,
        body: bytes,
        *,
        method: str = "POST",
        path: str = PATH,
        signer: Ed25519PrivateKey | None = None,
        kid: str | None = None,
    ) -> str:
        return self.case.boot_header(body, method=method, path=path, signer=signer, kid=kid)

    def recover(
        self,
        query: RecoveryQuery | None = None,
        *,
        body: bytes | None = None,
        **changes: Any,
    ) -> tuple[bytes, str]:
        raw = (query or self.query()).encode() if body is None else body
        args: dict[str, Any] = {
            "runs": self.case.fixture.api,
            "authenticate_service": lambda: True,
            "method": "POST",
            "path": PATH,
            "body": raw,
            "boot_headers": (self.boot_header(raw),),
            "pins": (self.case.fixture.pin,),
            "accepted_images": frozenset({self.case.fixture.boot.image_digest}),
            "issuer": self.issuer,
            "sign": self.case.issuer_signer.sign,
            "clock": lambda: self.case.fixture.now,
        }
        return signed_recovery(**(args | changes))

    def verify_proof(
        self,
        body: bytes,
        reply: bytes,
        proof: str,
        *,
        expected_digest: str = _DIGEST,
        boot_kid: str | None = None,
    ) -> None:
        self.assertEqual(PATH, "/internal/gateway/batch-classification")
        self.assertEqual(PROOF_HEADER, "X-TR-Batch-Classification-Proof")
        self.assertEqual(PURPOSE, "tr-batch-classification-reply-v1")
        expected_reply = f'{{"record_digest":"{expected_digest}","v":1}}'.encode("ascii")
        self.assertEqual(reply, expected_reply)
        self.assertEqual(RecoveryReply.parse(reply), RecoveryReply(expected_digest, 1))

        trusted = TrustedKey(self.issuer.kid, PURPOSE, b64encode(self.issuer.public))
        verify(proof, (trusted,), f"{PURPOSE}+jws", PURPOSE)
        other_pub = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        wrong = TrustedKey(self.issuer.kid, PURPOSE, b64encode(other_pub))
        with self.assertRaises(JWSError):
            verify(proof, (wrong,), f"{PURPOSE}+jws", PURPOSE)

        parts = proof.split(".")
        self.assertEqual(len(parts), 3)
        head_b64, payload_b64, sig_b64 = parts
        head_raw = b64url_decode(head_b64)
        payload_raw = b64url_decode(payload_b64)
        sig_raw = b64url_decode(sig_b64)
        self.assertEqual(len(sig_raw), 64)
        self.assertEqual(head_b64, b64encode(head_raw))
        self.assertEqual(payload_b64, b64encode(payload_raw))
        self.assertEqual(sig_b64, b64encode(sig_raw))
        self.case.issuer_signer.public_key().verify(
            sig_raw, f"{head_b64}.{payload_b64}".encode("ascii")
        )

        expected_head = {"alg": "EdDSA", "kid": self.issuer.kid, "typ": f"{PURPOSE}+jws"}
        expected_payload = {
            "boot_kid": boot_kid or self.case.fixture.boot.kid,
            "request_sha256": boot_auth_digest("POST", PATH, body).hex(),
            "response_sha256": hashlib.sha256(reply).hexdigest(),
        }
        self.assertEqual(json.loads(head_raw.decode("ascii")), expected_head)
        self.assertEqual(
            head_raw,
            json.dumps(expected_head, separators=(",", ":"), sort_keys=True).encode("ascii"),
        )
        self.assertEqual(json.loads(payload_raw.decode("ascii")), expected_payload)
        self.assertEqual(
            payload_raw,
            json.dumps(expected_payload, separators=(",", ":"), sort_keys=True).encode("ascii"),
        )

    def test_signed_recovery_proof_and_wire_isolation(self) -> None:
        before = self.case.fixture.db.rows.copy()
        q = self.query()
        body = q.encode()
        reply, proof = self.recover(q)
        self.verify_proof(body, reply, proof)
        self.assertEqual(self.case.fixture.db.rows, before)

        # Dedicated query and reply shapes never parse as create or resume.
        create_query = Query(_OWNER, _BOOT, 16, "7" * 32, "create", 1)
        resume_query = Query(_OWNER, _BOOT, 16, "8" * 32, "resume", 1)
        with self.assertRaises(RunRefused):
            Query.parse(body)
        with self.assertRaises(RunRefused):
            signed_classification(
                runs=self.case.fixture.api,
                authenticate_service=lambda: True,
                method="POST",
                path=PATH,
                body=body,
                boot_headers=(self.boot_header(body),),
                pins=(self.case.fixture.pin,),
                accepted_images=frozenset({self.case.fixture.boot.image_digest}),
                issuer=self.issuer,
                sign=self.case.issuer_signer.sign,
                clock=lambda: self.case.fixture.now,
            )
        for cls_query in (create_query, resume_query):
            raw_cls = cls_query.encode()
            with self.assertRaises(RunRefused):
                RecoveryQuery.parse(raw_cls)
            with self.assertRaises(RunRefused):
                self.recover(body=raw_cls)
            with self.assertRaises(RunRefused):
                Classification.from_authenticated(reply, cls_query, self.case.fixture.now)

        resume_body = resume_query.encode()
        cls_reply, _ = signed_classification(
            runs=self.case.fixture.api,
            authenticate_service=lambda: True,
            method="POST",
            path=PATH,
            body=resume_body,
            boot_headers=(self.boot_header(resume_body),),
            pins=(self.case.fixture.pin,),
            accepted_images=frozenset({self.case.fixture.boot.image_digest}),
            issuer=self.issuer,
            sign=self.case.issuer_signer.sign,
            clock=lambda: self.case.fixture.now,
        )
        with self.assertRaises(RunRefused):
            RecoveryReply.parse(cls_reply)

        # Recovery works for a pinned verified boot without a dispatch permission and writes nothing.
        other_signer = Ed25519PrivateKey.generate()
        other_jwk = {
            "kty": "OKP",
            "crv": "Ed25519",
            "x": b64url_encode(other_signer.public_key().public_bytes_raw()),
        }
        other_boot = GatewayBoot(
            receipt_kid(other_jwk),
            other_jwk,
            False,
            True,
            self.case.fixture.boot.image_digest,
            GCP_ATTESTATION_KIND,
            "",
        )
        other_pin = Pin(_OTHER, other_boot.kid, other_boot.image_digest, 45)
        self.case.fixture.db.rows[(GATEWAY_BOOT_KIND, other_boot.kid)] = json_body(other_boot)
        after_boot = self.case.fixture.db.rows.copy()
        other_q = self.query(boot_id=_OTHER, nonce="9" * 32)
        other_body = other_q.encode()
        fresh = BatchRuns(
            self.case.fixture.db,
            _BINDING.workspace_id,
            _OWNER,
            lambda tx: self.case.fixture.now,
        )
        other_reply, other_proof = self.recover(
            other_q,
            runs=fresh,
            boot_headers=(self.boot_header(other_body, signer=other_signer, kid=other_boot.kid),),
            pins=(self.case.fixture.pin, other_pin),
        )
        self.verify_proof(other_body, other_reply, other_proof, boot_kid=other_boot.kid)
        self.assertEqual(self.case.fixture.db.rows, after_boot)

    def test_identity_operation_selects_one_authenticated_exchange(self) -> None:
        before = self.case.fixture.db.rows.copy()
        operations = (self.query(), Query(_OWNER, _BOOT, 16, "a" * 32, "resume", 1))
        for message in operations:
            data = message.encode()
            args = {
                "runs": self.case.fixture.api,
                "authenticate_service": lambda: True,
                "method": "POST",
                "path": PATH,
                "body": data,
                "boot_headers": (self.boot_header(data),),
                "pins": (self.case.fixture.pin,),
                "accepted_images": frozenset({self.case.fixture.boot.image_digest}),
                "issuer": self.issuer,
                "sign": self.case.issuer_signer.sign,
                "clock": lambda: self.case.fixture.now,
            }
            expected = signed_recovery if isinstance(message, RecoveryQuery) else signed_classification
            self.assertEqual(signed_identity(**args), expected(**args))
            with self.assertRaises(RunRefused):
                signed_identity(**(args | {"authenticate_service": lambda: False}))
            with self.assertRaises(RunRefused):
                signed_identity(**(args | {"body": data.replace(b'"operation"', b'"other"')}))
        self.assertEqual(self.case.fixture.db.rows, before)

    def test_signing_clock_cannot_precede_final_store_sample(self) -> None:
        self.case.fixture.now = 11
        signed = []
        with self.assertRaises(RunRefused):
            self.recover(clock=lambda: 10, sign=lambda data: signed.append(data))
        self.assertEqual(signed, [])

    def test_altered_fields_and_strict_body(self) -> None:
        base = self.query()
        body = base.encode()
        fields = asdict(base)
        before = self.case.fixture.db.rows.copy()
        unsorted = json.dumps(
            {"v": 1} | {k: v for k, v in fields.items() if k != "v"},
            separators=(",", ":"),
        ).encode("ascii")

        for bad in (
            b"",
            b"{}",
            body + b" ",
            unsorted,
            body[:-1] + b',"v":1}',
            body.replace(b'"v"', b'"V"'),
            body.replace(b'"batch_', b'"b\\u0061tch_'),
            b"[" * 1600,
            json_body(fields | {"extra": 1}).encode("ascii"),
            json_body({k: v for k, v in fields.items() if k != "nonce"}).encode("ascii"),
            json_body({k: v for k, v in fields.items() if k != "batch_id"}).encode("ascii"),
            json_body({k: v for k, v in fields.items() if k != "run_generation"}).encode("ascii"),
        ):
            with self.subTest(size=len(bad)), self.assertRaises(RunRefused):
                self.recover(body=bad)

        for name, value in (
            ("v", 0),
            ("v", 2),
            ("v", True),
            ("operation", "create"),
            ("operation", "resume"),
            ("operation", "RECOVER"),
            ("operation", ""),
            ("api_key_lookup_hash", _OWNER.upper()),
            ("api_key_lookup_hash", "d" * 64),
            ("batch_id", "batch_" + "2" * 32),
            ("batch_id", "batch_pool_" + "1" * 32),
            ("batch_id", self.case.job.batch_id.upper()),
            ("boot_id", _BOOT.upper()),
            ("boot_id", _OTHER),
            ("expires_at", 10),
            ("expires_at", 41),
            ("expires_at", 16.0),
            ("expires_at", True),
            ("nonce", "g" * 32),
            ("nonce", "3" * 31),
            ("nonce", "A" * 32),
            ("run_generation", 0),
            ("run_generation", _BINDING.generation + 1),
            ("run_generation", True),
            ("run_generation", 1 << 64),
        ):
            raw = json_body(fields | {name: value}).encode("ascii")
            with self.subTest(name=name, value=value), self.assertRaises(RunRefused):
                self.recover(body=raw)

        for bad_reply in (
            b"{}",
            json_body({"record_digest": "0" * 64, "v": 1}).encode("ascii"),
            json_body({"record_digest": "A" * 64, "v": 1}).encode("ascii"),
            json_body({"record_digest": _DIGEST, "v": 2}).encode("ascii"),
            json_body({"record_digest": _DIGEST, "v": True}).encode("ascii"),
            json_body({"record_digest": _DIGEST}).encode("ascii"),
            json_body({"record_digest": _DIGEST, "v": 1, "extra": 1}).encode("ascii"),
        ):
            with self.subTest(reply=bad_reply), self.assertRaises(RunRefused):
                RecoveryReply.parse(bad_reply)

        self.assertEqual(self.case.fixture.db.rows, before)

    def test_caller_boot_pins_images_and_signer(self) -> None:
        body = self.query().encode()
        auth = self.case.fixture.sign(body, PATH)
        header = f"kid={auth.kid},sig={auth.signature}"
        other_key = Ed25519PrivateKey.generate()
        other_pub = other_key.public_key().public_bytes_raw()
        other_jwk = {"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(other_pub)}
        other_kid = receipt_kid(other_jwk)
        image = self.case.fixture.boot.image_digest
        other_image = "sha256:" + "9" * 64
        before = self.case.fixture.db.rows.copy()

        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        non_canonical_sig = auth.signature[:-1] + alphabet[alphabet.index(auth.signature[-1]) + 1]

        for changes in (
            {"authenticate_service": lambda: False},
            {"authenticate_service": lambda: 1},
            {"authenticate_service": lambda: None},
            {"method": "GET"},
            {"method": "post"},
            {"path": PATH + "/"},
            {"path": PATH + "?v=1"},
            {"path": "/internal/gateway/batch-dispatch"},
            {"boot_headers": ()},
            {"boot_headers": (header, header)},
            {"boot_headers": [header]},
            {"boot_headers": (123,)},
            {"boot_headers": (" " + header,)},
            {"boot_headers": (header + " ",)},
            {"boot_headers": (header[:-1],)},
            {"boot_headers": (f"sig={auth.signature},kid={auth.kid}",)},
            {"boot_headers": (f"kid={auth.kid},sig={non_canonical_sig}",)},
            {"boot_headers": (f"kid={auth.kid},sig={auth.signature}==",)},
            {"boot_headers": (self.boot_header(body, method="GET"),)},
            {"boot_headers": (self.boot_header(body, path=PATH + "/"),)},
            {"boot_headers": (self.boot_header(self.query(nonce="9" * 32).encode()),)},
            {"boot_headers": (self.boot_header(body, signer=other_key),)},
            {"boot_headers": (f"kid={auth.kid},sig={'A' * 86}",)},
            {"issuer": None},
            {"issuer": self.case.issuer},
            {"runs": None},
            {
                "runs": BatchRuns(
                    self.case.fixture.db, "other-workspace", _OWNER, lambda tx: self.case.fixture.now
                )
            },
            {
                "runs": BatchRuns(
                    self.case.fixture.db,
                    _BINDING.workspace_id,
                    "d" * 64,
                    lambda tx: self.case.fixture.now,
                )
            },
            {"pins": ()},
            {"pins": [self.case.fixture.pin]},
            {"pins": (replace(self.case.fixture.pin, boot_id=_OTHER),)},
            {"pins": (self.case.fixture.pin, replace(self.case.fixture.pin, kid=other_kid))},
            {"pins": (self.case.fixture.pin, replace(self.case.fixture.pin, boot_id=_OTHER))},
            {"pins": (self.case.fixture.pin, Pin(_OTHER, self.issuer.kid, image, 45))},
            {"pins": (replace(self.case.fixture.pin, valid_until=15),)},
            {"pins": (replace(self.case.fixture.pin, image_digest=other_image),)},
            {"accepted_images": frozenset()},
            {"accepted_images": {image}},
            {"accepted_images": frozenset({other_image})},
            {"sign": lambda data: b"short"},
            {"sign": lambda data: "not-bytes"},
            {"sign": other_key.sign},
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaises(RunRefused):
                self.recover(body=body, **changes)

        # Reply issuer must never reuse the boot signer's key material.
        boot_pub = self.case.fixture.signer.public_key().public_bytes_raw()
        same_key_issuer = ReplyIssuer(
            boot_pub,
            b64encode(hashlib.sha256(boot_pub).digest()),
            PURPOSE,
            10,
            45,
        )
        with self.assertRaises(RunRefused):
            self.recover(
                body=body,
                issuer=same_key_issuer,
                sign=self.case.fixture.signer.sign,
            )

        # Authoritative stored GatewayBoot checks.
        for patch in ({"verified": False}, {"verified": 1}, {"attestation_kind": "other"}):
            self.case.fixture.db.rows[self.case.fixture.address] = json_body(
                replace(self.case.fixture.boot, **patch)
            )
            with self.subTest(patch=patch), self.assertRaises(RunRefused):
                self.recover(body=body)

        self.case.fixture.db.rows[self.case.fixture.address] = json_body(
            replace(self.case.fixture.boot, image_digest=other_image)
        )
        with self.assertRaises(RunRefused):
            self.recover(
                body=body,
                accepted_images=frozenset({image, other_image}),
            )

        self.case.fixture.db.rows[self.case.fixture.address] = json_body(
            replace(self.case.fixture.boot, jwk=other_jwk)
        )
        with self.assertRaises(RunRefused):
            self.recover(
                body=body,
                boot_headers=(
                    self.boot_header(body, signer=other_key, kid=self.case.fixture.boot.kid),
                ),
            )

        del self.case.fixture.db.rows[self.case.fixture.address]
        with self.assertRaises(RunRefused):
            self.recover(body=body)

        self.case.fixture.db.rows = before

    def test_active_stopped_closed_and_quantity_limits(self) -> None:
        # Active pinned managed job succeeds with no writes.
        before = self.case.fixture.db.rows.copy()
        reply, proof = self.recover()
        self.verify_proof(self.query().encode(), reply, proof)
        self.assertEqual(self.case.fixture.db.rows, before)

        # Quantity bounds 1..60: 60 succeeds, 61 is refused.
        scope = hashlib.sha256(json_body(_BINDING).encode()).hexdigest()
        for key in (("batch_run_owner", _OWNER), ("batch_run", scope)):
            row = json.loads(self.case.fixture.db.rows[key])
            limits = row["value"]["limits"]
            limits["max_accepted_items"] = max(limits["max_accepted_items"], 200)
            limits["max_outstanding_jobs"] = max(limits["max_outstanding_jobs"], 10)
            limits["max_outstanding_bytes"] = max(limits["max_outstanding_bytes"], 1 << 24)
            self.case.fixture.db.rows[key] = json_body(row)

        shape60 = replace(_MANAGED, job="s60", text_bytes=max(_MANAGED.text_bytes, 128))
        job60 = Job(_BINDING, "batch_" + "6" * 32, "managed", 60, _managed_size(shape60, 60))
        self.case.fixture.db.seed(_slot(shape60), Slot(_BINDING, "managed", 60, shape60, None))
        self.case.fixture.api.reserve_pinned(job60, shape60, record_digest=_OTHER_DIGEST)

        shape61 = replace(_MANAGED, job="s61", text_bytes=max(_MANAGED.text_bytes, 128))
        job61 = Job(_BINDING, "batch_" + "7" * 32, "managed", 61, _managed_size(shape61, 61))
        self.case.fixture.db.seed(_slot(shape61), Slot(_BINDING, "managed", 61, shape61, None))
        self.case.fixture.api.reserve_pinned(job61, shape61, record_digest=_OTHER_DIGEST)

        snapshot = self.case.fixture.db.rows.copy()
        q60 = self.query(batch_id=job60.batch_id, nonce="4" * 32)
        reply60, proof60 = self.recover(q60)
        self.verify_proof(q60.encode(), reply60, proof60, expected_digest=_OTHER_DIGEST)
        with self.assertRaises(RunRefused):
            self.recover(self.query(batch_id=job61.batch_id, nonce="5" * 32))
        pool_job = _job(_POOL, "pool", 11)
        with self.assertRaises(RunRefused):
            self.recover(
                body=json_body(asdict(self.query()) | {"batch_id": pool_job.batch_id}).encode("ascii")
            )
        self.assertEqual(self.case.fixture.db.rows, snapshot)

        # Conflicted retry refreshes state without writing anything.
        shape2 = replace(_MANAGED, job="s2")
        job2 = _job(shape2, suffix="2")
        self.case.fixture.db.seed(
            _slot(shape2),
            Slot(_BINDING, job2.kind, job2.quantity, shape2, None),
        )
        self.case.fixture.db.interleave = lambda: self.case.fixture.api.reserve_pinned(
            job2, shape2, record_digest=_OTHER_DIGEST
        )
        reply_retry, proof_retry = self.recover()
        self.verify_proof(self.query().encode(), reply_retry, proof_retry)
        self.assertEqual(self.case.fixture.db.conflicts, 1)

        # Inactive workspace role is refused.
        role_key = ("batch_run_workspace", _BINDING.workspace_id)
        role_raw = self.case.fixture.db.rows[role_key]
        inactive_role = json.loads(role_raw)
        inactive_role["value"]["active"] = False
        self.case.fixture.db.rows[role_key] = json_body(inactive_role)
        with self.assertRaises(RunRefused):
            self.recover()
        self.case.fixture.db.rows[role_key] = role_raw

        # Closed reservation is refused while open reservations remain recoverable.
        self.case.fixture.api.close(job60, shape60, record_completion=lambda tx: True)
        after_close = self.case.fixture.db.rows.copy()
        with self.assertRaises(RunRefused):
            self.recover(q60)
        self.assertEqual(self.case.fixture.db.rows, after_close)
        reply_open, proof_open = self.recover()
        self.verify_proof(self.query().encode(), reply_open, proof_open)

        # Conflicted retry observing a halted run refuses, and stopped run stays refused.
        self.case.fixture.db.interleave = lambda: self.case.fixture.api.halt(_BINDING)
        with self.assertRaises(RunRefused):
            self.recover()
        self.assertEqual(self.case.fixture.db.conflicts, 2)
        self.case.fixture.db.interleave = None

        after_halt = self.case.fixture.db.rows.copy()
        with self.assertRaises(RunRefused):
            self.recover()
        self.assertEqual(self.case.fixture.db.rows, after_halt)

    def test_wrong_pin_version(self) -> None:
        # Unpinned v1 managed reservation is refused.
        unpinned_shape = replace(_MANAGED, job="s2")
        unpinned_job = _job(unpinned_shape, suffix="2")
        self.case.fixture.db.seed(
            _slot(unpinned_shape),
            Slot(_BINDING, unpinned_job.kind, unpinned_job.quantity, unpinned_shape, None),
        )
        self.case.fixture.api.reserve(unpinned_job, unpinned_shape)
        before = self.case.fixture.db.rows.copy()
        with self.assertRaises(RunRefused):
            self.recover(self.query(batch_id=unpinned_job.batch_id))
        self.assertEqual(self.case.fixture.db.rows, before)

        # Stored admission rows with wrong version or broken v2 pin are refused without writes.
        adm_key = ("batch_run_admission", f"{_OWNER}:{self.case.job.batch_id}")
        saved_raw = self.case.fixture.db.rows[adm_key]
        saved_obj = json.loads(saved_raw)
        v1_value = {k: v for k, v in saved_obj["value"].items() if k != "record_digest"}

        for bad_row in (
            {"v": 0, "value": saved_obj["value"]},
            {"v": 1, "value": v1_value},
            {"v": 3, "value": saved_obj["value"]},
            {"v": "2", "value": saved_obj["value"]},
            {"v": 2, "value": v1_value},
            {"v": 2, "value": saved_obj["value"] | {"record_digest": "0" * 64}},
        ):
            self.case.fixture.db.rows[adm_key] = json_body(bad_row)
            snapshot = self.case.fixture.db.rows.copy()
            with self.subTest(v=bad_row["v"]), self.assertRaises(RunRefused):
                self.recover()
            self.assertEqual(self.case.fixture.db.rows, snapshot)

        self.case.fixture.db.rows[adm_key] = saved_raw

    def test_replayed_signature(self) -> None:
        before = self.case.fixture.db.rows.copy()
        q1 = self.query(nonce="3" * 32)
        body1 = q1.encode()
        hdr1 = self.boot_header(body1)
        reply1, proof1 = self.recover(q1)
        self.verify_proof(body1, reply1, proof1)

        # Replaying a valid boot signature against altered requests or verbs is refused.
        for bad_call in (
            {"body": self.query(nonce="9" * 32).encode(), "boot_headers": (hdr1,)},
            {"body": self.query(expires_at=17).encode(), "boot_headers": (hdr1,)},
            {"body": self.query(batch_id="batch_" + "2" * 32).encode(), "boot_headers": (hdr1,)},
            {"body": body1, "method": "GET", "boot_headers": (hdr1,)},
            {"body": body1, "path": PATH + "/", "boot_headers": (hdr1,)},
        ):
            with self.subTest(keys=tuple(bad_call)), self.assertRaises(RunRefused):
                self.recover(**bad_call)

        # Replaying a signed resume classification header/request against recovery is refused.
        resume_body = Query(_OWNER, _BOOT, 16, "8" * 32, "resume", 1).encode()
        resume_hdr = self.boot_header(resume_body)
        with self.assertRaises(RunRefused):
            self.recover(body=body1, boot_headers=(resume_hdr,))
        with self.assertRaises(RunRefused):
            self.recover(body=resume_body, boot_headers=(resume_hdr,))

        # Replaying the exact signed recovery request after expiry is refused.
        self.case.fixture.now = q1.expires_at
        with self.assertRaises(RunRefused):
            self.recover(body=body1, boot_headers=(hdr1,))
        self.case.fixture.now = 10

        # Proof digest claims bind the exact request and reply and cannot verify another pair.
        payload = json.loads(b64url_decode(proof1.split(".")[1]).decode("ascii"))
        self.assertNotEqual(
            payload["request_sha256"],
            boot_auth_digest("POST", PATH, self.query(nonce="9" * 32).encode()).hex(),
        )
        self.assertNotEqual(
            payload["response_sha256"],
            hashlib.sha256(RecoveryReply(_OTHER_DIGEST, 1).encode()).hexdigest(),
        )
        self.assertEqual(self.case.fixture.db.rows, before)

    def test_expiry_clock_and_no_writes(self) -> None:
        before = self.case.fixture.db.rows.copy()
        signed = 0

        def tracked_sign(material: bytes) -> bytes:
            nonlocal signed
            signed += 1
            return self.case.issuer_signer.sign(material)

        # Expired, invalid, and out-of-interval clocks refuse before signing.
        for changes in (
            {"clock": lambda: 16},
            {"clock": lambda: 17},
            {"clock": lambda: 0},
            {"clock": lambda: True},
            {"clock": lambda: None},
            {"issuer": replace(self.issuer, valid_from=11)},
            {"issuer": replace(self.issuer, valid_until=15)},
        ):
            with self.subTest(changes=tuple(changes)), self.assertRaises(RunRefused):
                self.recover(sign=tracked_sign, **changes)

        # Store clock expiry, regression, and invalid values refuse before signing.
        for store_clock in (
            iter((10, 16)),
            iter((12, 11)),
            iter((0,)),
            iter((True,)),
        ):
            runs = BatchRuns(
                self.case.fixture.db,
                _BINDING.workspace_id,
                _OWNER,
                lambda tx, it=store_clock: next(it),
            )
            with self.assertRaises(RunRefused):
                self.recover(runs=runs, sign=tracked_sign)
        self.assertEqual(signed, 0)

        # Regressed signing clock refuses after signing without returning a proof.
        regressed_clock = iter((12, 11))
        with self.assertRaises(RunRefused):
            self.recover(clock=lambda: next(regressed_clock))

        # Late sign crossing query expiry refuses without returning a proof.
        clock_now = 10

        def slow_sign(material: bytes) -> bytes:
            nonlocal clock_now
            clock_now = 16
            return self.case.issuer_signer.sign(material)

        with self.assertRaises(RunRefused):
            self.recover(sign=slow_sign, clock=lambda: clock_now)

        # Advancing clock within bounds succeeds.
        advancing = iter((10, 15))
        q = self.query()
        reply, proof = self.recover(q, clock=lambda: next(advancing))
        self.verify_proof(q.encode(), reply, proof)

        # Work deadline boundary: succeeds at work_deadline, refuses beyond it.
        deadline = _BINDING.work_deadline
        valid_until = max(self.case.fixture.pin.valid_until, deadline + 5)
        extended_pin = replace(self.case.fixture.pin, valid_until=valid_until)
        extended_issuer = replace(self.issuer, valid_until=valid_until)
        self.case.fixture.now = deadline - 1
        at_deadline = self.query(expires_at=deadline, nonce="a" * 32)
        reply_dl, proof_dl = self.recover(
            at_deadline,
            pins=(extended_pin,),
            issuer=extended_issuer,
            clock=lambda: deadline - 1,
        )
        self.verify_proof(at_deadline.encode(), reply_dl, proof_dl)

        past_deadline = self.query(expires_at=deadline + 1, nonce="b" * 32)
        with self.assertRaises(RunRefused):
            self.recover(
                past_deadline,
                pins=(extended_pin,),
                issuer=extended_issuer,
                clock=lambda: deadline - 1,
            )
        self.case.fixture.now = 10
        self.assertEqual(self.case.fixture.db.rows, before)


if __name__ == "__main__":
    unittest.main()
