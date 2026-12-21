"""Synthetic unit and integration tests for trusted_router.services.batch_manifest."""

from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import json
from dataclasses import asdict, replace
from typing import Any

import pytest

from trusted_router.gateway_boot import GATEWAY_BOOT_KIND
from trusted_router.receipt_keys import (
    GCP_ATTESTATION_KIND,
    is_canonical_receipt_kid,
    receipt_kid,
)
from trusted_router.scopes import BATCH_RESTRICTION, BATCH_SCOPE
from trusted_router.sealed_budget import Budget
from trusted_router.sealed_ready import ReadyPlan
from trusted_router.services import batch_creator, batch_manifest
from trusted_router.services.batch_booking import route_digest as booking_route_digest
from trusted_router.services.batch_classification import Pin, Query
from trusted_router.services.batch_frame import _HIDDEN_MODEL, restricted_digest
from trusted_router.services.batch_runs import Binding, Job, Limits, RunRefused
from trusted_router.storage_batch_runs import (
    _KINDS,
    BatchRuns,
    PinnedAdmission,
    Policy,
    RunState,
    Shape,
    Slot,
    WorkspaceHistory,
    WorkspaceRole,
    _scope,
    _workspace_run,
)
from trusted_router.storage_models import ApiKey, GatewayBoot, User, Workspace

MANIFEST_KIND = batch_manifest.MANIFEST_KIND
CreatorScope = batch_manifest.CreatorScope
LiveApproval = batch_manifest.LiveApproval
Manifest = batch_manifest.Manifest
ManifestResolver = batch_manifest.ManifestResolver
manifest_digest = batch_manifest.manifest_digest
manifest_value = batch_manifest.manifest_value
route_digest = batch_manifest.route_digest

_OWNER = "1" * 64
_AUTHORITY = "2" * 64
_BOOT_ID = "a" * 32
_OTHER_BOOT_ID = "b" * 32
_NONCE = "c" * 32
_BATCH_ID = "batch_" + ("d" * 32)
_IMAGE = "sha256:" + ("e" * 64)
_OTHER_IMAGE = "sha256:" + ("f" * 64)
_ACCOUNT = "key_synthetic_01"
_WORKSPACE = "ws_synthetic_01"
_USER_ID = "user_synthetic_01"
_PROVIDER = "synthetic-provider"
_REVISION = "rev-2026-01"

_STARTS_AT = 1_700_000_000
_CREATE_NOW = 1_700_000_010
_CREATE_EXPIRES = 1_700_000_025
_CONFIRM_NOW = 1_700_000_035
_ALLOW_FROM = 1_700_000_005
_ALLOW_UNTIL = 1_700_000_200
_CLOSE_FROM = 1_700_000_400
_ASSIGNMENT_UNTIL = 1_700_000_600
_SUBMIT_DEADLINE = 1_700_000_800
_WORK_DEADLINE = 1_700_001_000
_PIN_VALID_UNTIL = 1_700_000_900


def _utc(seconds: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(seconds, dt.UTC)


def _managed_body_bytes(slot: str, quantity: int, text_bytes: int, max_tokens: int) -> int:
    header = {
        "endpoint": "/v1/chat/completions",
        "model": _HIDDEN_MODEL,
        "requests": [],
    }
    item = {
        "custom_id": f"trload-{slot}-0",
        "body": {"messages": [{"role": "user", "content": ""}], "max_tokens": max_tokens},
    }
    header_len = len(json.dumps(header, separators=(",", ":")))
    item_len = len(json.dumps(item, separators=(",", ":")))
    extra = sum(max(0, quantity - bound) for bound in (10, 100, 1000, 10000))
    return header_len + (quantity - 1) + quantity * (item_len + text_bytes) + extra


def _make_jwk_and_kid(seed: int) -> tuple[dict[str, str], str]:
    raw_seed = hashlib.sha256(f"synthetic-boot-seed-{seed}".encode("ascii")).digest()
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    pub = Ed25519PrivateKey.from_private_bytes(raw_seed).public_key()
    x_b64 = base64.urlsafe_b64encode(pub.public_bytes_raw()).rstrip(b"=").decode("ascii")
    jwk = {"kty":"OKP", "crv":"Ed25519", "x":x_b64}
    kid = receipt_kid(jwk)
    assert is_canonical_receipt_kid(kid)
    return jwk, kid


def _make_boot(*, kid: str, jwk: dict[str, Any]) -> GatewayBoot:
    return GatewayBoot(
        kid=kid, jwk=jwk, verified=True, approved=False, image_digest=_IMAGE,
        attestation_kind=GCP_ATTESTATION_KIND, registered_at=_utc(_STARTS_AT).isoformat(),
    )


def _mutated_boot(base: GatewayBoot, **changes: Any) -> GatewayBoot:
    clone = copy.copy(base)
    for field_name, value in changes.items():
        object.__setattr__(clone, field_name, value)
    return clone


class _RetryAbort(Exception):
    pass


class _FakeTx:
    def __init__(self, tx_id: int, snapshot: dict[tuple[str, str], Any]) -> None:
        self.tx_id = tx_id
        self.snapshot = snapshot
        self.pending: dict[tuple[str, str], Any] = {}
        self.ready_prepared: dict[tuple[str, str], ReadyPlan] = {}


class _FakeStore:
    def __init__(self) -> None:
        self.entities: dict[tuple[str, str], Any] = {}
        self.ready: dict[tuple[str, str], ReadyPlan] = {}
        self.reads: list[tuple[int, str, str]] = []
        self.writes: list[tuple[int, str, str]] = []
        self.abort_remaining = 0
        self._next_tx = 0

    def put(self, kind: str, entity_id: str, value: Any) -> None:
        self.entities[(kind, entity_id)] = value

    def _run_in_transaction(self, func: Any) -> Any:
        while True:
            self._next_tx += 1
            tx = _FakeTx(self._next_tx, copy.deepcopy(self.entities))
            try:
                result = func(tx)
                if self.abort_remaining > 0:
                    self.abort_remaining -= 1
                    raise _RetryAbort()
            except _RetryAbort:
                continue
            for key, val in tx.pending.items():
                self.entities[key] = copy.deepcopy(val)
                self.writes.append((tx.tx_id, key[0], key[1]))
            for key, plan in tx.ready_prepared.items():
                self.ready[key] = plan
            return result

    def _read_entity_tx(self, tx: _FakeTx, kind: str, entity_id: str, cls: type[Any]) -> Any:
        self.reads.append((tx.tx_id, kind, entity_id))
        stored = tx.snapshot.get((kind, entity_id))
        if stored is None:
            return None
        if cls is dict:
            return copy.deepcopy(stored)
        if isinstance(stored, cls):
            return stored
        return cls(**copy.deepcopy(stored))

    def _write_entity_tx(self, tx: _FakeTx, kind: str, entity_id: str, value: Any) -> None:
        tx.pending[(kind, entity_id)] = copy.deepcopy(value)


def _make_fixture(
    *,
    quantity: int = 2,
    unit_maximum: int = 500,
    sequence: int = 1,
    allow_from: int = _ALLOW_FROM,
    allow_until: int = _ALLOW_UNTIL,
    close_from: int = _CLOSE_FROM,
    assignment_until: int = _ASSIGNMENT_UNTIL,
    create_expires: int = _CREATE_EXPIRES,
    pin_valid_until: int = _PIN_VALID_UNTIL,
    seed: int = 1,
) -> dict[str, Any]:
    jwk, kid = _make_jwk_and_kid(seed)
    binding = Binding(_WORKSPACE, _OWNER, "run-1", 1, _WORK_DEADLINE)
    shape = Shape("phase-1", "s1", 128, 64, 0, "")
    body_bytes = _managed_body_bytes(shape.job, quantity, shape.text_bytes, shape.max_tokens)
    job = Job(binding, _BATCH_ID, "managed", quantity, body_bytes)
    create = Query(_OWNER, _BOOT_ID, create_expires, _NONCE, "create", 1)
    pin = Pin(_BOOT_ID, kid, _IMAGE, pin_valid_until)
    refs = tuple(hashlib.sha256(f"ref-{i}".encode("ascii")).hexdigest() for i in range(quantity))
    budget = Budget(_scope(binding), _AUTHORITY, _OWNER, _BATCH_ID, quantity, unit_maximum)
    plan = ReadyPlan(
        budget=budget,
        workspace=_WORKSPACE,
        account=_ACCOUNT,
        references=refs,
        allow_from=_utc(allow_from),
        allow_until=_utc(allow_until),
        close_from=_utc(close_from),
        assignment_until=_utc(assignment_until),
    )
    r_digest = route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, unit_maximum)
    m_value = manifest_value(
        job=job,
        shape=shape,
        create=create,
        pin=pin,
        plan=plan,
        sequence=sequence,
        route_digest=r_digest,
    )
    m_digest = manifest_digest(
        job=job,
        shape=shape,
        create=create,
        pin=pin,
        plan=plan,
        sequence=sequence,
        route_digest=r_digest,
    )
    rec_digest = restricted_digest(job, shape, create)
    scope = CreatorScope(
        job=job,
        shape=shape,
        authority=_AUTHORITY,
        unit_maximum=unit_maximum,
        boot_id=_BOOT_ID,
        sequence=sequence,
        run_starts_at=_STARTS_AT,
    )
    boot = _make_boot(kid=kid, jwk=jwk)
    store = _FakeStore()
    store.put(MANIFEST_KIND, f"{_OWNER}:{_BATCH_ID}", m_value)
    store.put(GATEWAY_BOOT_KIND, kid, boot)
    return {
        "jwk": jwk,
        "kid": kid,
        "binding": binding,
        "shape": shape,
        "job": job,
        "create": create,
        "pin": pin,
        "plan": plan,
        "route_digest": r_digest,
        "manifest_value": m_value,
        "manifest_digest": m_digest,
        "record_digest": rec_digest,
        "scope": scope,
        "boot": boot,
        "store": store,
        "sequence": sequence,
        "unit_maximum": unit_maximum,
    }


