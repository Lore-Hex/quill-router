"""Offline tests for authenticated, atomic signed batch item dispatch."""

from __future__ import annotations

import hashlib
import json
import unittest
from dataclasses import asdict, replace
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from google.cloud.spanner_v1 import param_types as pt

from tests import test_batch_classification as classifications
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
from trusted_router.services.batch_classification import Pin
from trusted_router.services.batch_dispatch import (
    PATH,
    PROOF_HEADER,
    PURPOSE,
    REPLY_BODY,
    DispatchIssuer,
    DispatchQuery,
    signed_dispatch,
)
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_batch_runs import BatchRuns, Slot
from trusted_router.storage_codec import json_body
from trusted_router.storage_models import GatewayBoot

_DIGEST = "1" * 64
_OTHER_DIGEST = "2" * 64


class TestBatchDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = classifications.TestClassification("setUp")
        self.fixture.setUp()
        self.job = _job()
        self.fixture.db.seed(
            _slot(_MANAGED),
            Slot(_BINDING, self.job.kind, self.job.quantity, _MANAGED, None),
        )
        self.fixture.api.reserve_pinned(self.job, _MANAGED, record_digest=_DIGEST)
        self.fixture.api.issue(_BINDING, _BOOT, 1, 18)
        self.issuer_signer = Ed25519PrivateKey.generate()
        public = self.issuer_signer.public_key().public_bytes_raw()
        kid = b64encode(hashlib.sha256(public).digest())
        self.issuer = DispatchIssuer(public, kid, PURPOSE, 10, 45)
        self.consumed: list[DispatchQuery] = []

    def consume_key(self, index: int) -> tuple[str, str]:
        return "dispatch_consumed", f"{self.job.batch_id}:{index}"

    def consume(self, tx: Any, query: DispatchQuery) -> bool:
        self.consumed.append(query)
        tx.writes[self.consume_key(query.index)] = query.nonce
        return True

    def query(self, **changes: Any) -> DispatchQuery:
        base = DispatchQuery(
            api_key_lookup_hash=_OWNER,
            batch_id=self.job.batch_id,
            boot_id=_BOOT,
            claim_generation=1,
            expires_at=16,
            index=0,
            nonce="3" * 32,
            permit_sha256="4" * 64,
            record_digest=_DIGEST,
            request_sha256="5" * 64,
            run_generation=_BINDING.generation,
            sequence=1,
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
        if signer is None and kid is None and method == "POST":
            auth = self.fixture.sign(body, path)
            return f"kid={auth.kid},sig={auth.signature}"
        sig = (signer or self.fixture.signer).sign(boot_auth_digest(method, path, body))
        return f"kid={kid or self.fixture.boot.kid},sig={b64url_encode(sig)}"

    def dispatch(
        self,
        query: DispatchQuery | None = None,
        *,
        body: bytes | None = None,
        **changes: Any,
    ) -> tuple[bytes, str]:
        raw = (query or self.query()).encode() if body is None else body
        args: dict[str, Any] = {
            "runs": self.fixture.api,
            "pt": pt,
            "authenticate_service": lambda: True,
            "method": "POST",
            "path": PATH,
            "body": raw,
            "boot_headers": (self.boot_header(raw),),
            "pins": (self.fixture.pin,),
            "accepted_images": frozenset({self.fixture.boot.image_digest}),
            "job": self.job,
            "shape": _MANAGED,
            "consume": self.consume,
            "issuer": self.issuer,
            "sign": self.issuer_signer.sign,
            "clock": lambda: self.fixture.now,
        }
        return signed_dispatch(**(args | changes))

    def verify_proof(self, body: bytes, reply: bytes, proof: str) -> None:
        self.assertEqual(PROOF_HEADER, "X-TR-Batch-Dispatch-Proof")
        self.assertEqual(reply, REPLY_BODY)
        self.assertEqual(reply, b'{"consumed":true,"v":1}')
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
        self.issuer_signer.public_key().verify(
            sig_raw, f"{head_b64}.{payload_b64}".encode("ascii")
        )

        expected_head = {"alg": "EdDSA", "kid": self.issuer.kid, "typ": f"{PURPOSE}+jws"}
        expected_payload = {
            "boot_kid": self.fixture.boot.kid,
            "request_sha256": boot_auth_digest("POST", PATH, body).hex(),
            "response_sha256": hashlib.sha256(REPLY_BODY).hexdigest(),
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

    def test_signed_dispatch_and_proof_claims(self) -> None:
        first = self.query(index=0)
        reply, proof = self.dispatch(first)
        self.verify_proof(first.encode(), reply, proof)
        self.assertEqual(self.consumed, [first])
        self.assertEqual(self.fixture.db.rows[self.consume_key(0)], first.nonce)

        second = self.query(index=1, nonce="6" * 32)
        reply2, proof2 = self.dispatch(second)
        self.verify_proof(second.encode(), reply2, proof2)
        self.assertEqual(self.consumed, [first, second])
        self.assertEqual(self.fixture.db.rows[self.consume_key(1)], second.nonce)

        for bad_issuer in (
            (bytes(32), b64encode(hashlib.sha256(bytes(32)).digest()), PURPOSE, 10, 45),
            (
                b"\x01" + bytes(31),
                b64encode(hashlib.sha256(b"\x01" + bytes(31)).digest()),
                PURPOSE,
                10,
                45,
            ),
            (self.issuer.public[:-1], self.issuer.kid, PURPOSE, 10, 45),
            (self.issuer.public, self.fixture.boot.kid, PURPOSE, 10, 45),
            (self.issuer.public, self.issuer.kid, "other-purpose", 10, 45),
            (self.issuer.public, self.issuer.kid, PURPOSE, 45, 45),
        ):
            with self.subTest(bad_issuer=bad_issuer[2:]), self.assertRaises(RunRefused):
                DispatchIssuer(*bad_issuer)

    def test_strict_body_fields(self) -> None:
        base = self.query()
        body = base.encode()
        fields = asdict(base)
        before = self.fixture.db.rows.copy()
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
        ):
            with self.subTest(size=len(bad)), self.assertRaises(RunRefused):
                self.dispatch(body=bad)

        for name, value in (
            ("v", 0),
            ("v", 2),
            ("v", True),
            ("api_key_lookup_hash", _OWNER.upper()),
            ("api_key_lookup_hash", "d" * 64),
            ("batch_id", "batch_" + "2" * 32),
            ("batch_id", "batch_pool_" + "1" * 32),
            ("boot_id", _BOOT.upper()),
            ("boot_id", _OTHER),
            ("claim_generation", 0),
            ("claim_generation", True),
            ("claim_generation", 1 << 64),
            ("expires_at", 10),
            ("expires_at", 19),
            ("expires_at", 41),
            ("expires_at", 16.0),
            ("expires_at", True),
            ("index", -1),
            ("index", self.job.quantity),
            ("index", 60),
            ("index", True),
            ("nonce", "g" * 32),
            ("nonce", "3" * 31),
            ("permit_sha256", "0" * 64),
            ("permit_sha256", "A" * 64),
            ("record_digest", "0" * 64),
            ("record_digest", "A" * 64),
            ("request_sha256", "0" * 64),
            ("request_sha256", "A" * 64),
            ("run_generation", 0),
            ("run_generation", 2),
            ("run_generation", True),
            ("sequence", 0),
            ("sequence", 2),
            ("sequence", True),
        ):
            raw = json_body(fields | {name: value}).encode("ascii")
            with self.subTest(name=name, value=value), self.assertRaises(RunRefused):
                self.dispatch(body=raw)

        self.assertEqual(self.consumed, [])
        self.assertEqual(self.fixture.db.rows, before)

    def test_caller_auth_path_method_header_and_count(self) -> None:
        body = self.query().encode()
        auth = self.fixture.sign(body, PATH)
        header = f"kid={auth.kid},sig={auth.signature}"
        other_signer = Ed25519PrivateKey.generate()
        before = self.fixture.db.rows.copy()

        for changes in (
            {"authenticate_service": lambda: False},
            {"authenticate_service": lambda: 1},
            {"authenticate_service": lambda: None},
            {"method": "GET"},
            {"method": "post"},
            {"path": PATH + "/"},
            {"path": PATH + "?v=1"},
            {"path": "/internal/gateway/batch-classification"},
            {"boot_headers": ()},
            {"boot_headers": (header, header)},
            {"boot_headers": [header]},
            {"boot_headers": (123,)},
            {"boot_headers": (" " + header,)},
            {"boot_headers": (header + " ",)},
            {"boot_headers": (header[:-1],)},
            {"boot_headers": (f"sig={auth.signature},kid={auth.kid}",)},
            {"boot_headers": (self.boot_header(body, method="GET"),)},
            {"boot_headers": (self.boot_header(body, path=PATH + "/"),)},
            {"boot_headers": (self.boot_header(self.query(nonce="9" * 32).encode()),)},
            {"boot_headers": (self.boot_header(body, signer=other_signer),)},
            {"boot_headers": (f"kid={auth.kid},sig={'A' * 86}",)},
            {"issuer": None},
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaises(RunRefused):
                self.dispatch(body=body, **changes)

        self.assertEqual(self.consumed, [])
        self.assertEqual(self.fixture.db.rows, before)

        # Invalid proof signatures refuse delivery and committed items still block replay.
        for index, bad_sign in enumerate((
            lambda data: b"short",
            lambda data: "not-bytes",
            other_signer.sign,
        )):
            item = self.query(index=index, nonce=f"{index:032x}")
            with self.subTest(index=index), self.assertRaises(RunRefused):
                self.dispatch(item, sign=bad_sign)
            with self.assertRaises(RunRefused):
                self.dispatch(replace(item, nonce=f"{index + 100:032x}"))
        self.assertEqual(len(self.consumed), 3)

    def test_boot_pin_signer_and_canonical_bytes(self) -> None:
        body = self.query().encode()
        auth = self.fixture.sign(body, PATH)
        other_key = Ed25519PrivateKey.generate()
        other_pub = other_key.public_key().public_bytes_raw()
        other_jwk = {"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(other_pub)}
        other_kid = receipt_kid(other_jwk)
        image = self.fixture.boot.image_digest
        before = self.fixture.db.rows.copy()

        # Non-canonical base64url signature tail and padded signature.
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        non_canonical_sig = auth.signature[:-1] + alphabet[alphabet.index(auth.signature[-1]) + 1]
        for bad_header in (
            f"kid={auth.kid},sig={non_canonical_sig}",
            f"kid={auth.kid},sig={auth.signature}==",
        ):
            with self.subTest(header_len=len(bad_header)), self.assertRaises(RunRefused):
                self.dispatch(body=body, boot_headers=(bad_header,))

        # Boot roster pin checks.
        for bad_pins in (
            (),
            [self.fixture.pin],
            (replace(self.fixture.pin, boot_id=_OTHER),),
            (self.fixture.pin, replace(self.fixture.pin, kid=other_kid)),
            (self.fixture.pin, replace(self.fixture.pin, boot_id=_OTHER)),
            (self.fixture.pin, Pin(_OTHER, self.issuer.kid, image, 45)),
            (replace(self.fixture.pin, valid_until=15),),
        ):
            with self.subTest(pins=bad_pins), self.assertRaises(RunRefused):
                self.dispatch(body=body, pins=bad_pins)

        # Dispatch issuer must never reuse the boot signer's key material.
        boot_pub = self.fixture.signer.public_key().public_bytes_raw()
        same_key_issuer = DispatchIssuer(
            boot_pub,
            b64encode(hashlib.sha256(boot_pub).digest()),
            PURPOSE,
            10,
            45,
        )
        with self.assertRaises(RunRefused):
            self.dispatch(body=body, issuer=same_key_issuer, sign=self.fixture.signer.sign)

        # Stored GatewayBoot record verification and pin commitment to JWK public material.
        for patch in ({"verified": False}, {"verified": 1}, {"attestation_kind": "other"}):
            self.fixture.db.rows[self.fixture.address] = json_body(
                replace(self.fixture.boot, **patch)
            )
            with self.subTest(patch=patch), self.assertRaises(RunRefused):
                self.dispatch(body=body)

        self.fixture.db.rows[self.fixture.address] = json_body(
            replace(self.fixture.boot, jwk=other_jwk)
        )
        with self.assertRaises(RunRefused):
            self.dispatch(
                body=body,
                boot_headers=(self.boot_header(body, signer=other_key, kid=self.fixture.boot.kid),),
            )

        del self.fixture.db.rows[self.fixture.address]
        with self.assertRaises(RunRefused):
            self.dispatch(body=body)

        self.fixture.db.rows = before
        self.assertEqual(self.consumed, [])

    def test_unapproved_image(self) -> None:
        other_image = "sha256:" + "9" * 64
        before = self.fixture.db.rows.copy()

        for changes in (
            {"accepted_images": frozenset()},
            {"accepted_images": {self.fixture.boot.image_digest}},
            {"accepted_images": frozenset({other_image})},
            {"pins": (replace(self.fixture.pin, image_digest=other_image),)},
        ):
            with self.subTest(changes=tuple(changes)), self.assertRaises(RunRefused):
                self.dispatch(**changes)

        # Pin and stored boot image must match even when both digests are accepted.
        self.fixture.db.rows[self.fixture.address] = json_body(
            replace(self.fixture.boot, image_digest=other_image)
        )
        with self.assertRaises(RunRefused):
            self.dispatch(
                accepted_images=frozenset({self.fixture.boot.image_digest, other_image})
            )

        self.fixture.db.rows = before
        self.assertEqual(self.consumed, [])

    def test_stopped_permission_and_wrong_record_digest(self) -> None:
        # Wrong record digest is refused.
        with self.assertRaises(RunRefused):
            self.dispatch(self.query(record_digest=_OTHER_DIGEST))
        self.assertEqual(self.consumed, [])

        # Unpinned managed job and pool job are refused.
        unpinned_shape = replace(_MANAGED, job="s2")
        unpinned_job = _job(unpinned_shape, suffix="2")
        self.fixture.db.seed(
            _slot(unpinned_shape),
            Slot(_BINDING, unpinned_job.kind, unpinned_job.quantity, unpinned_shape, None),
        )
        self.fixture.api.reserve(unpinned_job, unpinned_shape)
        with self.assertRaises(RunRefused):
            self.dispatch(
                self.query(batch_id=unpinned_job.batch_id),
                job=unpinned_job,
                shape=unpinned_shape,
            )

        pool_job = _job(_POOL, "pool", 11)
        with self.assertRaises(RunRefused):
            self.dispatch(job=pool_job, shape=_POOL)
        self.assertEqual(self.consumed, [])

        # Advancing permission sequence invalidates prior sequence.
        self.fixture.api.issue(_BINDING, _BOOT, 2, 18)
        with self.assertRaises(RunRefused):
            self.dispatch(self.query(sequence=1))
        self.assertEqual(self.consumed, [])

        current = self.query(index=0, sequence=2)
        reply, proof = self.dispatch(current)
        self.verify_proof(current.encode(), reply, proof)

        # Halting the run stops further dispatch even with a live permission.
        self.fixture.api.halt(_BINDING)
        with self.assertRaises(RunRefused):
            self.dispatch(self.query(index=1, sequence=2, nonce="7" * 32))
        self.assertEqual(self.consumed, [current])

    def test_expiry_before_commit_and_stale_clock(self) -> None:
        before = self.fixture.db.rows.copy()

        # Dispatch clock expires during consume before commit.
        clock_now = 10

        def expire_dispatch_clock(tx: Any, query: DispatchQuery) -> bool:
            nonlocal clock_now
            tx.writes[self.consume_key(query.index)] = query.nonce
            clock_now = query.expires_at
            return True

        with self.assertRaises(RunRefused):
            self.dispatch(consume=expire_dispatch_clock, clock=lambda: clock_now)
        self.assertEqual(self.fixture.db.rows, before)

        # Store transaction clock expires during consume before commit.
        def expire_store_clock(tx: Any, query: DispatchQuery) -> bool:
            tx.writes[self.consume_key(query.index)] = query.nonce
            self.fixture.now = query.expires_at
            return True

        with self.assertRaises(RunRefused):
            self.dispatch(consume=expire_store_clock, clock=lambda: 10)
        self.assertEqual(self.fixture.db.rows, before)
        self.fixture.now = 10

        # Stale, regressed, invalid, and out-of-interval clocks are refused.
        regressed_dispatch = iter((12, 11))
        with self.assertRaises(RunRefused):
            self.dispatch(clock=lambda: next(regressed_dispatch))

        regressed_store = iter((12, 11))
        regressed_runs = BatchRuns(
            self.fixture.db, _BINDING.workspace_id, _OWNER, lambda tx: next(regressed_store)
        )
        with self.assertRaises(RunRefused):
            self.dispatch(runs=regressed_runs)

        for changes in (
            {"clock": lambda: 16},
            {"clock": lambda: 17},
            {"clock": lambda: 0},
            {"clock": lambda: True},
            {"issuer": replace(self.issuer, valid_from=11)},
            {"issuer": replace(self.issuer, valid_until=15)},
        ):
            with self.subTest(changes=tuple(changes)), self.assertRaises(RunRefused):
                self.dispatch(**changes)

        self.assertEqual(self.consumed, [])
        self.assertEqual(self.fixture.db.rows, before)

        # Prior rolled-back expiry attempts leave the item dispatchable.
        q = self.query()
        reply, proof = self.dispatch(q)
        self.verify_proof(q.encode(), reply, proof)

    def test_conflicted_retry_with_refreshed_state(self) -> None:
        shape2 = replace(_MANAGED, job="s2")
        job2 = _job(shape2, suffix="2")
        self.fixture.db.seed(
            _slot(shape2),
            Slot(_BINDING, job2.kind, job2.quantity, shape2, None),
        )
        self.fixture.db.interleave = lambda: self.fixture.api.reserve_pinned(
            job2, shape2, record_digest=_OTHER_DIGEST
        )

        first = self.query(index=0)
        reply, proof = self.dispatch(first)
        self.verify_proof(first.encode(), reply, proof)
        self.assertEqual(self.fixture.db.conflicts, 1)
        self.assertEqual(self.fixture.db.rows[self.consume_key(0)], first.nonce)
        self.assertEqual(
            self.fixture.api.recover_pinned(job2, shape2).record_digest, _OTHER_DIGEST
        )

        # Conflict that halts the run must refuse on refreshed retry and roll back consume.
        self.fixture.db.interleave = lambda: self.fixture.api.halt(_BINDING)
        with self.assertRaises(RunRefused):
            self.dispatch(self.query(index=1, nonce="8" * 32))
        self.assertEqual(self.fixture.db.conflicts, 2)
        self.assertNotIn(self.consume_key(1), self.fixture.db.rows)

    def test_late_sign_and_lost_commit(self) -> None:
        # Late sign: signing completes at expiry after commit; no proof is returned.
        clock_now = 10
        signed = 0

        def slow_sign(material: bytes) -> bytes:
            nonlocal clock_now, signed
            signed += 1
            clock_now = 16
            return self.issuer_signer.sign(material)

        with self.assertRaises(RunRefused):
            self.dispatch(self.query(index=0), sign=slow_sign, clock=lambda: clock_now)
        self.assertEqual(signed, 1)
        self.assertEqual(len(self.consumed), 1)
        self.assertIn(self.consume_key(0), self.fixture.db.rows)

        clock_now = 10
        before = self.fixture.db.rows.copy()
        with self.assertRaises(RunRefused):
            self.dispatch(self.query(index=0, nonce="9" * 32), clock=lambda: clock_now)
        self.assertEqual(len(self.consumed), 1)
        self.assertEqual(self.fixture.db.rows, before)

        # Lost commit: store commits then drops response; signing is skipped and replays stop.
        signed_after_loss = 0

        def tracked_sign(material: bytes) -> bytes:
            nonlocal signed_after_loss
            signed_after_loss += 1
            return self.issuer_signer.sign(material)

        self.fixture.db.lose_response = True
        item1 = self.query(index=1, nonce="a" * 32)
        with self.assertRaises(RunRefused):
            self.dispatch(item1, sign=tracked_sign)
        self.assertEqual(signed_after_loss, 0)
        self.assertEqual(len(self.consumed), 2)
        self.assertEqual(self.fixture.db.rows[self.consume_key(1)], item1.nonce)

        after_loss = self.fixture.db.rows.copy()
        for retry in (item1, replace(item1, nonce="b" * 32)):
            with self.assertRaises(RunRefused):
                self.dispatch(retry, sign=tracked_sign)
        self.assertEqual(signed_after_loss, 0)
        self.assertEqual(len(self.consumed), 2)
        self.assertEqual(self.fixture.db.rows, after_loss)

    def test_replay_under_changed_nonce_and_no_extra_consumption(self) -> None:
        first = self.query(index=0, nonce="3" * 32)
        reply, proof = self.dispatch(first)
        self.verify_proof(first.encode(), reply, proof)
        committed = self.fixture.db.rows.copy()

        for replay in (
            first,
            replace(
                first,
                nonce="c" * 32,
                claim_generation=2,
                expires_at=17,
                permit_sha256="d" * 64,
                request_sha256="e" * 64,
            ),
        ):
            with self.subTest(nonce=replay.nonce), self.assertRaises(RunRefused):
                self.dispatch(replay)

        self.assertEqual(self.consumed, [first])
        self.assertEqual(self.fixture.db.rows, committed)

        next_item = self.query(index=1, nonce="f" * 32)
        reply2, proof2 = self.dispatch(next_item)
        self.verify_proof(next_item.encode(), reply2, proof2)
        self.assertEqual(self.consumed, [first, next_item])

    def test_marker_insert_requires_exactly_one_row(self) -> None:
        from unittest.mock import patch

        from tests.test_storage_batch_runs import _Transaction

        before = self.fixture.db.rows.copy()
        for rows in (False, True, None, -1, 0, 2, 1.0):
            with self.subTest(rows=rows), patch.object(_Transaction, "execute_update", return_value=rows):
                with self.assertRaises(RunRefused):
                    self.dispatch()
                self.assertEqual(self.fixture.db.rows, before)
        reply, proof = self.dispatch()
        self.verify_proof(self.query().encode(), reply, proof)

    def test_rejected_consume_rolled_back(self) -> None:
        before = self.fixture.db.rows.copy()
        signed = 0

        def tracked_sign(material: bytes) -> bytes:
            nonlocal signed
            signed += 1
            return self.issuer_signer.sign(material)

        def return_value(value: Any) -> Any:
            def callback(tx: Any, query: DispatchQuery) -> Any:
                tx.writes[self.consume_key(query.index)] = query.nonce
                return value

            return callback

        def raise_error(tx: Any, query: DispatchQuery) -> bool:
            tx.writes[self.consume_key(query.index)] = query.nonce
            raise RuntimeError("consume failed")

        for callback in (return_value(False), return_value(1), return_value(None), raise_error):
            with self.assertRaises(RunRefused):
                self.dispatch(consume=callback, sign=tracked_sign)
            self.assertEqual(self.fixture.db.rows, before)
        self.assertEqual(signed, 0)

        # Item remains dispatchable after rolled-back consume refusals.
        q = self.query(index=0)
        reply, proof = self.dispatch(q)
        self.verify_proof(q.encode(), reply, proof)
        self.assertEqual(self.consumed, [q])

    def test_new_store_client_reads_pin_without_extra_authority(self) -> None:
        fresh = BatchRuns(
            self.fixture.db, _BINDING.workspace_id, _OWNER, lambda tx: self.fixture.now
        )
        before = self.fixture.db.rows.copy()
        recovered = fresh.recover_pinned(self.job, _MANAGED)
        self.assertEqual(recovered.record_digest, _DIGEST)
        self.assertEqual(recovered.reservation.job, self.job)
        self.assertEqual(recovered.shape, _MANAGED)
        self.assertEqual(self.fixture.db.rows, before)

        # Reading the pin grants no dispatch authority for an unpermitted boot or wrong owner.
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
            self.fixture.boot.image_digest,
            GCP_ATTESTATION_KIND,
            "",
        )
        other_pin = Pin(_OTHER, other_boot.kid, other_boot.image_digest, 45)
        self.fixture.db.rows[(GATEWAY_BOOT_KIND, other_boot.kid)] = json_body(other_boot)

        unpermitted = self.query(boot_id=_OTHER)
        unpermitted_body = unpermitted.encode()
        with self.assertRaises(RunRefused):
            self.dispatch(
                body=unpermitted_body,
                runs=fresh,
                boot_headers=(
                    self.boot_header(unpermitted_body, signer=other_signer, kid=other_boot.kid),
                ),
                pins=(self.fixture.pin, other_pin),
            )

        for wrong_client in (
            BatchRuns(self.fixture.db, "other-workspace", _OWNER, lambda tx: self.fixture.now),
            BatchRuns(
                self.fixture.db, _BINDING.workspace_id, "d" * 64, lambda tx: self.fixture.now
            ),
        ):
            with self.assertRaises(RunRefused):
                self.dispatch(runs=wrong_client)

        with self.assertRaises(RunRefused):
            self.dispatch(self.query(record_digest=_OTHER_DIGEST), runs=fresh)
        self.assertEqual(self.consumed, [])

        # With valid permission, fresh client dispatches once; another client still reads pin
        # and refuses replay under a changed nonce.
        first = self.query(index=0)
        reply, proof = self.dispatch(first, runs=fresh)
        self.verify_proof(first.encode(), reply, proof)

        another = BatchRuns(
            self.fixture.db, _BINDING.workspace_id, _OWNER, lambda tx: self.fixture.now
        )
        self.assertEqual(another.recover_pinned(self.job, _MANAGED).record_digest, _DIGEST)
        with self.assertRaises(RunRefused):
            self.dispatch(replace(first, nonce="e" * 32), runs=another)
        self.assertEqual(self.consumed, [first])

        self.fixture.api.halt(_BINDING)
        with self.assertRaises(RunRefused):
            another.recover_pinned(self.job, _MANAGED)
        with self.assertRaises(RunRefused):
            self.dispatch(self.query(index=1, nonce="f" * 32), runs=another)
        self.assertEqual(self.consumed, [first])


if __name__ == "__main__":
    unittest.main()
