"""Synthetic unit and integration tests for trusted_router.services.batch_prepare."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from trusted_router.detached_jws import TrustedKey, b64encode, verify
from trusted_router.gateway_boot import GATEWAY_BOOT_KIND, boot_auth_digest
from trusted_router.receipt_keys import (
    GCP_ATTESTATION_KIND,
    b64url_decode,
    is_canonical_receipt_kid,
    receipt_kid,
)
from trusted_router.scopes import BATCH_RESTRICTION, BATCH_SCOPE
from trusted_router.sealed_budget import Budget
from trusted_router.sealed_ready import ReadyPlan
from trusted_router.services import batch_creator, batch_manifest
from trusted_router.services.batch_classification import PATH, Pin, Query
from trusted_router.services.batch_frame import _HIDDEN_MODEL, restricted_digest
from trusted_router.services.batch_manifest import (
    MANIFEST_KIND,
    CreatorScope,
    LiveApproval,
    Manifest,
    ManifestResolver,
    manifest_digest,
    manifest_value,
    route_digest,
)
from trusted_router.services.batch_prepare import PROOF_HEADER, PrepareQuery, signed_prepare
from trusted_router.services.batch_recovery import RecoveryReply
from trusted_router.services.batch_reply import PURPOSE, ReplyIssuer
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

_OWNER = "1" * 64
_AUTHORITY = "2" * 64
_BOOT_ID = "a" * 32
_OTHER_BOOT_ID = "b" * 32
_NONCE = "c" * 32
_PREPARE_NONCE = "d" * 32
_CONFIRM_NONCE = "e" * 32
_BATCH_ID = "batch_" + ("4" * 32)
_OTHER_BATCH_ID = "batch_" + ("5" * 32)
_IMAGE = "sha256:" + ("6" * 64)
_OTHER_IMAGE = "sha256:" + ("7" * 64)
_ACCOUNT = "key_synthetic_01"
_WORKSPACE = "ws_synthetic_01"
_USER_ID = "user_synthetic_01"
_PROVIDER = "synthetic-provider"
_REVISION = "rev-2026-01"

_STARTS_AT = 1_700_000_000
_ALLOW_FROM = 1_700_000_005
_CREATE_NOW = 1_700_000_010
_CREATE_EXPIRES = 1_700_000_025
_CONFIRM_NOW = 1_700_000_035
_PERMIT_END = 1_700_000_040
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


def _make_boot_key(seed: int) -> tuple[Ed25519PrivateKey, dict[str, str], str]:
    raw_seed = hashlib.sha256(f"synthetic-boot-seed-{seed}".encode("ascii")).digest()
    key = Ed25519PrivateKey.from_private_bytes(raw_seed)
    pub = key.public_key().public_bytes_raw()
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": b64encode(pub)}
    kid = receipt_kid(jwk)
    assert is_canonical_receipt_kid(kid)
    return key, jwk, kid


def _make_issuer(
    seed: int,
    *,
    valid_from: int = _STARTS_AT,
    valid_until: int = _WORK_DEADLINE,
    issuer_signer: Ed25519PrivateKey | None = None,
) -> tuple[Ed25519PrivateKey, ReplyIssuer]:
    if issuer_signer is None:
        raw_seed = hashlib.sha256(f"synthetic-issuer-seed-{seed}".encode("ascii")).digest()
        key = Ed25519PrivateKey.from_private_bytes(raw_seed)
    else:
        key = issuer_signer
    pub = key.public_key().public_bytes_raw()
    kid = b64encode(hashlib.sha256(pub).digest())
    issuer = ReplyIssuer(
        public=pub,
        kid=kid,
        purpose=PURPOSE,
        valid_from=valid_from,
        valid_until=valid_until,
    )
    return key, issuer


def _sign_boot_header(
    boot_key: Ed25519PrivateKey,
    kid: str,
    body: bytes,
    *,
    method: str = "POST",
    path: str = PATH,
) -> str:
    sig = boot_key.sign(boot_auth_digest(method, path, body))
    header = f"kid={kid},sig={b64encode(sig)}"
    assert len(header) == 138
    return header


def _make_boot(*, kid: str, jwk: dict[str, Any]) -> GatewayBoot:
    return GatewayBoot(
        kid=kid,
        jwk=jwk,
        verified=True,
        approved=False,
        image_digest=_IMAGE,
        attestation_kind=GCP_ATTESTATION_KIND,
        registered_at=_utc(_STARTS_AT).isoformat(),
    )


def _mutated_boot(base: GatewayBoot, **changes: Any) -> GatewayBoot:
    clone = copy.copy(base)
    for field_name, value in changes.items():
        object.__setattr__(clone, field_name, value)
    return clone


def _assert_refused(action: Callable[[], Any]) -> None:
    with pytest.raises(RunRefused) as exc_info:
        action()
    assert exc_info.value.args == ("batch prepare unavailable",)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def _verify_reply_and_proof(
    reply: bytes,
    proof: str,
    *,
    body: bytes,
    issuer: ReplyIssuer,
    expected_digest: str,
    expected_boot_kid: str,
) -> None:
    parsed = RecoveryReply.parse(reply)
    assert parsed == RecoveryReply(record_digest=expected_digest, v=1)
    assert reply == parsed.encode()
    trusted = TrustedKey(issuer.kid, PURPOSE, b64encode(issuer.public))
    verify(proof, (trusted,), PURPOSE + "+jws", PURPOSE)
    parts = proof.split(".")
    assert len(parts) == 3
    header = json.loads(b64url_decode(parts[0]).decode("ascii"))
    payload = json.loads(b64url_decode(parts[1]).decode("ascii"))
    assert header == {"alg": "EdDSA", "kid": issuer.kid, "typ": PURPOSE + "+jws"}
    assert payload == {
        "boot_kid": expected_boot_kid,
        "request_sha256": boot_auth_digest("POST", PATH, body).hex(),
        "response_sha256": hashlib.sha256(reply).hexdigest(),
    }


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
        self.on_retry_abort: Callable[[int], None] | None = None
        self._next_tx = 0

    def put(self, kind: str, entity_id: str, value: Any) -> None:
        self.entities[(kind, entity_id)] = value

    def _run_in_transaction(self, func: Callable[[_FakeTx], Any]) -> Any:
        while True:
            self._next_tx += 1
            tx = _FakeTx(self._next_tx, copy.deepcopy(self.entities))
            try:
                result = func(tx)
                if self.abort_remaining > 0:
                    self.abort_remaining -= 1
                    if self.on_retry_abort is not None:
                        self.on_retry_abort(tx.tx_id)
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


def _make_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    now: int = _CREATE_NOW,
    allow_until: int = _ALLOW_UNTIL,
    submit_deadline: int = _SUBMIT_DEADLINE,
    work_deadline: int = _WORK_DEADLINE,
    pin_valid_until: int = _PIN_VALID_UNTIL,
    permission_seconds: int = 30,
    permit_valid_until: int | None = _PERMIT_END,
    issuer_valid_from: int = _STARTS_AT,
    issuer_valid_until: int | None = None,
    issue_permit: bool = True,
    seed: int = 1,
) -> dict[str, Any]:
    boot_key, jwk, kid = _make_boot_key(seed)
    issuer_key, issuer = _make_issuer(
        seed + 100,
        valid_from=issuer_valid_from,
        valid_until=work_deadline if issuer_valid_until is None else issuer_valid_until,
    )
    binding = Binding(_WORKSPACE, _OWNER, "run-1", 1, work_deadline)
    shape = Shape("phase-1", "s1", 128, 64, 0, "")
    quantity = 2
    unit_maximum = 500
    body_bytes = _managed_body_bytes(shape.job, quantity, shape.text_bytes, shape.max_tokens)
    job = Job(binding, _BATCH_ID, "managed", quantity, body_bytes)
    create = Query(_OWNER, _BOOT_ID, _CREATE_EXPIRES, _NONCE, "create", 1)
    pin = Pin(_BOOT_ID, kid, _IMAGE, pin_valid_until)
    refs = tuple(hashlib.sha256(f"ref-{i}".encode("ascii")).hexdigest() for i in range(quantity))
    budget = Budget(_scope(binding), _AUTHORITY, _OWNER, _BATCH_ID, quantity, unit_maximum)
    plan = ReadyPlan(
        budget=budget,
        workspace=_WORKSPACE,
        account=_ACCOUNT,
        references=refs,
        allow_from=_utc(_ALLOW_FROM),
        allow_until=_utc(allow_until),
        close_from=_utc(max(_CLOSE_FROM, allow_until + 1)),
        assignment_until=_utc(min(work_deadline, max(_ASSIGNMENT_UNTIL, allow_until + 2))),
    )
    r_digest = route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, unit_maximum)
    m_value = manifest_value(
        job=job,
        shape=shape,
        create=create,
        pin=pin,
        plan=plan,
        sequence=1,
        route_digest=r_digest,
    )
    m_digest = manifest_digest(
        job=job,
        shape=shape,
        create=create,
        pin=pin,
        plan=plan,
        sequence=1,
        route_digest=r_digest,
    )
    rec_digest = restricted_digest(job, shape, create)
    scope = CreatorScope(
        job=job,
        shape=shape,
        authority=_AUTHORITY,
        unit_maximum=unit_maximum,
        boot_id=_BOOT_ID,
        sequence=1,
        run_starts_at=_STARTS_AT,
    )
    boot = _make_boot(kid=kid, jwk=jwk)

    store = _FakeStore()
    limits = Limits(max_accepted_items=100, max_outstanding_jobs=10, max_outstanding_bytes=1 << 20)
    policy = Policy(binding, _STARTS_AT, submit_deadline, limits, permission_seconds)
    run_state = RunState(
        binding, _STARTS_AT, submit_deadline, limits, permission_seconds=permission_seconds
    )
    slot = Slot(binding, "managed", job.quantity, shape, None)

    store.put(MANIFEST_KIND, f"{_OWNER}:{_BATCH_ID}", m_value)
    store.put(GATEWAY_BOOT_KIND, kid, boot)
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
            _ACCOUNT,
            "",
            "",
            _OWNER,
            name="synthetic",
            label="test",
            workspace_id=_WORKSPACE,
            creator_user_id=_USER_ID,
            scopes=[BATCH_SCOPE],
            batch_restriction=BATCH_RESTRICTION,
            python_admission_only=True,
            expires_at=_utc(work_deadline).isoformat(),
        ),
    )
    store.put(
        "workspace",
        _WORKSPACE,
        Workspace(
            id=_WORKSPACE,
            name="fixture",
            owner_user_id=_USER_ID,
            batch_restriction=BATCH_RESTRICTION,
        ),
    )
    store.put("user", _USER_ID, User(_USER_ID, None))

    def fake_prepare(
        tx: _FakeTx,
        pt: Any,
        *,
        plan: ReadyPlan,
        valid_from: dt.datetime,
        valid_until: dt.datetime,
    ) -> None:
        tx.ready_prepared[(plan.budget.owner, plan.budget.batch)] = plan

    def fake_confirm(
        tx: _FakeTx,
        pt: Any,
        *,
        plan: ReadyPlan,
        valid_from: dt.datetime,
        valid_until: dt.datetime,
    ) -> bool:
        return store.ready.get((plan.budget.owner, plan.budget.batch)) == plan

    def fake_write(
        tx: _FakeTx,
        pt: Any,
        run: Any,
        updated_slot: Slot,
        admission: PinnedAdmission,
        written_at: int,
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

    state: dict[str, Any] = {
        "tx_now": now,
        "sign_now": now,
        "service_ok": True,
        "service_calls": 0,
        "approved": True,
        "pins": (pin,),
        "images": frozenset({_IMAGE}),
        "route_digest": r_digest,
        "live_tx_ids": [],
        "verify_ok": True,
        "verify_tx_ids": [],
    }

    def tx_clock(tx: Any) -> int:
        return state["tx_now"]

    def sign_clock() -> int:
        return state["sign_now"]

    def authenticate_service() -> bool:
        state["service_calls"] += 1
        return state["service_ok"]

    def check_live(tx: Any, manifest: Manifest, live_boot: GatewayBoot, ts: int) -> LiveApproval:
        state["live_tx_ids"].append(tx.tx_id)
        return LiveApproval(
            pins=state["pins"],
            accepted_images=state["images"],
            approved=state["approved"],
            route_digest=state["route_digest"],
        )

    def verify_original(tx: Any, j: Job, s: Shape, frame: str) -> ReadyPlan | None:
        state["verify_tx_ids"].append(tx.tx_id)
        if state["verify_ok"] and j == job and s == shape and frame == rec_digest:
            return plan
        return None

    runs = BatchRuns(store, _WORKSPACE, _OWNER, tx_clock)
    if issue_permit:
        target_end = now + permission_seconds if permit_valid_until is None else permit_valid_until
        runs.issue(binding, _BOOT_ID, 1, target_end)

    resolver = ManifestResolver(
        store=store,
        scope=scope,
        expected_digest=m_digest,
        clock=tx_clock,
        check_live=check_live,
    )

    def make_request(
        *,
        operation: str = "prepare",
        expires_at: int = _CREATE_EXPIRES,
        nonce: str = _PREPARE_NONCE,
        record_digest: str = rec_digest,
        batch_id: str = _BATCH_ID,
        boot_id: str = _BOOT_ID,
        api_key_lookup_hash: str = _OWNER,
        run_generation: int = 1,
        sequence: int = 1,
        request_signer: Ed25519PrivateKey = boot_key,
        signer_kid: str = kid,
        method: str = "POST",
        path: str = PATH,
    ) -> tuple[bytes, tuple[str, ...]]:
        q = PrepareQuery(
            api_key_lookup_hash=api_key_lookup_hash,
            batch_id=batch_id,
            boot_id=boot_id,
            expires_at=expires_at,
            nonce=nonce,
            operation=operation,  # type: ignore[arg-type]
            record_digest=record_digest,
            run_generation=run_generation,
            sequence=sequence,
            v=1,
        )
        body = q.encode()
        header = _sign_boot_header(request_signer, signer_kid, body, method=method, path=path)
        return body, (header,)

    return {
        "store": store,
        "runs": runs,
        "resolver": resolver,
        "tx_clock": tx_clock,
        "sign_clock": sign_clock,
        "authenticate_service": authenticate_service,
        "check_live": check_live,
        "verify_original": verify_original,
        "boot_key": boot_key,
        "boot_kid": kid,
        "boot_jwk": jwk,
        "boot": boot,
        "issuer_key": issuer_key,
        "issuer": issuer,
        "pin": pin,
        "plan": plan,
        "scope": scope,
        "binding": binding,
        "job": job,
        "shape": shape,
        "create": create,
        "record_digest": rec_digest,
        "manifest_digest": m_digest,
        "route_digest": r_digest,
        "state": state,
        "make_request": make_request,
    }


def test_prepare_query_schema_canonical_bytes_and_private_repr() -> None:
    digest = "9" * 64
    base = {
        "api_key_lookup_hash": _OWNER,
        "batch_id": _BATCH_ID,
        "boot_id": _BOOT_ID,
        "expires_at": _CREATE_EXPIRES,
        "nonce": _PREPARE_NONCE,
        "operation": "prepare",
        "record_digest": digest,
        "run_generation": 1,
        "sequence": 1,
        "v": 1,
    }
    raw = json.dumps(base, separators=(",", ":"), sort_keys=True).encode("ascii")
    parsed = PrepareQuery.parse(raw)
    assert parsed.encode() == raw
    assert PROOF_HEADER == "X-TR-Batch-Classification-Proof"
    rendered = repr(parsed)
    for secret in (_OWNER, _BATCH_ID, _BOOT_ID, _PREPARE_NONCE, digest):
        assert secret not in rendered

    confirm_dict = dict(
        base,
        operation="confirm",
        run_generation=(1 << 64) - 1,
        sequence=(1 << 64) - 1,
    )
    confirm_raw = json.dumps(confirm_dict, separators=(",", ":"), sort_keys=True).encode("ascii")
    assert PrepareQuery.parse(confirm_raw).encode() == confirm_raw

    parsed.check_time(_CREATE_EXPIRES - 1)
    parsed.check_time(_CREATE_EXPIRES - 30)
    for bad_now in (_CREATE_EXPIRES, _CREATE_EXPIRES + 1, _CREATE_EXPIRES - 31, 0, True):
        with pytest.raises(RunRefused):
            parsed.check_time(bad_now)  # type: ignore[arg-type]

    unsorted_dict = {"v": 1, **{k: v for k, v in base.items() if k != "v"}}
    unsorted = json.dumps(unsorted_dict, separators=(",", ":"), sort_keys=False).encode("ascii")
    assert unsorted != raw
    spaced = json.dumps(base, sort_keys=True).encode("ascii")
    dup_key = raw[:-1] + b',"v":1}'
    for bad_bytes in (b"", b"{}", unsorted, spaced, dup_key, raw + b"\n", "not-bytes"):
        with pytest.raises(RunRefused):
            PrepareQuery.parse(bad_bytes)  # type: ignore[arg-type]

    bad_variants: list[dict[str, Any]] = [
        {**base, "extra": 1},
        {k: v for k, v in base.items() if k != "sequence"},
        {**base, "v": 2},
        {**base, "v": True},
        {**base, "operation": "recover"},
        {**base, "operation": "create"},
        {**base, "operation": "resume"},
        {**base, "batch_id": "batch_pool_" + ("4" * 32)},
        {**base, "nonce": "a" * 31},
        {**base, "nonce": "g" * 32},
        {**base, "nonce": "A" * 32},
        {**base, "nonce": True},
        {**base, "record_digest": "0" * 64},
        {**base, "record_digest": "A" * 64},
        {**base, "run_generation": 0},
        {**base, "run_generation": True},
        {**base, "run_generation": 1 << 64},
        {**base, "sequence": 0},
        {**base, "sequence": True},
        {**base, "sequence": 1 << 64},
        {**base, "expires_at": 0},
        {**base, "expires_at": True},
        {**base, "expires_at": 253_402_300_800},
    ]
    for variant in bad_variants:
        encoded = json.dumps(variant, separators=(",", ":"), sort_keys=True).encode("ascii")
        with pytest.raises(RunRefused):
            PrepareQuery.parse(encoded)


def test_signed_prepare_single_admit_and_confirm_after_lost_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_env(monkeypatch)
    store: _FakeStore = env["store"]
    admit_calls: list[bool] = []
    real_admit = batch_manifest.admit

    def spy_admit(*args: Any, **kwargs: Any) -> PinnedAdmission:
        admit_calls.append(kwargs["confirm"])
        return real_admit(*args, **kwargs)

    monkeypatch.setattr(batch_manifest, "admit", spy_admit)

    # Confirm before any admission exists is refused with zero writes.
    confirm_body, confirm_headers = env["make_request"](
        operation="confirm", expires_at=_CREATE_EXPIRES, nonce=_CONFIRM_NONCE
    )
    before_entities = copy.deepcopy(store.entities)
    _assert_refused(
        lambda: signed_prepare(
            runs=env["runs"],
            resolver=env["resolver"],
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=confirm_body,
            boot_headers=confirm_headers,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
            verify_original=env["verify_original"],
        )
    )
    assert store.entities == before_entities and not store.ready
    assert admit_calls == [True]

    # Prepare commits durably, then signing fails after commit -> uncertain constant refusal.
    prep_body, prep_headers = env["make_request"](
        operation="prepare", expires_at=_CREATE_EXPIRES, nonce=_PREPARE_NONCE
    )

    def failing_sign(material: bytes) -> bytes:
        raise RuntimeError("signer transport dropped")

    _assert_refused(
        lambda: signed_prepare(
            runs=env["runs"],
            resolver=env["resolver"],
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=prep_body,
            boot_headers=prep_headers,
            issuer=env["issuer"],
            sign=failing_sign,
            clock=env["sign_clock"],
            verify_original=env["verify_original"],
        )
    )
    assert admit_calls == [True, False]
    assert (_OWNER, _BATCH_ID) in store.ready
    writes_after_prepare = len(store.writes)
    assert writes_after_prepare > 0

    # Retrying prepare once admission exists is refused (no fallback to confirm).
    prep_body2, prep_headers2 = env["make_request"](
        operation="prepare", expires_at=_CREATE_EXPIRES, nonce="f" * 32
    )
    _assert_refused(
        lambda: signed_prepare(
            runs=env["runs"],
            resolver=env["resolver"],
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=prep_body2,
            boot_headers=prep_headers2,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
            verify_original=env["verify_original"],
        )
    )
    assert admit_calls == [True, False, False]
    assert len(store.writes) == writes_after_prepare

    # Advance past original manifest create expiry while live permit remains valid.
    env["state"]["tx_now"] = _CONFIRM_NOW
    env["state"]["sign_now"] = _CONFIRM_NOW
    assert _CONFIRM_NOW > env["create"].expires_at

    fresh_runs = BatchRuns(store, _WORKSPACE, _OWNER, env["tx_clock"])
    fresh_resolver = ManifestResolver(
        store=store,
        scope=env["scope"],
        expected_digest=env["manifest_digest"],
        clock=env["tx_clock"],
        check_live=env["check_live"],
    )
    fresh_confirm_body, fresh_confirm_headers = env["make_request"](
        operation="confirm", expires_at=_PERMIT_END, nonce=_CONFIRM_NONCE
    )
    reply, proof = signed_prepare(
        runs=fresh_runs,
        resolver=fresh_resolver,
        pt=object(),
        authenticate_service=env["authenticate_service"],
        method="POST",
        path=PATH,
        body=fresh_confirm_body,
        boot_headers=fresh_confirm_headers,
        issuer=env["issuer"],
        sign=env["issuer_key"].sign,
        clock=env["sign_clock"],
        verify_original=env["verify_original"],
    )
    assert admit_calls == [True, False, False, True]
    assert len(store.writes) == writes_after_prepare
    _verify_reply_and_proof(
        reply,
        proof,
        body=fresh_confirm_body,
        issuer=env["issuer"],
        expected_digest=env["record_digest"],
        expected_boot_kid=env["boot_kid"],
    )

    # Once permit expires, confirmation is refused with no permission renewal.
    env["state"]["tx_now"] = _PERMIT_END
    env["state"]["sign_now"] = _PERMIT_END
    expired_body, expired_headers = env["make_request"](
        operation="confirm", expires_at=_PERMIT_END + 10, nonce="8" * 32
    )
    _assert_refused(
        lambda: signed_prepare(
            runs=fresh_runs,
            resolver=fresh_resolver,
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=expired_body,
            boot_headers=expired_headers,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
            verify_original=env["verify_original"],
        )
    )
    assert len(store.writes) == writes_after_prepare


@pytest.mark.parametrize(
    "withdrawal",
    [
        "none",
        "service_lost",
        "live_disapproved",
        "pin_withdrawn",
        "image_withdrawn",
        "boot_unverified",
        "verify_original_failed",
        "clock_regressed",
        "clock_back_within_permit",
    ],
)
def test_retry_rechecks_and_withdrawal_aborts_without_writes(
    withdrawal: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_env(monkeypatch)
    store: _FakeStore = env["store"]
    store.abort_remaining = 1

    def on_abort(_tx_id: int) -> None:
        if withdrawal == "service_lost":
            env["state"]["service_ok"] = False
        elif withdrawal == "live_disapproved":
            env["state"]["approved"] = False
        elif withdrawal == "pin_withdrawn":
            env["state"]["pins"] = ()
        elif withdrawal == "image_withdrawn":
            env["state"]["images"] = frozenset({_OTHER_IMAGE})
        elif withdrawal == "boot_unverified":
            store.put(
                GATEWAY_BOOT_KIND,
                env["boot_kid"],
                _mutated_boot(env["boot"], verified=False),
            )
        elif withdrawal == "verify_original_failed":
            env["state"]["verify_ok"] = False
        elif withdrawal == "clock_back_within_permit":
            env["state"]["tx_now"] = _CREATE_NOW
        elif withdrawal == "clock_regressed":
            env["state"]["tx_now"] = _CREATE_NOW - 1

    store.on_retry_abort = on_abort
    if withdrawal in ("clock_regressed", "clock_back_within_permit"):
        env["state"]["tx_now"] = _CREATE_NOW + 1
        env["state"]["sign_now"] = _CREATE_NOW + 1

    body, headers = env["make_request"](
        operation="prepare", expires_at=_CREATE_EXPIRES, nonce=_PREPARE_NONCE
    )
    before_entities = copy.deepcopy(store.entities)
    writes_before = len(store.writes)

    def run_call() -> tuple[bytes, str]:
        return signed_prepare(
            runs=env["runs"],
            resolver=env["resolver"],
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=body,
            boot_headers=headers,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
            verify_original=env["verify_original"],
        )

    if withdrawal == "none":
        reply, proof = run_call()
        _verify_reply_and_proof(
            reply,
            proof,
            body=body,
            issuer=env["issuer"],
            expected_digest=env["record_digest"],
            expected_boot_kid=env["boot_kid"],
        )
        assert len(set(env["state"]["live_tx_ids"])) == 2
        assert len(set(env["state"]["verify_tx_ids"])) == 2
        # Initial service check, four clock samples and one live
        # verification per attempt, then both sides of the signing call.
        assert env["state"]["service_calls"] == 1 + 2 * (4 + 1) + 2
        assert len(store.writes) > writes_before
        return

    _assert_refused(run_call)
    assert store.abort_remaining == 0
    if withdrawal == "verify_original_failed":
        assert len(set(env["state"]["verify_tx_ids"])) == 2
    assert len(store.writes) == writes_before
    assert not store.ready
    if withdrawal != "boot_unverified":
        assert store.entities == before_entities


def test_final_time_sample_after_writes_aborts_stale_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_env(monkeypatch)
    store: _FakeStore = env["store"]
    # 1: batch_creator before, 2: resolver now, 3: resolver after, 4: batch_creator final after.
    samples = iter((_CREATE_NOW, _CREATE_NOW, _CREATE_NOW, _CREATE_EXPIRES))

    def stepping_clock(tx: Any) -> int:
        return next(samples)

    runs = BatchRuns(store, _WORKSPACE, _OWNER, stepping_clock)
    resolver = replace(env["resolver"], clock=stepping_clock)
    body, headers = env["make_request"](
        operation="prepare", expires_at=_CREATE_EXPIRES, nonce=_PREPARE_NONCE
    )
    before_entities = copy.deepcopy(store.entities)
    writes_before = len(store.writes)

    _assert_refused(
        lambda: signed_prepare(
            runs=runs,
            resolver=resolver,
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=body,
            boot_headers=headers,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
            verify_original=env["verify_original"],
        )
    )
    assert store.entities == before_entities
    assert len(store.writes) == writes_before
    assert not store.ready
    assert len(env["state"]["live_tx_ids"]) == 1


@pytest.mark.parametrize(
    "case",
    [
        "issuer_not_started",
        "issuer_ends_before_request",
        "run_submit_before_request",
        "plan_allow_before_request",
        "permit_ends_before_request",
        "permit_cap_before_request",
        "pin_ends_before_request",
        "missing_permit",
        "sign_clock_regressed_from_tx",
        "sign_clock_regressed_after_sign",
        "sign_clock_expired_after_sign",
        "mid_tx_clock_regressed",
    ],
)
def test_window_coverage_and_clock_refusals(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kwargs: dict[str, Any] = {}
    req_expires = _CREATE_EXPIRES
    if case == "issuer_not_started":
        kwargs["issuer_valid_from"] = _CREATE_NOW + 1
    elif case == "issuer_ends_before_request":
        kwargs["issuer_valid_until"] = _CREATE_EXPIRES - 1
    elif case == "run_submit_before_request":
        kwargs["submit_deadline"] = _CREATE_EXPIRES - 1
    elif case == "plan_allow_before_request":
        kwargs["allow_until"] = _CREATE_EXPIRES - 1
    elif case == "permit_ends_before_request":
        kwargs["permit_valid_until"] = _CREATE_EXPIRES - 1
    elif case == "permit_cap_before_request":
        kwargs["permission_seconds"] = 60
        kwargs["permit_valid_until"] = _CREATE_NOW + 60
        req_expires = _CREATE_NOW + 31
    elif case == "pin_ends_before_request":
        kwargs["pin_valid_until"] = _CREATE_EXPIRES
        req_expires = _CREATE_EXPIRES + 1
    elif case == "missing_permit":
        kwargs["issue_permit"] = False

    env = _make_env(monkeypatch, **kwargs)
    store: _FakeStore = env["store"]
    runs = env["runs"]
    resolver = env["resolver"]
    sign_clock = env["sign_clock"]

    if case == "permit_cap_before_request":
        env["state"]["tx_now"] = _CREATE_NOW + 5
        env["state"]["sign_now"] = _CREATE_NOW + 5
    elif case == "sign_clock_regressed_from_tx":
        env["state"]["tx_now"] = _CREATE_NOW + 2
        env["state"]["sign_now"] = _CREATE_NOW + 1
    elif case == "sign_clock_regressed_after_sign":
        sign_samples = iter((_CREATE_NOW + 2, _CREATE_NOW + 1))

        def reg_sign_clock() -> int:
            return next(sign_samples)

        sign_clock = reg_sign_clock
    elif case == "sign_clock_expired_after_sign":
        sign_samples = iter((_CREATE_NOW, _CREATE_EXPIRES))

        def exp_sign_clock() -> int:
            return next(sign_samples)

        sign_clock = exp_sign_clock
    elif case == "mid_tx_clock_regressed":
        tx_samples = iter((_CREATE_NOW + 2, _CREATE_NOW + 1))

        def reg_tx_clock(tx: Any) -> int:
            return next(tx_samples)

        runs = BatchRuns(store, _WORKSPACE, _OWNER, reg_tx_clock)
        resolver = replace(resolver, clock=reg_tx_clock)

    body, headers = env["make_request"](
        operation="prepare", expires_at=req_expires, nonce=_PREPARE_NONCE
    )
    before_entities = copy.deepcopy(store.entities)
    writes_before = len(store.writes)

    _assert_refused(
        lambda: signed_prepare(
            runs=runs,
            resolver=resolver,
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=body,
            boot_headers=headers,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=sign_clock,
            verify_original=env["verify_original"],
        )
    )
    if case not in (
        "sign_clock_regressed_from_tx",
        "sign_clock_regressed_after_sign",
        "sign_clock_expired_after_sign",
    ):
        assert store.entities == before_entities
        assert len(store.writes) == writes_before
        assert not store.ready


@pytest.mark.parametrize(
    "bad_case",
    [
        "missing_verify_original",
        "verify_original_mismatch",
        "different_clock_identity",
        "service_unauthenticated",
        "wrong_method",
        "wrong_path",
        "empty_boot_headers",
        "two_boot_headers",
        "list_boot_headers",
        "non_canonical_boot_header",
        "tampered_boot_signature",
        "wrong_boot_signer_key",
        "shared_issuer_public_key",
        "issuer_kid_in_live_pins",
        "wrong_batch_id",
        "wrong_boot_id",
        "wrong_generation",
        "wrong_sequence",
        "wrong_record_digest",
        "bad_reply_signature",
    ],
)
def test_refusals_for_auth_scope_issuer_and_dependencies(
    bad_case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_env(monkeypatch)
    store: _FakeStore = env["store"]
    runs = env["runs"]
    resolver = env["resolver"]
    method = "POST"
    path = PATH
    issuer = env["issuer"]
    sign: Callable[[bytes], bytes] = env["issuer_key"].sign
    verify_original: Any = env["verify_original"]

    req_kwargs: dict[str, Any] = {
        "operation": "prepare",
        "expires_at": _CREATE_EXPIRES,
        "nonce": _PREPARE_NONCE,
    }
    if bad_case == "wrong_boot_signer_key":
        other_key, _, _ = _make_boot_key(999)
        req_kwargs["request_signer"] = other_key
    elif bad_case == "wrong_batch_id":
        req_kwargs["batch_id"] = _OTHER_BATCH_ID
    elif bad_case == "wrong_boot_id":
        req_kwargs["boot_id"] = _OTHER_BOOT_ID
    elif bad_case == "wrong_generation":
        req_kwargs["run_generation"] = 2
    elif bad_case == "wrong_sequence":
        req_kwargs["sequence"] = 2
    elif bad_case == "wrong_record_digest":
        req_kwargs["record_digest"] = "f" * 64

    body, boot_headers = env["make_request"](**req_kwargs)

    if bad_case == "missing_verify_original":
        verify_original = None
    elif bad_case == "verify_original_mismatch":
        env["state"]["verify_ok"] = False
    elif bad_case == "different_clock_identity":
        def same_value_clock(tx: Any) -> int:
            return env["state"]["tx_now"]

        resolver = replace(resolver, clock=same_value_clock)
    elif bad_case == "service_unauthenticated":
        env["state"]["service_ok"] = False
    elif bad_case == "wrong_method":
        method = "GET"
    elif bad_case == "wrong_path":
        path = PATH + "/extra"
    elif bad_case == "empty_boot_headers":
        boot_headers = ()
    elif bad_case == "two_boot_headers":
        boot_headers = (boot_headers[0], boot_headers[0])
    elif bad_case == "list_boot_headers":
        boot_headers = [boot_headers[0]]  # type: ignore[assignment]
    elif bad_case == "non_canonical_boot_header":
        boot_headers = (boot_headers[0] + " ",)
    elif bad_case == "tampered_boot_signature":
        hdr = boot_headers[0]
        flipped = "A" if hdr[-1] != "A" else "Q"
        boot_headers = (hdr[:-1] + flipped,)
    elif bad_case == "shared_issuer_public_key":
        shared_key, issuer = _make_issuer(0, issuer_signer=env["boot_key"])
        sign = shared_key.sign
    elif bad_case == "issuer_kid_in_live_pins":
        bad_pin = Pin(_OTHER_BOOT_ID, issuer.kid, _IMAGE, _PIN_VALID_UNTIL)
        env["state"]["pins"] = (env["pin"], bad_pin)
    elif bad_case == "bad_reply_signature":
        other_issuer_key, _ = _make_issuer(777)
        sign = other_issuer_key.sign

    before_entities = copy.deepcopy(store.entities)
    writes_before = len(store.writes)

    _assert_refused(
        lambda: signed_prepare(
            runs=runs,
            resolver=resolver,
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method=method,
            path=path,
            body=body,
            boot_headers=boot_headers,
            issuer=issuer,
            sign=sign,
            clock=env["sign_clock"],
            verify_original=verify_original,
        )
    )
    if bad_case != "bad_reply_signature":
        assert store.entities == before_entities
        assert len(store.writes) == writes_before
        assert not store.ready


@pytest.mark.parametrize("stop_at", [6, 7, 8])
def test_service_withdrawn_during_final_sample_or_signing(monkeypatch: pytest.MonkeyPatch, stop_at: int) -> None:
    env = _make_env(monkeypatch)
    store = env["store"]
    before = copy.deepcopy(store.entities)
    writes = len(store.writes)
    calls, signatures = [], []
    body, headers = env["make_request"](
        operation="prepare", expires_at=_CREATE_EXPIRES, nonce=_PREPARE_NONCE
    )

    def authenticate() -> bool:
        calls.append(True)
        return len(calls) < stop_at

    def sign(message: bytes) -> bytes:
        signatures.append(True)
        return env["issuer_key"].sign(message)

    _assert_refused(
        lambda: signed_prepare(
            runs=env["runs"], resolver=env["resolver"], pt=object(),
            authenticate_service=authenticate, method="POST", path=PATH,
            body=body, boot_headers=headers, issuer=env["issuer"],
            sign=sign, clock=env["sign_clock"], verify_original=env["verify_original"],
        )
    )
    assert len(calls) == stop_at
    assert len(signatures) == int(stop_at == 8)
    if stop_at == 6:
        assert not store.ready and store.entities == before and len(store.writes) == writes
    else:
        assert (_OWNER, _BATCH_ID) in store.ready and len(store.writes) > writes


def test_signed_prepare_live_route_digest_refusals_retry_and_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_env(monkeypatch)
    store: _FakeStore = env["store"]
    expected_route = route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, 500)
    assert expected_route == env["route_digest"]
    rotated_route = route_digest(_PROVIDER, _HIDDEN_MODEL, "rev-rotated", 500)
    repriced_route = route_digest(_PROVIDER, _HIDDEN_MODEL, _REVISION, 501)

    body, headers = env["make_request"](
        operation="prepare", expires_at=_CREATE_EXPIRES, nonce=_PREPARE_NONCE
    )
    before = copy.deepcopy(store.entities)
    writes_before = len(store.writes)

    for bad_route in (None, "", "0" * 64, "A" * 64, rotated_route, repriced_route):
        env["state"]["route_digest"] = bad_route
        _assert_refused(
            lambda: signed_prepare(
                runs=env["runs"],
                resolver=env["resolver"],
                pt=object(),
                authenticate_service=env["authenticate_service"],
                method="POST",
                path=PATH,
                body=body,
                boot_headers=headers,
                issuer=env["issuer"],
                sign=env["issuer_key"].sign,
                clock=env["sign_clock"],
                verify_original=env["verify_original"],
            )
        )
        assert store.entities == before
        assert len(store.writes) == writes_before
        assert not store.ready

    # Route change on transaction retry aborts without writes.
    env["state"]["route_digest"] = expected_route
    live_before = len(env["state"]["live_tx_ids"])
    store.abort_remaining = 1
    store.on_retry_abort = lambda _tx_id: env["state"].__setitem__("route_digest", rotated_route)
    _assert_refused(
        lambda: signed_prepare(
            runs=env["runs"],
            resolver=env["resolver"],
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=body,
            boot_headers=headers,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
            verify_original=env["verify_original"],
        )
    )
    assert store.abort_remaining == 0
    assert len(set(env["state"]["live_tx_ids"][live_before:])) == 2
    assert store.entities == before and len(store.writes) == writes_before and not store.ready

    # Restore expected route digest and complete prepare.
    store.on_retry_abort = None
    env["state"]["route_digest"] = expected_route
    reply, proof = signed_prepare(
        runs=env["runs"],
        resolver=env["resolver"],
        pt=object(),
        authenticate_service=env["authenticate_service"],
        method="POST",
        path=PATH,
        body=body,
        boot_headers=headers,
        issuer=env["issuer"],
        sign=env["issuer_key"].sign,
        clock=env["sign_clock"],
        verify_original=env["verify_original"],
    )
    _verify_reply_and_proof(
        reply,
        proof,
        body=body,
        issuer=env["issuer"],
        expected_digest=env["record_digest"],
        expected_boot_kid=env["boot_kid"],
    )
    writes_after_prepare = len(store.writes)
    entities_after_prepare = copy.deepcopy(store.entities)
    assert writes_after_prepare > writes_before

    # Fresh read-only confirmation refuses changed route/price commitment and succeeds when restored.
    env["state"]["tx_now"] = _CONFIRM_NOW
    env["state"]["sign_now"] = _CONFIRM_NOW
    fresh_runs = BatchRuns(store, _WORKSPACE, _OWNER, env["tx_clock"])
    fresh_resolver = ManifestResolver(
        store=store,
        scope=env["scope"],
        expected_digest=env["manifest_digest"],
        clock=env["tx_clock"],
        check_live=env["check_live"],
    )
    confirm_body, confirm_headers = env["make_request"](
        operation="confirm", expires_at=_PERMIT_END, nonce=_CONFIRM_NONCE
    )

    for changed_route in (rotated_route, repriced_route):
        env["state"]["route_digest"] = changed_route
        _assert_refused(
            lambda: signed_prepare(
                runs=fresh_runs,
                resolver=fresh_resolver,
                pt=object(),
                authenticate_service=env["authenticate_service"],
                method="POST",
                path=PATH,
                body=confirm_body,
                boot_headers=confirm_headers,
                issuer=env["issuer"],
                sign=env["issuer_key"].sign,
                clock=env["sign_clock"],
                verify_original=env["verify_original"],
            )
        )
        assert len(store.writes) == writes_after_prepare
        assert store.entities == entities_after_prepare

    env["state"]["route_digest"] = expected_route
    confirm_reply, confirm_proof = signed_prepare(
        runs=fresh_runs,
        resolver=fresh_resolver,
        pt=object(),
        authenticate_service=env["authenticate_service"],
        method="POST",
        path=PATH,
        body=confirm_body,
        boot_headers=confirm_headers,
        issuer=env["issuer"],
        sign=env["issuer_key"].sign,
        clock=env["sign_clock"],
        verify_original=env["verify_original"],
    )
    assert len(store.writes) == writes_after_prepare
    assert store.entities == entities_after_prepare
    _verify_reply_and_proof(
        confirm_reply,
        confirm_proof,
        body=confirm_body,
        issuer=env["issuer"],
        expected_digest=env["record_digest"],
        expected_boot_kid=env["boot_kid"],
    )


def test_signed_prepare_verify_original_type_valid_and_confirm_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_env(monkeypatch)
    store: _FakeStore = env["store"]
    body, headers = env["make_request"](
        operation="prepare", expires_at=_CREATE_EXPIRES, nonce=_PREPARE_NONCE
    )
    before = copy.deepcopy(store.entities)
    writes_before = len(store.writes)

    class _FakeEqualPlan:
        def valid(self) -> bool:
            return True

        def __eq__(self, other: object) -> bool:
            return True

    fake_equal = _FakeEqualPlan()
    assert fake_equal == env["plan"] and env["plan"] == fake_equal and fake_equal.valid()
    bad_plan = replace(env["plan"], allow_until=_utc(_ALLOW_FROM - 1))
    assert type(bad_plan) is ReadyPlan and not bad_plan.valid()
    different_plan = replace(env["plan"], account="key_synthetic_02")
    assert different_plan.valid() and different_plan != env["plan"]

    for returned in (fake_equal, bad_plan, different_plan):
        _assert_refused(
            lambda res=returned: signed_prepare(
                runs=env["runs"],
                resolver=env["resolver"],
                pt=object(),
                authenticate_service=env["authenticate_service"],
                method="POST",
                path=PATH,
                body=body,
                boot_headers=headers,
                issuer=env["issuer"],
                sign=env["issuer_key"].sign,
                clock=env["sign_clock"],
                verify_original=lambda tx, j, s, f, r=res: r,
            )
        )
        assert store.entities == before and len(store.writes) == writes_before and not store.ready

    reply, proof = signed_prepare(
        runs=env["runs"],
        resolver=env["resolver"],
        pt=object(),
        authenticate_service=env["authenticate_service"],
        method="POST",
        path=PATH,
        body=body,
        boot_headers=headers,
        issuer=env["issuer"],
        sign=env["issuer_key"].sign,
        clock=env["sign_clock"],
        verify_original=env["verify_original"],
    )
    _verify_reply_and_proof(
        reply,
        proof,
        body=body,
        issuer=env["issuer"],
        expected_digest=env["record_digest"],
        expected_boot_kid=env["boot_kid"],
    )
    writes_after_prepare = len(store.writes)
    entities_after_prepare = copy.deepcopy(store.entities)

    env["state"]["tx_now"] = _CONFIRM_NOW
    env["state"]["sign_now"] = _CONFIRM_NOW
    fresh_runs = BatchRuns(store, _WORKSPACE, _OWNER, env["tx_clock"])
    fresh_resolver = ManifestResolver(
        store=store,
        scope=env["scope"],
        expected_digest=env["manifest_digest"],
        clock=env["tx_clock"],
        check_live=env["check_live"],
    )
    confirm_body, confirm_headers = env["make_request"](
        operation="confirm", expires_at=_PERMIT_END, nonce=_CONFIRM_NONCE
    )

    for bad_confirm_verifier in (
        lambda tx, j, s, f: fake_equal,
        lambda tx, j, s, f: bad_plan,
        lambda tx, j, s, f: different_plan,
    ):
        _assert_refused(
            lambda verifier=bad_confirm_verifier: signed_prepare(
                runs=fresh_runs,
                resolver=fresh_resolver,
                pt=object(),
                authenticate_service=env["authenticate_service"],
                method="POST",
                path=PATH,
                body=confirm_body,
                boot_headers=confirm_headers,
                issuer=env["issuer"],
                sign=env["issuer_key"].sign,
                clock=env["sign_clock"],
                verify_original=verifier,
            )
        )
        assert len(store.writes) == writes_after_prepare and store.entities == entities_after_prepare

    env["state"]["verify_ok"] = False
    _assert_refused(
        lambda: signed_prepare(
            runs=fresh_runs,
            resolver=fresh_resolver,
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=confirm_body,
            boot_headers=confirm_headers,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
            verify_original=env["verify_original"],
        )
    )
    assert len(store.writes) == writes_after_prepare and store.entities == entities_after_prepare

    env["state"]["verify_ok"] = True
    confirm_reply, confirm_proof = signed_prepare(
        runs=fresh_runs,
        resolver=fresh_resolver,
        pt=object(),
        authenticate_service=env["authenticate_service"],
        method="POST",
        path=PATH,
        body=confirm_body,
        boot_headers=confirm_headers,
        issuer=env["issuer"],
        sign=env["issuer_key"].sign,
        clock=env["sign_clock"],
        verify_original=env["verify_original"],
    )
    assert len(store.writes) == writes_after_prepare and store.entities == entities_after_prepare
    _verify_reply_and_proof(
        confirm_reply,
        confirm_proof,
        body=confirm_body,
        issuer=env["issuer"],
        expected_digest=env["record_digest"],
        expected_boot_kid=env["boot_kid"],
    )