def _live_ok(
    pin: Pin,
    expected_route_digest: str,
    images: frozenset[str] = frozenset({_IMAGE}),
) -> Any:
    def check(tx: Any, manifest: Manifest, boot: GatewayBoot, now: int) -> LiveApproval:
        return LiveApproval(
            pins=(pin,),
            accepted_images=images,
            approved=True,
            route_digest=expected_route_digest,
        )

    return check


def test_route_digest_validation_and_no_plaintext_persisted() -> None:
    d1 = route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, 500)
    d2 = route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, 500)
    assert d1 == d2
    assert d1 == booking_route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, 500)
    with pytest.raises(RunRefused):
        route_digest("a"*65, _HIDDEN_MODEL, _REVISION, 500)
    assert len(d1) == 64
    assert d1 != route_digest("other-provider", _HIDDEN_MODEL, _REVISION, 500)
    assert d1 != route_digest(_PROVIDER, _HIDDEN_MODEL, "rev-2", 500)
    assert d1 != route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, 501)

    for bad_model in ("trustedrouter/efficient", "", "synthetic/other", None, 123):
        with pytest.raises(RunRefused):
            route_digest(_PROVIDER, bad_model, _REVISION, 500)  # type: ignore[arg-type]

    for bad_max in (True, False, 0, -1, (1 << 53) + 1, 1.0, "500"):
        with pytest.raises(RunRefused):
            route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, bad_max)  # type: ignore[arg-type]

    for bad_tok in ("", "has space", "bad\nline", None):
        with pytest.raises(RunRefused):
            route_digest(bad_tok, _HIDDEN_MODEL, _REVISION, 500)  # type: ignore[arg-type]
        with pytest.raises(RunRefused):
            route_digest(_PROVIDER, _HIDDEN_MODEL, bad_tok, 500)  # type: ignore[arg-type]

    fx = _make_fixture()
    serialized = json.dumps(fx["manifest_value"], separators=(",", ":"), sort_keys=True)
    assert _PROVIDER not in serialized
    assert _HIDDEN_MODEL not in serialized
    assert _REVISION not in serialized
    assert fx["record_digest"] not in serialized
    assert fx["manifest_digest"] not in serialized


