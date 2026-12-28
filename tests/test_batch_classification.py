"""Offline classification over strong reads and a synthetic enrolled boot."""

from __future__ import annotations

import hashlib
import json
import unittest
from dataclasses import asdict, replace
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests import test_storage_batch_runs as transactions
from tests.test_storage_batch_runs import (
    _ASSIGNMENT,
    _BINDING,
    _BOOT,
    _LIMITS,
    _OTHER,
    _OWNER,
    _POLICY,
    _RUN,
    _Store,
)
from trusted_router.gateway_boot import GATEWAY_BOOT_KIND, BootAuthHeader, boot_auth_digest
from trusted_router.receipt_keys import GCP_ATTESTATION_KIND, b64url_encode, receipt_kid
from trusted_router.scopes import BATCH_RESTRICTION, BATCH_SCOPE
from trusted_router.services.batch_classification import PATH, Classification, Pin, Query
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_batch_runs import (
    BatchRuns,
    Policy,
    RunState,
    WorkspaceHistory,
    WorkspaceRole,
)
from trusted_router.storage_codec import json_body
from trusted_router.storage_models import ApiKey, GatewayBoot, User, Workspace

_IMAGE = "sha256:" + "1" * 64
_QUERY = Query(_OWNER, _BOOT, 15, _OTHER, "create", 1)
_LOOKUP = ("api_key_lookup", _OWNER)
_KEY = ("api_key", "example-record")
_WS = ("workspace", _BINDING.workspace_id)
_ROLE = ("batch_run_workspace", _BINDING.workspace_id)
_HISTORY = ("batch_run_history", hashlib.sha256(json_body(
    [_BINDING.workspace_id, _BINDING.run, _BINDING.generation]
).encode()).hexdigest())
_USER = ("user", "example-user")
_ORDINARY = ApiKey(_KEY[1], "", "", _OWNER, "", "", _WS[1], _USER[1])
_RESERVED = replace(
    _ORDINARY, scopes=[BATCH_SCOPE], python_admission_only=True, batch_restriction=BATCH_RESTRICTION,
    expires_at="1970-01-01T00:00:40Z",
)
_WORKSPACE = Workspace(_WS[1], "", _USER[1])
_MARKED = replace(_WORKSPACE, batch_restriction=BATCH_RESTRICTION)