def test_manifest_digest_pure_and_refuses_subsecond_rounding() -> None:
    fx = _make_fixture()
    canonical = json.dumps(
        fx["manifest_value"],
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")
    assert fx["manifest_digest"] == hashlib.sha256(canonical).hexdigest()

    # Exact maximum count (60) stays within MAX_MANIFEST_BYTES and resolves cleanly.
    fx60 = _make_fixture(quantity=60, seed=2)
    r60 = ManifestResolver(
        store=fx60["store"],
        scope=fx60["scope"],
        expected_digest=fx60["manifest_digest"],
        clock=lambda tx: _CREATE_NOW,
        check_live=_live_ok(fx60["pin"], fx60["route_digest"]),
    )
    tx60 = _FakeTx(1, copy.deepcopy(fx60["store"].entities))
    assert r60(tx60, fx60["job"], fx60["shape"], fx60["record_digest"]) == fx60["plan"]

    for field_name in ("allow_from", "allow_until", "close_from", "assignment_until"):
        base_dt = getattr(fx["plan"], field_name)
        subsec_plan = replace(fx["plan"], **{field_name: base_dt.replace(microsecond=1)})
        with pytest.raises(RunRefused):
            manifest_digest(
                job=fx["job"],
                shape=fx["shape"],
                create=fx["create"],
                pin=fx["pin"],
                plan=subsec_plan,
                sequence=fx["sequence"],
                route_digest=fx["route_digest"],
            )

    non_utc = dt.datetime.fromtimestamp(_ALLOW_FROM, dt.timezone(dt.timedelta(hours=1)))
    bad_tz_plan = replace(fx["plan"], allow_from=non_utc)
    with pytest.raises(RunRefused):
        manifest_value(
            job=fx["job"],
            shape=fx["shape"],
            create=fx["create"],
            pin=fx["pin"],
            plan=bad_tz_plan,
            sequence=fx["sequence"],
            route_digest=fx["route_digest"],
        )


def test_manifest_value_refuses_invalid_terms_and_bool_types() -> None:
    fx = _make_fixture()

    for bad_seq in (True, False, 0, -1, 1 << 64, "1"):
        with pytest.raises(RunRefused):
            manifest_digest(
                job=fx["job"],
                shape=fx["shape"],
                create=fx["create"],
                pin=fx["pin"],
                plan=fx["plan"],
                sequence=bad_seq,  # type: ignore[arg-type]
                route_digest=fx["route_digest"],
            )

    resume_query = Query(_OWNER, _BOOT_ID, _CREATE_EXPIRES, _NONCE, "resume", 1)
    with pytest.raises(RunRefused):
        manifest_value(
            job=fx["job"],
            shape=fx["shape"],
            create=resume_query,
            pin=fx["pin"],
            plan=fx["plan"],
            sequence=1,
            route_digest=fx["route_digest"],
        )

    other_pin = Pin(_OTHER_BOOT_ID, fx["kid"], _IMAGE, _PIN_VALID_UNTIL)
    with pytest.raises(RunRefused):
        manifest_value(
            job=fx["job"],
            shape=fx["shape"],
            create=fx["create"],
            pin=other_pin,
            plan=fx["plan"],
            sequence=1,
            route_digest=fx["route_digest"],
        )

    short_pin = Pin(_BOOT_ID, fx["kid"], _IMAGE, _CREATE_EXPIRES - 1)
    with pytest.raises(RunRefused):
        manifest_value(
            job=fx["job"],
            shape=fx["shape"],
            create=fx["create"],
            pin=short_pin,
            plan=fx["plan"],
            sequence=1,
            route_digest=fx["route_digest"],
        )

    past_deadline = replace(fx["plan"], assignment_until=_utc(_WORK_DEADLINE + 1))
    with pytest.raises(RunRefused):
        manifest_value(
            job=fx["job"],
            shape=fx["shape"],
            create=fx["create"],
            pin=fx["pin"],
            plan=past_deadline,
            sequence=1,
            route_digest=fx["route_digest"],
        )

    with pytest.raises(RunRefused):
        manifest_value(
            job=fx["job"],
            shape=fx["shape"],
            create=fx["create"],
            pin=fx["pin"],
            plan=fx["plan"],
            sequence=1,
            route_digest="0" * 64,
        )


def test_resolver_refuses_changed_and_extra_manifest_members() -> None:
    fx = _make_fixture()
    resolver = ManifestResolver(
        store=fx["store"],
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=lambda tx: _CREATE_NOW,
        check_live=_live_ok(fx["pin"], fx["route_digest"]),
    )
    tx = _FakeTx(1, copy.deepcopy(fx["store"].entities))
    assert resolver(tx, fx["job"], fx["shape"], fx["record_digest"]) == fx["plan"]

    mutations: list[Any] = [
        lambda m: m.__setitem__("extra", 1),
        lambda m: m.__setitem__("manifest_digest", fx["manifest_digest"]),
        lambda m: m["shape"].__setitem__("extra", "x"),
        lambda m: m["create"].__setitem__("extra", 2),
        lambda m: m["pin"].__setitem__("extra", "y"),
        lambda m: m["plan"].__setitem__("extra", 3),
        lambda m: m.pop("sequence"),
        lambda m: m["plan"].pop("account"),
        lambda m: m.__setitem__("v", 2),
        lambda m: m.__setitem__("v", True),
        lambda m: m.__setitem__("sequence", True),
        lambda m: m.__setitem__("sequence", 2),
        lambda m: m.__setitem__("generation", True),
        lambda m: m.__setitem__("route_digest", "3" * 64),
        lambda m: m["create"].__setitem__("nonce", "9" * 32),
        lambda m: m["pin"].__setitem__("valid_until", _PIN_VALID_UNTIL - 1),
        lambda m: m["plan"].__setitem__("unit_maximum", fx["unit_maximum"] + 1),
        lambda m: m["plan"].__setitem__("allow_from", float(_ALLOW_FROM)),
        lambda m: m["plan"].__setitem__("references", tuple(m["plan"]["references"])),
        lambda m: m["plan"]["references"].__setitem__(0, "4" * 64),
    ]
    for mutate in mutations:
        tampered = copy.deepcopy(fx["manifest_value"])
        mutate(tampered)
        store = _FakeStore()
        store.put(MANIFEST_KIND, f"{_OWNER}:{_BATCH_ID}", tampered)
        store.put(GATEWAY_BOOT_KIND, fx["kid"], fx["boot"])
        bad_resolver = ManifestResolver(
            store=store,
            scope=fx["scope"],
            expected_digest=fx["manifest_digest"],
            clock=lambda tx: _CREATE_NOW,
            check_live=_live_ok(fx["pin"], fx["route_digest"]),
        )
        attempt_tx = _FakeTx(1, copy.deepcopy(store.entities))
        with pytest.raises(RunRefused):
            bad_resolver(attempt_tx, fx["job"], fx["shape"], fx["record_digest"])

    # Even if controller commitment is recomputed to another valid manifest,
    # a mismatched commitment against the stored manifest is refused.
    other_digest = hashlib.sha256(b"other-manifest").hexdigest()
    wrong_commit = ManifestResolver(
        store=fx["store"],
        scope=fx["scope"],
        expected_digest=other_digest,
        clock=lambda tx: _CREATE_NOW,
        check_live=_live_ok(fx["pin"], fx["route_digest"]),
    )
    with pytest.raises(RunRefused):
        wrong_commit(tx, fx["job"], fx["shape"], fx["record_digest"])


def test_resolver_never_echoes_and_enforces_caller_scope() -> None:
    fx = _make_fixture()
    resolver = ManifestResolver(
        store=fx["store"],
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=lambda tx: _CREATE_NOW,
        check_live=_live_ok(fx["pin"], fx["route_digest"]),
    )
    tx = _FakeTx(1, copy.deepcopy(fx["store"].entities))

    # Wrong record_digest passed by caller must be refused (recomputed from stored terms).
    wrong_record = ("a" if fx["record_digest"][0] != "a" else "b") + fx["record_digest"][1:]
    with pytest.raises(RunRefused):
        resolver(tx, fx["job"], fx["shape"], wrong_record)

    # Caller scope mismatches against authenticated manifest.
    mismatched_scopes = [
        replace(fx["scope"], authority="9" * 64),
        replace(fx["scope"], unit_maximum=fx["unit_maximum"] + 1),
        replace(fx["scope"], boot_id=_OTHER_BOOT_ID),
        replace(fx["scope"], sequence=2),
        replace(fx["scope"], run_starts_at=_ALLOW_FROM + 1),
    ]
    for bad_scope in mismatched_scopes:
        scoped_resolver = ManifestResolver(
            store=fx["store"],
            scope=bad_scope,
            expected_digest=fx["manifest_digest"],
            clock=lambda tx: _CREATE_NOW,
            check_live=_live_ok(fx["pin"], fx["route_digest"]),
        )
        with pytest.raises(RunRefused):
            scoped_resolver(tx, bad_scope.job, bad_scope.shape, fx["record_digest"])

    # Closed allow window or inactive run refused.
    for bad_now in (_STARTS_AT - 1, _ALLOW_UNTIL, _WORK_DEADLINE):
        timed_resolver = ManifestResolver(
            store=fx["store"],
            scope=fx["scope"],
            expected_digest=fx["manifest_digest"],
            clock=lambda tx, t=bad_now: t,
            check_live=_live_ok(fx["pin"], fx["route_digest"]),
        )
        with pytest.raises(RunRefused):
            timed_resolver(tx, fx["job"], fx["shape"], fx["record_digest"])

    # CreatorScope strict bool and count <= 60 bounds.
    with pytest.raises(RunRefused):
        CreatorScope(
            job=fx["job"],
            shape=fx["shape"],
            authority=_AUTHORITY,
            unit_maximum=True,  # type: ignore[arg-type]
            boot_id=_BOOT_ID,
            sequence=1,
            run_starts_at=_STARTS_AT,
        )
    over_shape = Shape("phase-1", "s1", 128, 64, 0, "")
    over_body = _managed_body_bytes(over_shape.job, 61, over_shape.text_bytes, over_shape.max_tokens)
    over_job = Job(fx["binding"], _BATCH_ID, "managed", 61, over_body)
    with pytest.raises(RunRefused):
        CreatorScope(
            job=over_job,
            shape=over_shape,
            authority=_AUTHORITY,
            unit_maximum=10,
            boot_id=_BOOT_ID,
            sequence=1,
            run_starts_at=_STARTS_AT,
        )


def test_gateway_boot_and_live_roster_checks() -> None:
    fx = _make_fixture()
    other_jwk, other_kid = _make_jwk_and_kid(99)
    base_boot: GatewayBoot = fx["boot"]

    bad_boots: list[Any] = [
        None,
        _mutated_boot(base_boot, verified=False),
        _mutated_boot(base_boot, verified=1),
        _mutated_boot(base_boot, attestation_kind="non-gcp"),
        _mutated_boot(base_boot, kid=other_kid),
        _mutated_boot(base_boot, jwk=other_jwk),
        _mutated_boot(base_boot, image_digest=_OTHER_IMAGE),
        _mutated_boot(base_boot, expires_at=_CREATE_NOW),
        _mutated_boot(base_boot, expires_at=_CREATE_NOW - 1),
        _mutated_boot(base_boot, expires_at=None),
        _mutated_boot(base_boot, expires_at=True),
        _mutated_boot(base_boot, expires_at="2030-01-01T00:00:00"),
    ]
    for bad_boot in bad_boots:
        store = _FakeStore()
        store.put(MANIFEST_KIND, f"{_OWNER}:{_BATCH_ID}", fx["manifest_value"])
        if bad_boot is not None:
            store.put(GATEWAY_BOOT_KIND, fx["kid"], bad_boot)
        resolver = ManifestResolver(
            store=store,
            scope=fx["scope"],
            expected_digest=fx["manifest_digest"],
            clock=lambda tx: _CREATE_NOW,
            check_live=_live_ok(fx["pin"], fx["route_digest"]),
        )
        tx = _FakeTx(1, copy.deepcopy(store.entities))
        with pytest.raises(RunRefused):
            resolver(tx, fx["job"], fx["shape"], fx["record_digest"])

    # Exact Pin roster validity and live approval checks.
    altered_pin = Pin(_BOOT_ID, fx["kid"], _IMAGE, _PIN_VALID_UNTIL - 1)
    bad_callbacks: list[Any] = [
        lambda tx, m, b, n: None,
        lambda tx, m, b, n: LiveApproval(
            pins=(fx["pin"],),
            accepted_images=frozenset({_IMAGE}),
            approved=False,
            route_digest=fx["route_digest"],
        ),
        lambda tx, m, b, n: LiveApproval(
            pins=(altered_pin,),
            accepted_images=frozenset({_IMAGE}),
            approved=True,
            route_digest=fx["route_digest"],
        ),
        lambda tx, m, b, n: LiveApproval(
            pins=(),
            accepted_images=frozenset({_IMAGE}),
            approved=True,
            route_digest=fx["route_digest"],
        ),
        lambda tx, m, b, n: LiveApproval(
            pins=(fx["pin"],),
            accepted_images=frozenset({_OTHER_IMAGE}),
            approved=True,
            route_digest=fx["route_digest"],
        ),
    ]
    for callback in bad_callbacks:
        resolver = ManifestResolver(
            store=fx["store"],
            scope=fx["scope"],
            expected_digest=fx["manifest_digest"],
            clock=lambda tx: _CREATE_NOW,
            check_live=callback,
        )
        tx = _FakeTx(1, copy.deepcopy(fx["store"].entities))
        with pytest.raises(RunRefused):
            resolver(tx, fx["job"], fx["shape"], fx["record_digest"])

    # LiveApproval rejects non-bool approved and duplicate roster entries.
    with pytest.raises(RunRefused):
        LiveApproval(
            pins=(fx["pin"],),
            accepted_images=frozenset({_IMAGE}),
            approved=1,  # type: ignore[arg-type]
            route_digest=fx["route_digest"],
        )
    dup_kid_pin = Pin(_OTHER_BOOT_ID, fx["kid"], _IMAGE, _PIN_VALID_UNTIL)
    with pytest.raises(RunRefused):
        LiveApproval(
            pins=(fx["pin"], dup_kid_pin),
            accepted_images=frozenset({_IMAGE}),
            approved=True,
            route_digest=fx["route_digest"],
        )


def test_changed_live_policy_and_repeated_transaction_reads() -> None:
    fx = _make_fixture()
    live_state: dict[str, Any] = {
        "pins": (fx["pin"],),
        "images": frozenset({_IMAGE}),
        "approved": True,
        "expected_route": fx["route_digest"],
        "calls": [],
    }

    def check_live(tx: Any, manifest: Manifest, boot: GatewayBoot, now: int) -> LiveApproval:
        live_state["calls"].append((tx.tx_id, manifest.manifest_digest, now))
        return LiveApproval(
            pins=live_state["pins"],
            accepted_images=live_state["images"],
            approved=live_state["approved"],
            route_digest=live_state["expected_route"],
        )

    resolver = ManifestResolver(
        store=fx["store"],
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=lambda tx: _CREATE_NOW,
        check_live=check_live,
    )

    tx1 = _FakeTx(1, copy.deepcopy(fx["store"].entities))
    tx2 = _FakeTx(2, copy.deepcopy(fx["store"].entities))
    assert resolver(tx1, fx["job"], fx["shape"], fx["record_digest"]) == fx["plan"]
    assert resolver(tx2, fx["job"], fx["shape"], fx["record_digest"]) == fx["plan"]

    # Both manifest and GatewayBoot were freshly re-read in every tx (no caching).
    manifest_reads = [r for r in fx["store"].reads if r[1] == MANIFEST_KIND]
    boot_reads = [r for r in fx["store"].reads if r[1] == GATEWAY_BOOT_KIND]
    assert [r[0] for r in manifest_reads] == [1, 2]
    assert [r[0] for r in boot_reads] == [1, 2]
    assert [c[0] for c in live_state["calls"]] == [1, 2]

    # Live policy rotates route digest -> matching stored hashes alone cannot approve.
    live_state["expected_route"] = route_digest(_PROVIDER, _HIDDEN_MODEL, "rev-rotated", 500)
    tx3 = _FakeTx(3, copy.deepcopy(fx["store"].entities))
    with pytest.raises(RunRefused):
        resolver(tx3, fx["job"], fx["shape"], fx["record_digest"])
    assert len(live_state["calls"]) == 3

    # Restore route, then revoke image from live accepted_images -> refused.
    live_state["expected_route"] = fx["route_digest"]
    live_state["images"] = frozenset({_OTHER_IMAGE})
    tx4 = _FakeTx(4, copy.deepcopy(fx["store"].entities))
    with pytest.raises(RunRefused):
        resolver(tx4, fx["job"], fx["shape"], fx["record_digest"])

    # Restore image, then clock regresses mid-attempt -> refused.
    live_state["images"] = frozenset({_IMAGE})
    samples = iter((_CREATE_NOW + 5, _CREATE_NOW + 4))
    regressing = ManifestResolver(
        store=fx["store"],
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=lambda tx: next(samples),
        check_live=check_live,
    )
    tx5 = _FakeTx(5, copy.deepcopy(fx["store"].entities))
    with pytest.raises(RunRefused):
        regressing(tx5, fx["job"], fx["shape"], fx["record_digest"])


@pytest.mark.parametrize("trial", ["success", "revoke", "short_pin", "different_boot", "different_sequence", "changed_start"])
def test_reserve_ready_retry_and_new_process_confirm_after_create_query_expiry(
    trial: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = _make_fixture(pin_valid_until=_CREATE_NOW + 29 if trial == "short_pin" else _PIN_VALID_UNTIL)
    store: _FakeStore = fx["store"]
    binding: Binding = fx["binding"]
    job: Job = fx["job"]
    shape: Shape = fx["shape"]
    limits = Limits(max_accepted_items=100, max_outstanding_jobs=10, max_outstanding_bytes=1 << 20)
    policy = Policy(binding, _STARTS_AT, _SUBMIT_DEADLINE, limits, permission_seconds=30)
    run_state = RunState(binding, _STARTS_AT, _SUBMIT_DEADLINE, limits, permission_seconds=30)
    slot = Slot(binding, "managed", job.quantity, shape, None)

    store.put(_KINDS[Policy], _OWNER, {"v": 1, "value": asdict(policy)})
    store.put(_KINDS[Binding], _OWNER, {"v": 1, "value": asdict(binding)})
    store.put(
        _KINDS[WorkspaceHistory],
        _workspace_run(binding),
        {"v": 1, "value": asdict(WorkspaceHistory(binding))},
    )
    store.put(_KINDS[RunState], _scope(binding), {"v": 1, "value": asdict(run_state)})
    store.put(
        _KINDS[WorkspaceRole],
        _WORKSPACE,
        {"v": 1, "value": asdict(WorkspaceRole(binding, active=True))},
    )
    store.put(_KINDS[Slot], f"{_scope(binding)}:{shape.job}", {"v": 1, "value": asdict(slot)})
    store.put("api_key_lookup", _OWNER, {"key_id": _ACCOUNT})
    store.put(
        "api_key",
        _ACCOUNT,
        ApiKey(
            _ACCOUNT, "", "", _OWNER,
            name="synthetic", label="test", workspace_id=_WORKSPACE, creator_user_id=_USER_ID,
            scopes=[BATCH_SCOPE], batch_restriction=BATCH_RESTRICTION, python_admission_only=True,
            expires_at=_utc(_WORK_DEADLINE).isoformat(),
        ),
    )
    store.put("workspace", _WORKSPACE, Workspace(
        id=_WORKSPACE, name="fixture", owner_user_id=_USER_ID, batch_restriction=BATCH_RESTRICTION,
    ))
    store.put("user", _USER_ID, User(_USER_ID, None))

    now_box = {"t": _CREATE_NOW}
    live_box: dict[str, Any] = {
        "approved": True,
        "route_digest": fx["route_digest"],
        "tx_ids": [],
    }
    trusted_job = fx["job"]
    trusted_shape = fx["shape"]
    trusted_frame = fx["record_digest"]
    trusted_plan = fx["plan"]
    verify_tx_ids: list[int] = []

    def clock(tx: Any) -> int:
        return now_box["t"]

    def check_live(tx: Any, manifest: Manifest, boot: GatewayBoot, now: int) -> LiveApproval:
        if trial == "revoke" and live_box["tx_ids"]:
            live_box["approved"] = False
        live_box["tx_ids"].append(tx.tx_id)
        return LiveApproval(
            pins=(fx["pin"],),
            accepted_images=frozenset({_IMAGE}),
            approved=live_box["approved"],
            route_digest=live_box["route_digest"],
        )

    def verify_original(
        tx: Any, cand_job: Job, cand_shape: Shape, frame: str
    ) -> ReadyPlan | None:
        verify_tx_ids.append(tx.tx_id)
        if cand_job == trusted_job and cand_shape == trusted_shape and frame == trusted_frame:
            return trusted_plan
        return None

    def fake_prepare(
        tx: _FakeTx, pt: Any, *, plan: ReadyPlan, valid_from: dt.datetime, valid_until: dt.datetime
    ) -> None:
        tx.ready_prepared[(plan.budget.owner, plan.budget.batch)] = plan

    def fake_confirm(
        tx: _FakeTx, pt: Any, *, plan: ReadyPlan, valid_from: dt.datetime, valid_until: dt.datetime
    ) -> bool:
        return store.ready.get((plan.budget.owner, plan.budget.batch)) == plan

    def fake_write(
        tx: _FakeTx,
        pt: Any,
        run: Any,
        updated_slot: Slot,
        admission: PinnedAdmission,
        now: int,
        batch: str,
    ) -> None:
        prefix = _scope(run.binding)
        tx.pending[(_KINDS[type(run)], prefix)] = {"v": 1, "value": asdict(run)}
        tx.pending[(_KINDS[Slot], f"{prefix}:{updated_slot.shape.job}")] = {
            "v": 1,
            "value": asdict(updated_slot),
        }
        tx.pending[(_KINDS[PinnedAdmission], batch)] = {"v": 2, "value": asdict(admission)}

    monkeypatch.setattr(batch_creator.sealed_ready, "prepare", fake_prepare)
    monkeypatch.setattr(batch_creator.sealed_ready, "confirm_ready", fake_confirm)
    monkeypatch.setattr(batch_creator, "_write_admission", fake_write)

    runs = BatchRuns(store, _WORKSPACE, _OWNER, clock)
    # Issue live 30s permission covering creation and later confirmation.
    runs.issue(binding, _BOOT_ID, 1, _CREATE_NOW + 30)
    # Force one Spanner retry abort so reserve_ready executes two attempts.
    store.abort_remaining = 1
    create_resolver = ManifestResolver(
        store=store,
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=clock,
        check_live=check_live,
    )
    if trial == "changed_start":
        create_resolver = replace(create_resolver, scope=replace(fx["scope"], run_starts_at=_STARTS_AT - 1))

    def submit():
        return batch_manifest.admit(
            runs, create_resolver, record_digest=fx["record_digest"],
            authenticated_boot=_OTHER_BOOT_ID if trial == "different_boot" else _BOOT_ID,
            sequence=2 if trial == "different_sequence" else 1, pt=object(), confirm=False,
            verify_original=verify_original,
        )

    if trial != "success":
        before = copy.deepcopy(store.entities)
        writes = len(store.writes)
        transactions = store._next_tx
        with pytest.raises(RunRefused):
            submit()
        if trial in ("different_boot", "different_sequence"):
            assert store._next_tx == transactions
        assert store.entities == before and len(store.writes) == writes and not store.ready
        if trial == "revoke":
            assert len(set(live_box["tx_ids"])) == 2 and store.abort_remaining == 0
            assert len(verify_tx_ids) == 1
        else:
            assert not live_box["tx_ids"]
            assert not verify_tx_ids
        return
    created = submit()
    assert type(created) is PinnedAdmission
    assert created.record_digest == fx["record_digest"]
    # Manifest and GatewayBoot were read on BOTH creation transaction attempts.
    create_manifest_txs = [r[0] for r in store.reads if r[1] == MANIFEST_KIND]
    create_boot_txs = [r[0] for r in store.reads if r[1] == GATEWAY_BOOT_KIND]
    assert len(create_manifest_txs) == 2
    assert len(set(create_manifest_txs)) == 2
    assert create_manifest_txs == create_boot_txs == live_box["tx_ids"] == verify_tx_ids

    # Advance past original create Query expiration (_CREATE_EXPIRES = ...025 < ...035)
    # while original permission remains live (...035 < ...040), and simulate a new
    # process reading the EXACT SAME durable manifest row.
    now_box["t"] = _CONFIRM_NOW
    assert now_box["t"] > fx["create"].expires_at

    writes_before_confirm = len(store.writes)
    fresh_runs = BatchRuns(store, _WORKSPACE, _OWNER, clock)
    fresh_resolver = ManifestResolver(
        store=store,
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=clock,
        check_live=check_live,
    )
    confirmed = batch_manifest.admit(
        fresh_runs, fresh_resolver, record_digest=fx["record_digest"],
        authenticated_boot=_BOOT_ID, sequence=1, pt=object(), confirm=True,
        verify_original=verify_original,
    )
    assert confirmed == created
    assert len(store.writes) == writes_before_confirm
    assert len([r for r in store.reads if r[1] == MANIFEST_KIND]) == 3
    assert len(verify_tx_ids) == 3

    # Original expired create query must NEVER grant permission once live approval is off.
    live_box["approved"] = False
    with pytest.raises(RunRefused):
        batch_manifest.admit(
            fresh_runs, fresh_resolver, record_digest=fx["record_digest"],
            authenticated_boot=_BOOT_ID, sequence=1, pt=object(), confirm=True,
            verify_original=verify_original,
        )
    assert len(store.writes) == writes_before_confirm

    # Original expired create query also cannot rescue an expired permission window.
    live_box["approved"] = True
    now_box["t"] = _CREATE_NOW + 30
    with pytest.raises(RunRefused):
        batch_manifest.admit(
            fresh_runs, fresh_resolver, record_digest=fx["record_digest"],
            authenticated_boot=_BOOT_ID, sequence=1, pt=object(), confirm=True,
            verify_original=verify_original,
        )
    assert len(store.writes) == writes_before_confirm


@pytest.mark.parametrize("before,after", [(0,0),(-1,0),(-1,-2)])
def test_original_roster_must_still_be_live(before, after):
    fx = _make_fixture(pin_valid_until=_CREATE_EXPIRES + 2)
    pin = fx["pin"]
    times = iter((pin.valid_until + before, pin.valid_until + after))
    resolver = ManifestResolver(
        store=fx["store"], scope=fx["scope"], expected_digest=fx["manifest_digest"],
        clock=lambda tx: next(times), check_live=_live_ok(pin, fx["route_digest"]),
    )
    tx = _FakeTx(1, copy.deepcopy(fx["store"].entities))
    with pytest.raises(RunRefused):
        resolver(tx, fx["job"], fx["shape"], fx["record_digest"])


def test_registered_image_must_match_even_when_both_are_approved() -> None:
    fx = _make_fixture()
    store = fx["store"]
    store.put(GATEWAY_BOOT_KIND, fx["kid"], _mutated_boot(fx["boot"], image_digest=_OTHER_IMAGE))
    resolver = ManifestResolver(
        store, fx["scope"], fx["manifest_digest"], lambda tx: _CREATE_NOW,
        _live_ok(fx["pin"], fx["route_digest"], frozenset({_IMAGE, _OTHER_IMAGE})),
    )
    with pytest.raises(RunRefused):
        resolver(_FakeTx(1, copy.deepcopy(store.entities)), fx["job"], fx["shape"], fx["record_digest"])


def test_expired_roster_stops_before_live_approval() -> None:
    fx = _make_fixture(pin_valid_until=_CREATE_EXPIRES + 2)
    def unexpected(*args):
        pytest.fail("approval requested after pin expiry")
    resolver = ManifestResolver(
        fx["store"], fx["scope"], fx["manifest_digest"], lambda tx: fx["pin"].valid_until, unexpected,
    )
    with pytest.raises(RunRefused):
        resolver(_FakeTx(1, copy.deepcopy(fx["store"].entities)), fx["job"], fx["shape"], fx["record_digest"])


def _make_admit_harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fx = _make_fixture()
    store: _FakeStore = fx["store"]
    binding: Binding = fx["binding"]
    job: Job = fx["job"]
    shape: Shape = fx["shape"]
    limits = Limits(max_accepted_items=100, max_outstanding_jobs=10, max_outstanding_bytes=1 << 20)
    policy = Policy(binding, _STARTS_AT, _SUBMIT_DEADLINE, limits, permission_seconds=30)
    run_state = RunState(binding, _STARTS_AT, _SUBMIT_DEADLINE, limits, permission_seconds=30)
    slot = Slot(binding, "managed", job.quantity, shape, None)

    store.put(_KINDS[Policy], _OWNER, {"v": 1, "value": asdict(policy)})
    store.put(_KINDS[Binding], _OWNER, {"v": 1, "value": asdict(binding)})
    store.put(
        _KINDS[WorkspaceHistory],
        _workspace_run(binding),
        {"v": 1, "value": asdict(WorkspaceHistory(binding))},
    )
    store.put(_KINDS[RunState], _scope(binding), {"v": 1, "value": asdict(run_state)})
    store.put(
        _KINDS[WorkspaceRole],
        _WORKSPACE,
        {"v": 1, "value": asdict(WorkspaceRole(binding, active=True))},
    )
    store.put(_KINDS[Slot], f"{_scope(binding)}:{shape.job}", {"v": 1, "value": asdict(slot)})
    store.put("api_key_lookup", _OWNER, {"key_id": _ACCOUNT})
    store.put(
        "api_key",
        _ACCOUNT,
        ApiKey(
            _ACCOUNT, "", "", _OWNER,
            name="synthetic", label="test", workspace_id=_WORKSPACE, creator_user_id=_USER_ID,
            scopes=[BATCH_SCOPE], batch_restriction=BATCH_RESTRICTION, python_admission_only=True,
            expires_at=_utc(_WORK_DEADLINE).isoformat(),
        ),
    )
    store.put("workspace", _WORKSPACE, Workspace(
        id=_WORKSPACE, name="fixture", owner_user_id=_USER_ID, batch_restriction=BATCH_RESTRICTION,
    ))
    store.put("user", _USER_ID, User(_USER_ID, None))

    def fake_prepare(
        tx: _FakeTx, pt: Any, *, plan: ReadyPlan, valid_from: dt.datetime, valid_until: dt.datetime
    ) -> None:
        tx.ready_prepared[(plan.budget.owner, plan.budget.batch)] = plan

    def fake_confirm(
        tx: _FakeTx, pt: Any, *, plan: ReadyPlan, valid_from: dt.datetime, valid_until: dt.datetime
    ) -> bool:
        return store.ready.get((plan.budget.owner, plan.budget.batch)) == plan

    def fake_write(
        tx: _FakeTx,
        pt: Any,
        run: Any,
        updated_slot: Slot,
        admission: PinnedAdmission,
        now: int,
        batch: str,
    ) -> None:
        prefix = _scope(run.binding)
        tx.pending[(_KINDS[type(run)], prefix)] = {"v": 1, "value": asdict(run)}
        tx.pending[(_KINDS[Slot], f"{prefix}:{updated_slot.shape.job}")] = {
            "v": 1,
            "value": asdict(updated_slot),
        }
        tx.pending[(_KINDS[PinnedAdmission], batch)] = {"v": 2, "value": asdict(admission)}

    monkeypatch.setattr(batch_creator.sealed_ready, "prepare", fake_prepare)
    monkeypatch.setattr(batch_creator.sealed_ready, "confirm_ready", fake_confirm)
    monkeypatch.setattr(batch_creator, "_write_admission", fake_write)

    expected_route = route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, fx["unit_maximum"])
    now_box = {"t": _CREATE_NOW}
    live_box: dict[str, Any] = {
        "approved": True,
        "route_digest": expected_route,
        "tx_ids": [],
    }

    def clock(tx: Any) -> int:
        return now_box["t"]

    def check_live(tx: Any, manifest: Manifest, boot: GatewayBoot, now: int) -> LiveApproval:
        live_box["tx_ids"].append(tx.tx_id)
        return LiveApproval(
            pins=(fx["pin"],),
            accepted_images=frozenset({_IMAGE}),
            approved=live_box["approved"],
            route_digest=live_box["route_digest"],
        )

    runs = BatchRuns(store, _WORKSPACE, _OWNER, clock)
    runs.issue(binding, _BOOT_ID, 1, _CREATE_NOW + 30)
    resolver = ManifestResolver(
        store=store,
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=clock,
        check_live=check_live,
    )
    return {
        "fx": fx,
        "store": store,
        "runs": runs,
        "resolver": resolver,
        "clock": clock,
        "check_live": check_live,
        "now_box": now_box,
        "live_box": live_box,
        "expected_route": expected_route,
    }


def test_live_approval_route_digest_validation_and_resolution() -> None:
    fx = _make_fixture()
    expected_route = route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, fx["unit_maximum"])
    assert expected_route == fx["route_digest"]

    with pytest.raises(TypeError):
        LiveApproval(  # type: ignore[call-arg]
            pins=(fx["pin"],),
            accepted_images=frozenset({_IMAGE}),
            approved=True,
        )

    malformed_digests: tuple[Any, ...] = (
        None,
        "",
        "0" * 64,
        "a" * 63,
        "a" * 65,
        "A" * 64,
        "g" * 64,
        b"a" * 64,
        123,
        True,
    )
    for bad_digest in malformed_digests:
        with pytest.raises(RunRefused):
            LiveApproval(
                pins=(fx["pin"],),
                accepted_images=frozenset({_IMAGE}),
                approved=True,
                route_digest=bad_digest,
            )

        bad_resolver = ManifestResolver(
            store=fx["store"],
            scope=fx["scope"],
            expected_digest=fx["manifest_digest"],
            clock=lambda tx: _CREATE_NOW,
            check_live=lambda tx, m, b, n, d=bad_digest: LiveApproval(
                pins=(fx["pin"],),
                accepted_images=frozenset({_IMAGE}),
                approved=True,
                route_digest=d,
            ),
        )
        tx = _FakeTx(1, copy.deepcopy(fx["store"].entities))
        with pytest.raises(RunRefused):
            bad_resolver(tx, fx["job"], fx["shape"], fx["record_digest"])

    # LiveApproval with unset or malformed route_digest slot is refused in _resolve.
    for slot_value in (..., None, "", "0" * 64, "A" * 64):
        def make_incomplete(tx: Any, m: Manifest, b: GatewayBoot, n: int, val: Any = slot_value) -> LiveApproval:
            obj = object.__new__(LiveApproval)
            object.__setattr__(obj, "pins", (fx["pin"],))
            object.__setattr__(obj, "accepted_images", frozenset({_IMAGE}))
            object.__setattr__(obj, "approved", True)
            if val is not ...:
                object.__setattr__(obj, "route_digest", val)
            return obj

        incomplete_resolver = ManifestResolver(
            store=fx["store"],
            scope=fx["scope"],
            expected_digest=fx["manifest_digest"],
            clock=lambda tx: _CREATE_NOW,
            check_live=make_incomplete,
        )
        tx = _FakeTx(1, copy.deepcopy(fx["store"].entities))
        with pytest.raises(RunRefused):
            incomplete_resolver(tx, fx["job"], fx["shape"], fx["record_digest"])

    # Wrong live route or price commitment refused even with acceptable roster and stored commitment.
    wrong_routes = (
        route_digest(_PROVIDER, _HIDDEN_MODEL, "rev-other", fx["unit_maximum"]),
        route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, fx["unit_maximum"] + 1),
    )
    for wrong_route in wrong_routes:
        wrong_resolver = ManifestResolver(
            store=fx["store"],
            scope=fx["scope"],
            expected_digest=fx["manifest_digest"],
            clock=lambda tx: _CREATE_NOW,
            check_live=_live_ok(fx["pin"], wrong_route),
        )
        tx = _FakeTx(1, copy.deepcopy(fx["store"].entities))
        with pytest.raises(RunRefused):
            wrong_resolver(tx, fx["job"], fx["shape"], fx["record_digest"])

    # Independent expected route digest resolves cleanly.
    ok_resolver = ManifestResolver(
        store=fx["store"],
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=lambda tx: _CREATE_NOW,
        check_live=_live_ok(fx["pin"], expected_route),
    )
    tx = _FakeTx(1, copy.deepcopy(fx["store"].entities))
    assert ok_resolver(tx, fx["job"], fx["shape"], fx["record_digest"]) == fx["plan"]


def test_admit_verify_original_requirements_and_retry_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_admit_harness(monkeypatch)
    fx = env["fx"]
    store: _FakeStore = env["store"]
    runs: BatchRuns = env["runs"]
    resolver: ManifestResolver = env["resolver"]
    before = copy.deepcopy(store.entities)
    writes_before = len(store.writes)

    # verify_original is a required keyword argument for both create and confirm.
    for confirm_flag in (False, True):
        tx_before = store._next_tx
        with pytest.raises(TypeError):
            batch_manifest.admit(  # type: ignore[call-arg]
                runs,
                resolver,
                record_digest=fx["record_digest"],
                authenticated_boot=_BOOT_ID,
                sequence=1,
                pt=object(),
                confirm=confirm_flag,
            )
        assert store._next_tx == tx_before

    # Missing (None) and non-callable verifiers are refused with RunRefused before any transaction.
    for confirm_flag in (False, True):
        for bad_verifier in (None, 123, "not-callable", object()):
            tx_before = store._next_tx
            reads_before = len(store.reads)
            with pytest.raises(RunRefused):
                batch_manifest.admit(
                    runs,
                    resolver,
                    record_digest=fx["record_digest"],
                    authenticated_boot=_BOOT_ID,
                    sequence=1,
                    pt=object(),
                    confirm=confirm_flag,
                    verify_original=bad_verifier,  # type: ignore[arg-type]
                )
            assert store._next_tx == tx_before
            assert len(store.reads) == reads_before
            assert store.entities == before and len(store.writes) == writes_before and not store.ready

    class _FakeEqualPlan:
        def valid(self) -> bool:
            return True

        def __eq__(self, other: object) -> bool:
            return True

    class _SubReadyPlan(ReadyPlan):
        def __eq__(self, other: object) -> bool:
            return True

    fake_equal = _FakeEqualPlan()
    assert fake_equal == fx["plan"] and fx["plan"] == fake_equal and fake_equal.valid()
    base_plan: ReadyPlan = fx["plan"]
    sub_plan = _SubReadyPlan(
        budget=base_plan.budget,
        workspace=base_plan.workspace,
        account=base_plan.account,
        references=base_plan.references,
        allow_from=base_plan.allow_from,
        allow_until=base_plan.allow_until,
        close_from=base_plan.close_from,
        assignment_until=base_plan.assignment_until,
    )
    assert isinstance(sub_plan, ReadyPlan) and type(sub_plan) is not ReadyPlan
    assert sub_plan == base_plan and base_plan == sub_plan

    bad_plan = replace(base_plan, allow_until=_utc(_ALLOW_FROM - 1))
    assert type(bad_plan) is ReadyPlan and not bad_plan.valid()
    different_plan = replace(base_plan, account="key_synthetic_02")
    assert type(different_plan) is ReadyPlan and different_plan.valid() and different_plan != base_plan

    for returned in (None, fake_equal, sub_plan, bad_plan, different_plan):
        with pytest.raises(RunRefused):
            batch_manifest.admit(
                runs,
                resolver,
                record_digest=fx["record_digest"],
                authenticated_boot=_BOOT_ID,
                sequence=1,
                pt=object(),
                confirm=False,
                verify_original=lambda tx, j, s, f, res=returned: res,
            )
        assert store.entities == before and len(store.writes) == writes_before and not store.ready

    # Equal ReadyPlan instance whose valid() returns False is also refused.
    invalid_equal_copy = replace(base_plan)
    assert type(invalid_equal_copy) is ReadyPlan and invalid_equal_copy == base_plan
    real_valid = ReadyPlan.valid
    monkeypatch.setattr(
        ReadyPlan,
        "valid",
        lambda self: False if self is invalid_equal_copy else real_valid(self),
    )
    with pytest.raises(RunRefused):
        batch_manifest.admit(
            runs,
            resolver,
            record_digest=fx["record_digest"],
            authenticated_boot=_BOOT_ID,
            sequence=1,
            pt=object(),
            confirm=False,
            verify_original=lambda tx, j, s, f: invalid_equal_copy,
        )
    monkeypatch.setattr(ReadyPlan, "valid", real_valid)
    assert store.entities == before and len(store.writes) == writes_before and not store.ready

    # Changed original request on retry aborts without admitting or changing state.
    trusted: dict[str, Any] = {
        "job": fx["job"],
        "shape": fx["shape"],
        "frame": fx["record_digest"],
        "plan": base_plan,
    }
    retry_verify_txs: list[int] = []

    def retrying_verifier(tx: Any, j: Job, s: Shape, frame: str) -> ReadyPlan | None:
        retry_verify_txs.append(tx.tx_id)
        if len(retry_verify_txs) == 2:
            trusted["frame"] = "f" * 64
        if j == trusted["job"] and s == trusted["shape"] and frame == trusted["frame"]:
            return trusted["plan"]
        return None

    store.abort_remaining = 1
    with pytest.raises(RunRefused):
        batch_manifest.admit(
            runs,
            resolver,
            record_digest=fx["record_digest"],
            authenticated_boot=_BOOT_ID,
            sequence=1,
            pt=object(),
            confirm=False,
            verify_original=retrying_verifier,
        )
    assert store.abort_remaining == 0
    assert len(set(retry_verify_txs)) == 2
    assert store.entities == before and len(store.writes) == writes_before and not store.ready

    # Successful create across a retry invokes verify_original on both attempts.
    trusted["frame"] = fx["record_digest"]
    ok_verify_txs: list[int] = []

    def ok_verifier(tx: Any, j: Job, s: Shape, frame: str) -> ReadyPlan | None:
        ok_verify_txs.append(tx.tx_id)
        if j == trusted["job"] and s == trusted["shape"] and frame == trusted["frame"]:
            return trusted["plan"]
        return None

    store.abort_remaining = 1
    created = batch_manifest.admit(
        runs,
        resolver,
        record_digest=fx["record_digest"],
        authenticated_boot=_BOOT_ID,
        sequence=1,
        pt=object(),
        confirm=False,
        verify_original=ok_verifier,
    )
    assert type(created) is PinnedAdmission
    assert len(set(ok_verify_txs)) == 2

    # Fresh read-only confirmation enforces verify_original for invalid/changed originals.
    env["now_box"]["t"] = _CONFIRM_NOW
    writes_after_create = len(store.writes)
    entities_after_create = copy.deepcopy(store.entities)
    fresh_runs = BatchRuns(store, _WORKSPACE, _OWNER, env["clock"])
    fresh_resolver = ManifestResolver(
        store=store,
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=env["clock"],
        check_live=env["check_live"],
    )

    tx_before = store._next_tx
    with pytest.raises(RunRefused):
        batch_manifest.admit(
            fresh_runs,
            fresh_resolver,
            record_digest=fx["record_digest"],
            authenticated_boot=_BOOT_ID,
            sequence=1,
            pt=object(),
            confirm=True,
            verify_original=None,  # type: ignore[arg-type]
        )
    assert store._next_tx == tx_before

    for bad_res in (fake_equal, bad_plan, different_plan, None):
        with pytest.raises(RunRefused):
            batch_manifest.admit(
                fresh_runs,
                fresh_resolver,
                record_digest=fx["record_digest"],
                authenticated_boot=_BOOT_ID,
                sequence=1,
                pt=object(),
                confirm=True,
                verify_original=lambda tx, j, s, f, res=bad_res: res,
            )
        assert len(store.writes) == writes_after_create and store.entities == entities_after_create

    trusted["frame"] = "e" * 64
    with pytest.raises(RunRefused):
        batch_manifest.admit(
            fresh_runs,
            fresh_resolver,
            record_digest=fx["record_digest"],
            authenticated_boot=_BOOT_ID,
            sequence=1,
            pt=object(),
            confirm=True,
            verify_original=ok_verifier,
        )
    assert len(ok_verify_txs) == 3
    assert len(store.writes) == writes_after_create and store.entities == entities_after_create

    trusted["frame"] = fx["record_digest"]
    confirmed = batch_manifest.admit(
        fresh_runs,
        fresh_resolver,
        record_digest=fx["record_digest"],
        authenticated_boot=_BOOT_ID,
        sequence=1,
        pt=object(),
        confirm=True,
        verify_original=ok_verifier,
    )
    assert confirmed == created
    assert len(ok_verify_txs) == 4
    assert len(store.writes) == writes_after_create and store.entities == entities_after_create