class TestClassification(unittest.TestCase):
    def setUp(self) -> None:
        self.db = _Store()
        self.signer = Ed25519PrivateKey.generate()
        public = self.signer.public_key().public_bytes_raw()
        jwk = {"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(public)}
        self.boot = GatewayBoot(receipt_kid(jwk), jwk, False, True, _IMAGE, GCP_ATTESTATION_KIND, "")
        self.pin = Pin(_BOOT, self.boot.kid, _IMAGE, 45)
        self.address = (GATEWAY_BOOT_KIND, self.boot.kid)
        self.db.rows.update({
            self.address: json_body(self.boot), _LOOKUP: json_body({"key_id": _KEY[1]}),
            _KEY: json_body(_RESERVED), _WS: json_body(_MARKED), _USER: json_body(User(_USER[1], None)),
        })
        self.db.seed(_ASSIGNMENT, _BINDING)
        self.db.seed(_HISTORY, WorkspaceHistory(_BINDING))
        self.db.seed(_ROLE, WorkspaceRole(_BINDING, True))
        self.db.seed(_POLICY, Policy(_BINDING, 10, 30, _LIMITS, 10))
        self.run = RunState(_BINDING, 10, 30, _LIMITS, permission_seconds=10)
        self.db.seed(_RUN, self.run)
        self.initial = self.db.rows.copy()
        self.now = 10
        self.api = BatchRuns(self.db, _WS[1], _OWNER, lambda tx: self.now)

    def sign(self, body: bytes, path: str = PATH) -> BootAuthHeader:
        signature = self.signer.sign(boot_auth_digest("POST", path, body))
        return BootAuthHeader(self.boot.kid, b64url_encode(signature))

    def classify(self, body: bytes = _QUERY.encode(), **changes: Any) -> Classification:
        args = dict(auth=self.sign(body), method="POST", path=PATH, authenticate_service=lambda: True,
                    pins=(self.pin,), accepted_images=frozenset({_IMAGE}))
        return self.api.identify(body=body, **(args | changes))

    def ordinary(self) -> None:
        self.db.rows[_KEY] = json_body(_ORDINARY)
        self.db.rows[_WS] = json_body(_WORKSPACE)
        self.db.rows.pop(_ASSIGNMENT, None)
        self.db.rows.pop(_ROLE, None)
        self.db.rows.pop(_HISTORY, None)
        self.db.rows.pop(_POLICY, None)

    def test_round_trip(self) -> None:
        wanted = Classification(_QUERY, _WS[1], "restricted", _BINDING)
        self.assertEqual(self.classify(), wanted)
        self.assertEqual(self.db.rows, self.initial)
        self.assertEqual(self.db.reads, set(self.initial))
        body = wanted.encode()
        self.assertEqual(Classification.from_authenticated(body, _QUERY, self.now), wanted)
        self.assertNotIn(_OWNER, repr(wanted))
        self.ordinary()
        ordinary = Classification(_QUERY, _WS[1], "ordinary", None)
        self.assertEqual(self.classify(), ordinary)
        self.assertEqual(Classification.from_authenticated(ordinary.encode(), _QUERY, self.now), ordinary)
        self.assertNotIn("generation", json.loads(ordinary.encode()))
        self.db.rows[_KEY] = json_body(replace(_ORDINARY, scopes=["inference"]))
        self.assertEqual(self.classify(), ordinary)

    def test_exact_wire(self) -> None:
        fields = asdict(_QUERY)
        self.assertEqual(_QUERY.encode(), json.dumps(fields, sort_keys=True, separators=(",", ":")).encode())
        top = replace(_BINDING, generation=2**64 - 1)
        expected = Classification(_QUERY, _WS[1], "restricted", top)
        self.assertEqual(expected.encode(), json.dumps(
            fields | asdict(top) | {"classification": "restricted"}, sort_keys=True, separators=(",", ":"),
        ).encode())
        self.assertEqual(Classification.from_authenticated(expected.encode(), _QUERY, 10), expected)

    def test_invalid_query(self) -> None:
        body = _QUERY.encode()
        for bad in (
            b"{}", body + b" ", body[:-1] + b',"v":1}', body.replace(b'"v"', b'"V"'),
            body.replace(b'"create"', b'"cre\\u0061te"'), b"[" * 1600,
            json_body(asdict(_QUERY) | {"api_key_hash": "other"}).encode(),
        ):
            with self.subTest(size=len(bad)), self.assertRaises(RunRefused):
                self.classify(bad)
        for name, value in (
            ("v", True), ("v", 2), ("boot_id", _BOOT.upper()), ("nonce", "n" * 32),
            ("operation", "cancel"), ("api_key_lookup_hash", _OWNER.upper()),
            ("api_key_lookup_hash", "d" * 64), ("expires_at", 10), ("expires_at", 41),
            ("expires_at", 15.0), ("expires_at", True),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(RunRefused):
                self.classify(json_body(asdict(_QUERY) | {name: value}).encode())

    def test_caller(self) -> None:
        auth = self.sign(_QUERY.encode())
        for changes in (
            {"authenticate_service": lambda: 1}, {"auth": None}, {"path": PATH + "/"}, {"method": "GET"},
            {"auth": self.sign(_QUERY.encode(), PATH + "/")},
            {"auth": self.sign(replace(_QUERY, nonce="d" * 32).encode())},
            {"pins": ()}, {"pins": (replace(self.pin, boot_id=_OTHER),)},
            {"pins": (self.pin, replace(self.pin, boot_id=_OTHER))},
            {"pins": (self.pin, replace(self.pin, kid=b64url_encode(bytes(32))))},
            {"pins": (replace(self.pin, valid_until=14),)},
            {"pins": (replace(self.pin, image_digest="sha256:" + "3" * 64),)},
            {"accepted_images": frozenset()},
            {"auth": replace(auth, signature="invalid")},
            {"auth": replace(auth, signature=auth.signature + "==")},
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaises(RunRefused):
                self.classify(**changes)
        for patch in ({"verified": False}, {"verified": 1}, {"attestation_kind": "other"}):
            self.db.rows[self.address] = json_body(replace(self.boot, **patch))
            with self.subTest(fields=tuple(patch)), self.assertRaises(RunRefused):
                self.classify()

    def test_pin_commits_public_material(self) -> None:
        self.signer = Ed25519PrivateKey.generate()
        jwk = self.boot.jwk | {"x": b64url_encode(self.signer.public_key().public_bytes_raw())}
        self.db.rows[self.address] = json_body(replace(self.boot, jwk=jwk))
        with self.assertRaises(RunRefused):
            self.classify()

    def test_canonical_signature(self) -> None:
        original = self.sign(_QUERY.encode())
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        alternate = original.signature[:-1] + alphabet[alphabet.index(original.signature[-1]) + 1]
        with self.assertRaises(RunRefused):
            self.classify(auth=replace(original, signature=alternate))

    def test_work_expiry(self) -> None:
        self.assertEqual(self.classify().binding, _BINDING)
        self.db.rows[_KEY] = json_body(replace(_RESERVED, expires_at="1970-01-01T00:00:15Z"))
        with self.assertRaises(RunRefused):
            self.classify()
        self.ordinary()
        self.db.rows[_KEY] = json_body(replace(_ORDINARY, expires_at="1970-01-01T00:00:15Z"))
        self.assertEqual(self.classify().kind, "ordinary")
        self.db.rows[_KEY] = json_body(replace(_ORDINARY, expires_at="1970-01-01T00:00:14Z"))
        with self.assertRaises(RunRefused):
            self.classify()

    def test_identity_conflict(self) -> None:
        shape = transactions._MANAGED
        job = transactions._job()
        slot = transactions._slot(shape)
        staged = ("example", "staged")

        def record(tx: Any, end: int) -> bool:
            tx.writes[staged] = str(end)
            return True

        for address, value in (
            (_KEY, replace(_RESERVED, disabled=True)), (_KEY, replace(_RESERVED, batch_restriction=None)),
            (_KEY, replace(_RESERVED, expires_at="1970-01-01T00:00:15Z")),
            (_USER, User(_USER[1], None, disabled=True)),
            (_WS, replace(_MARKED, billing_pause_causes=["manual"])), (_WS, _WORKSPACE),
            (_LOOKUP, {"key_id": "different"}),
        ):
            with self.subTest(row=address[0]):
                self.db.rows = self.initial.copy()
                self.db.seed(slot, transactions.br.Slot(_BINDING, job.kind, job.quantity, shape, None))
                self.api.reserve(job, shape)
                self.api.issue(_BINDING, _BOOT, 1, 19)
                before = self.db.conflicts
                self.db.interleave = lambda a=address, v=value: self.db.rows.update({a: json_body(v)})
                with self.assertRaises(RunRefused):
                    self.api.authorize(job, shape, boot_id=_BOOT, sequence=1, lease_until=38, record_grant=record)
                self.assertEqual(self.db.conflicts, before + 1)
                self.assertNotIn(staged, self.db.rows)
                self.assertRaises(RunRefused, self.api.lookup, job.batch_id)
                self.assertRaises(RunRefused, self.api.reserve, job, shape)
                self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 2, 20)
                self.api.halt(_BINDING)
                self.assertTrue(self.api.close(job, shape, record_completion=lambda tx: True).reservation.closed)

    def test_identity(self) -> None:
        for field, value in (
            ("hash", "other"), ("lookup_hash", "1" * 64), ("workspace_id", "other"),
            ("creator_user_id", None), ("management", True), ("lenient", True),
            ("federated_home", "other"), ("app_id", "other"), ("disabled", 0),
            ("scopes", []), ("scopes", ["inference", BATCH_SCOPE]), ("scopes", [BATCH_SCOPE] * 2),
            ("python_admission_only", False), ("batch_restriction", None), ("batch_restriction", ""),
            ("expires_at", None), ("expires_at", "1970-01-01T00:00:14Z"), ("expires_at", "bad"),
            ("expires_at", "1970-01-01T00:00:15Z"), ("expires_at", "1970-01-01T00:00:39.999999Z"),
        ):
            self.db.rows[_KEY] = json_body(replace(_RESERVED, **{field: value}))
            with self.subTest(field=field, value=value), self.assertRaises(RunRefused):
                self.classify()

    def test_workspace_and_creator(self) -> None:
        for patch in (
            {"id": "other"}, {"deleted": True}, {"billing_pause_causes": ["manual"]},
            {"origin_policy": "other"}, {"federated_home": "other"}, {"batch_restriction": None},
        ):
            self.db.rows[_WS] = json_body(replace(_MARKED, **patch))
            with self.subTest(fields=tuple(patch)), self.assertRaises(RunRefused):
                self.classify()
        self.db.rows[_WS] = self.initial[_WS]
        for patch in ({"disabled": True}, {"suspended": True}):
            self.db.rows[_USER] = json_body(User(_USER[1], None, **patch))
            with self.subTest(fields=tuple(patch)), self.assertRaises(RunRefused):
                self.classify()

    def test_no_downgrade(self) -> None:
        self.db.rows[_KEY] = json_body(_ORDINARY)
        self.db.rows[_WS] = json_body(_WORKSPACE)
        with self.assertRaises(RunRefused):
            self.classify()
        for address in self.initial:
            self.db.rows = self.initial.copy()
            del self.db.rows[address]
            with self.subTest(missing=address[0]), self.assertRaises(RunRefused):
                self.classify()
        for address in (_ASSIGNMENT, _ROLE, _POLICY, _WS, _KEY):
            self.ordinary()
            self.db.rows[address] = self.initial[address]
            with self.subTest(remaining=address[0]), self.assertRaises(RunRefused):
                self.classify()
        self.ordinary()
        for scopes in (["profile"], ["inference", BATCH_SCOPE], ["inference", "unknown"]):
            self.db.rows[_KEY] = json_body(replace(_ORDINARY, scopes=scopes))
            with self.subTest(scopes=scopes), self.assertRaises(RunRefused):
                self.classify()

    def test_reciprocal(self) -> None:
        for changed in (
            replace(_BINDING, generation=2), replace(_BINDING, run="later"),
            replace(_BINDING, api_key_lookup_hash="e" * 64), replace(_BINDING, workspace_id="other"),
            replace(_BINDING, work_deadline=41),
        ):
            self.db.rows = self.initial.copy()
            self.db.seed(_HISTORY, WorkspaceHistory(changed))
            with self.assertRaises(RunRefused):
                self.classify()
            self.db.rows = self.initial.copy()
            self.db.seed(_ROLE, WorkspaceRole(changed, True))
            with self.assertRaises(RunRefused):
                self.classify()
        self.db.seed(_ROLE, WorkspaceRole(_BINDING, False))
        with self.assertRaises(RunRefused):
            self.classify()

    def test_unavailable(self) -> None:
        self.ordinary()
        self.db.unavailable = _ASSIGNMENT
        with self.assertRaises(OSError):
            self.classify()

    def test_conflict_and_stop(self) -> None:
        self.db.interleave = lambda: self.db.seed(_RUN, replace(self.run, halted=True))
        with self.assertRaises(RunRefused):
            self.classify()
        self.assertEqual(self.db.conflicts, 1)

    def test_late(self) -> None:
        self.now = 29
        query = replace(_QUERY, expires_at=31)
        with self.assertRaises(RunRefused):
            self.classify(query.encode())
        resume = replace(query, operation="resume")
        self.assertEqual(self.classify(resume.encode()).binding, _BINDING)
        # Keep the key live past the work cutoff so the run must refuse it.
        self.db.rows[_KEY] = json_body(replace(_RESERVED, expires_at="1970-01-01T00:00:42Z"))
        with self.assertRaises(RunRefused):
            self.classify(replace(resume, expires_at=41).encode())
        self.now = 10
        samples = iter((10, 15))
        self.api = BatchRuns(self.db, _WS[1], _OWNER, lambda tx: next(samples))
        with self.assertRaises(RunRefused):
            self.classify()

    def test_resume(self) -> None:
        start = self.classify()
        query = replace(_QUERY, operation="resume", nonce="e" * 32)
        resumed = self.classify(query.encode())
        self.assertEqual(Classification.from_authenticated(resumed.encode(), query, 10, previous=start), resumed)
        with self.assertRaises(RunRefused):
            Classification.from_authenticated(resumed.encode(), query, 10)
        with self.assertRaises(RunRefused):
            Classification.from_authenticated(resumed.encode(), query, 10, previous=resumed)
        changed = replace(resumed, binding=replace(_BINDING, generation=2))
        ordinary = Classification(query, _WS[1], "ordinary", None)
        for result in (changed, ordinary):
            with self.assertRaises(RunRefused):
                Classification.from_authenticated(result.encode(), query, 10, previous=start)

    def test_reply(self) -> None:
        result = self.classify()
        body = result.encode()
        for name, value in (
            ("classification", "ordinary"), ("classification", None), ("classification", "other"),
            ("generation", 0), ("generation", True), ("generation", 2**64), ("run", "Other"),
            ("work_deadline", 14), ("nonce", "e" * 32), ("boot_id", "e" * 32),
            ("operation", "resume"), ("api_key_lookup_hash", "e" * 64), ("extra", 0),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(RunRefused):
                Classification.from_authenticated(json_body(json.loads(body) | {name: value}).encode(), _QUERY, 10)
        with self.assertRaises(RunRefused):
            Classification.from_authenticated(body, _QUERY, 15)
        self.ordinary()
        plain = json.loads(self.classify().encode())
        with self.assertRaises(RunRefused):
            Classification.from_authenticated(json_body(plain | {"classification": "other"}).encode(), _QUERY, 10)