def test_admit_changed_live_route_on_retry_and_fresh_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_admit_harness(monkeypatch)
    fx = env["fx"]
    store: _FakeStore = env["store"]
    runs: BatchRuns = env["runs"]
    expected_route = env["expected_route"]
    rotated_route = route_digest(_PROVIDER, _HIDDEN_MODEL, "rev-rotated", fx["unit_maximum"])
    repriced_route = route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, fx["unit_maximum"] + 1)

    trusted_job = fx["job"]
    trusted_shape = fx["shape"]
    trusted_frame = fx["record_digest"]
    trusted_plan = fx["plan"]

    def verify_original(tx: Any, j: Job, s: Shape, frame: str) -> ReadyPlan | None:
        if j == trusted_job and s == trusted_shape and frame == trusted_frame:
            return trusted_plan
        return None

    retry_live_txs: list[int] = []

    def retry_check_live(tx: Any, manifest: Manifest, boot: GatewayBoot, now: int) -> LiveApproval:
        if retry_live_txs:
            env["live_box"]["route_digest"] = rotated_route
        retry_live_txs.append(tx.tx_id)
        return LiveApproval(
            pins=(fx["pin"],),
            accepted_images=frozenset({_IMAGE}),
            approved=True,
            route_digest=env["live_box"]["route_digest"],
        )

    retry_resolver = replace(env["resolver"], check_live=retry_check_live)
    before = copy.deepcopy(store.entities)
    writes_before = len(store.writes)
    store.abort_remaining = 1
    with pytest.raises(RunRefused):
        batch_manifest.admit(
            runs,
            retry_resolver,
            record_digest=fx["record_digest"],
            authenticated_boot=_BOOT_ID,
            sequence=1,
            pt=object(),
            confirm=False,
            verify_original=verify_original,
        )
    assert store.abort_remaining == 0
    assert len(set(retry_live_txs)) == 2
    assert store.entities == before and len(store.writes) == writes_before and not store.ready

    # Restore independent expected route digest and commit across a retry.
    env["live_box"]["route_digest"] = expected_route
    store.abort_remaining = 1
    created = batch_manifest.admit(
        runs,
        env["resolver"],
        record_digest=fx["record_digest"],
        authenticated_boot=_BOOT_ID,
        sequence=1,
        pt=object(),
        confirm=False,
        verify_original=verify_original,
    )
    assert type(created) is PinnedAdmission
    assert len(set(env["live_box"]["tx_ids"])) == 2

    # Fresh read-only confirmation refuses changed route or price commitment with zero writes.
    env["now_box"]["t"] = _CONFIRM_NOW
    writes_after_create = len(store.writes)
    entities_after_create = copy.deepcopy(store.entities)
    fresh_runs = BatchRuns(store, _WORKSPACE, _OWNER, env["clock"])
    fresh_resolver = ManifestResolver(
        store=store,
        scope=fx["scope"],
        expected_digest=fx["manifest_digest"],
        clock=env["clock"],
        check_live=env["check_live"],
    )

    for changed_route in (rotated_route, repriced_route):
        env["live_box"]["route_digest"] = changed_route
        with pytest.raises(RunRefused):
            batch_manifest.admit(
                fresh_runs,
                fresh_resolver,
                record_digest=fx["record_digest"],
                authenticated_boot=_BOOT_ID,
                sequence=1,
                pt=object(),
                confirm=True,
                verify_original=verify_original,
            )
        assert len(store.writes) == writes_after_create and store.entities == entities_after_create

    env["live_box"]["route_digest"] = expected_route
    confirmed = batch_manifest.admit(
        fresh_runs,
        fresh_resolver,
        record_digest=fx["record_digest"],
        authenticated_boot=_BOOT_ID,
        sequence=1,
        pt=object(),
        confirm=True,
        verify_original=verify_original,
    )
    assert confirmed == created
    assert len(store.writes) == writes_after_create and store.entities == entities_after_create
