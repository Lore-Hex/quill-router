"""Immutable v1 preapproved manifest and live resolver for restricted managed batches.

Authenticates a server-owned, canonical, bounded v1 JSON manifest read from
``batch_run_manifest`` against a SHA-256 commitment supplied exclusively by
trusted controller configuration, recomputes the recorded restricted frame
digest from stored terms, re-reads the registered ``GatewayBoot`` inside the
active transaction, and requires a live server approval callback on every
attempt. Works identically for creation (``reserve_ready``) and read-only
original confirmation (``confirm_admission``), including across transaction
retries and fresh processes.

The resolver reads without writing or caching plans across attempts.
The admit function binds the caller and invokes the creator. Only creation
writes an admission. Matching stored hashes alone never
certifies live permission, and reading an expired original create query during
confirmation never grants new permission. The caller remains responsible for
authenticating the creator, the original signed classification, policy
provisioning, and every live attempt.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any

from trusted_router.gateway_boot import GATEWAY_BOOT_KIND
from trusted_router.receipt_keys import (
    GCP_ATTESTATION_KIND,
    is_canonical_receipt_kid,
    receipt_kid,
)
from trusted_router.sealed_budget import Budget
from trusted_router.sealed_ready import MAX_COUNT, ReadyPlan
from trusted_router.services import batch_creator
from trusted_router.services.batch_booking import route_digest as booking_route_digest
from trusted_router.services.batch_classification import Pin, Query
from trusted_router.services.batch_frame import _HIDDEN_MODEL, restricted_digest
from trusted_router.services.batch_runs import Binding, Job, RunRefused
from trusted_router.storage_batch_runs import BatchRuns, EntityStore, PinnedAdmission, Shape, _scope
from trusted_router.storage_models import GatewayBoot

__all__ = [
    "MANIFEST_KIND",
    "MANIFEST_VERSION",
    "MAX_MANIFEST_BYTES",
    "CreatorScope",
    "LiveApproval",
    "Manifest",
    "ManifestResolver",
    "admit",
    "manifest_digest",
    "manifest_value",
    "route_digest",
]

MANIFEST_KIND = "batch_run_manifest"
MANIFEST_VERSION = 1
MAX_MANIFEST_BYTES = 8192

_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_MAX_TIME = 253_402_300_799
_MAX_SEQUENCE = (1 << 64) - 1
_MAX_READY_TOTAL = 1 << 53
_ZERO_DIGEST = "0" * 64

_HEX32_RE = re.compile(r"\A[a-f0-9]{32}\Z", re.ASCII)
_HEX64_RE = re.compile(r"\A[a-f0-9]{64}\Z", re.ASCII)
_IMAGE_RE = re.compile(r"\Asha256:[a-f0-9]{64}\Z", re.ASCII)
_ROUTE_TOKEN_RE = re.compile(r"\A[A-Za-z0-9_./:@+-]{1,256}\Z", re.ASCII)

_TOP_KEYS = frozenset({
    "v",
    "workspace_id",
    "owner",
    "run",
    "generation",
    "work_deadline",
    "batch_id",
    "body_bytes",
    "shape",
    "create",
    "pin",
    "plan",
    "sequence",
    "route_digest",
})
_SHAPE_KEYS = frozenset({"phase", "job", "text_bytes", "max_tokens"})
_CREATE_KEYS = frozenset({"nonce", "expires_at"})
_PIN_KEYS = frozenset({"boot_id", "kid", "image_digest", "valid_until"})
_PLAN_KEYS = frozenset({
    "authority",
    "account",
    "unit_maximum",
    "references",
    "allow_from",
    "allow_until",
    "close_from",
    "assignment_until",
})


def _exact_int(value: object, low: int, high: int, message: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise RunRefused(message)
    return value


def _require_str(value: object, max_len: int, message: str) -> str:
    if type(value) is not str or not 1 <= len(value) <= max_len:
        raise RunRefused(message)
    return value


def _require_hex32(value: object, message: str) -> str:
    if type(value) is not str or _HEX32_RE.fullmatch(value) is None:
        raise RunRefused(message)
    return value


def _require_digest(value: object, message: str) -> str:
    if type(value) is not str or _HEX64_RE.fullmatch(value) is None or value == _ZERO_DIGEST:
        raise RunRefused(message)
    return value


def _canonical_json(value: dict[str, Any]) -> bytes:
    try:
        return json.dumps(
            value,
            separators=(",", ":"),
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeEncodeError):
        raise RunRefused("non-canonical manifest value") from None


def _as_utc(seconds: int) -> dt.datetime:
    _exact_int(seconds, 1, _MAX_TIME, "invalid scheduling time")
    return dt.datetime.fromtimestamp(seconds, dt.UTC)


def _utc_seconds(value: object, message: str) -> int:
    if type(value) is not dt.datetime:
        raise RunRefused(message)
    if value.tzinfo is None or value.utcoffset() != dt.timedelta(0):
        raise RunRefused(message)
    if value.microsecond != 0:
        raise RunRefused(message)
    nanosecond = getattr(value, "nanosecond", None)
    if nanosecond is not None and (type(nanosecond) is not int or nanosecond != 0):
        raise RunRefused(message)
    delta = value - _EPOCH
    if delta.microseconds != 0:
        raise RunRefused(message)
    return _exact_int(delta.days * 86400 + delta.seconds, 1, _MAX_TIME, message)


def route_digest(provider: str, model: str, revision: str, unit_maximum: int) -> str:
    """Return canonical SHA-256 of restricted route terms without persisting text."""
    if type(provider) is not str or _ROUTE_TOKEN_RE.fullmatch(provider) is None:
        raise RunRefused("invalid route provider")
    if type(model) is not str or model != _HIDDEN_MODEL:
        raise RunRefused("unsupported route model")
    if type(revision) is not str or _ROUTE_TOKEN_RE.fullmatch(revision) is None:
        raise RunRefused("invalid route revision")
    _exact_int(unit_maximum, 1, _MAX_READY_TOTAL, "invalid route unit maximum")
    return booking_route_digest(provider, model, revision, unit_maximum)


@dataclass(frozen=True, repr=False, slots=True)
class Manifest:
    """Verified server-owned preapproved manifest decoded from durable storage."""

    job: Job
    shape: Shape
    create: Query
    pin: Pin
    plan: ReadyPlan
    sequence: int
    route_digest: str
    record_digest: str
    manifest_digest: str


@dataclass(frozen=True, repr=False, slots=True)
class CreatorScope:
    """Authenticated caller scope that must match the manifest on every attempt."""

    job: Job
    shape: Shape
    authority: str
    unit_maximum: int
    boot_id: str
    sequence: int
    run_starts_at: int

    def __post_init__(self) -> None:
        if type(self.job) is not Job or type(self.job.binding) is not Binding:
            raise RunRefused("invalid creator job")
        if self.job.kind != "managed" or not 1 <= self.job.quantity <= MAX_COUNT:
            raise RunRefused("invalid creator job")
        _require_digest(self.job.binding.api_key_lookup_hash, "invalid owner")
        if type(self.shape) is not Shape:
            raise RunRefused("invalid creator shape")
        self.shape.check(self.job)
        _require_digest(self.authority, "invalid authority")
        _exact_int(self.unit_maximum, 1, _MAX_READY_TOTAL, "invalid ready budget")
        if self.job.quantity * self.unit_maximum > _MAX_READY_TOTAL:
            raise RunRefused("invalid ready budget")
        _require_hex32(self.boot_id, "invalid boot")
        _exact_int(self.sequence, 1, _MAX_SEQUENCE, "invalid permission sequence")
        _exact_int(
            self.run_starts_at,
            1,
            self.job.binding.work_deadline - 1,
            "invalid run interval",
        )


@dataclass(frozen=True, repr=False, slots=True)
class LiveApproval:
    """Fresh live roster, route commitment, and external approval returned inside the active transaction."""

    pins: tuple[Pin, ...]
    accepted_images: frozenset[str]
    approved: bool
    route_digest: str

    def __post_init__(self) -> None:
        if type(self.approved) is not bool:
            raise RunRefused("invalid live approval")
        if type(self.pins) is not tuple or not all(type(pin) is Pin for pin in self.pins):
            raise RunRefused("invalid boot roster")
        if (
            len({pin.boot_id for pin in self.pins}) != len(self.pins)
            or len({pin.kid for pin in self.pins}) != len(self.pins)
        ):
            raise RunRefused("duplicate boot roster")
        if type(self.accepted_images) is not frozenset or not all(
            type(image) is str and _IMAGE_RE.fullmatch(image) is not None
            for image in self.accepted_images
        ):
            raise RunRefused("invalid accepted images")
        _require_digest(self.route_digest, "invalid route digest")


LiveCheck = Callable[[Any, Manifest, GatewayBoot, int], LiveApproval | None]


def _build_manifest(
    *,
    job: Job,
    shape: Shape,
    create: Query,
    pin: Pin,
    plan: ReadyPlan,
    sequence: int,
    route_digest: str,
) -> tuple[dict[str, Any], bytes, str]:
    if type(job) is not Job or type(job.binding) is not Binding or job.kind != "managed":
        raise RunRefused("invalid manifest job")
    if type(shape) is not Shape:
        raise RunRefused("invalid manifest shape")
    if type(create) is not Query or create.operation != "create":
        raise RunRefused("invalid manifest create query")
    if type(pin) is not Pin:
        raise RunRefused("invalid manifest pin")
    if type(plan) is not ReadyPlan or not plan.valid():
        raise RunRefused("invalid ready plan")
    _exact_int(sequence, 1, _MAX_SEQUENCE, "invalid permission sequence")
    _require_digest(route_digest, "invalid route digest")

    record_digest = restricted_digest(job, shape, create)
    if pin.boot_id != create.boot_id:
        raise RunRefused("different create boot")
    if pin.valid_until < create.expires_at:
        raise RunRefused("pin shorter than create query")

    unit_maximum = plan.budget.per_item_maximum
    if type(unit_maximum) is not int or unit_maximum < 1:
        raise RunRefused("invalid ready budget")
    if not 1 <= job.quantity <= MAX_COUNT or job.quantity * unit_maximum > _MAX_READY_TOTAL:
        raise RunRefused("invalid ready budget")
    if plan.workspace != job.binding.workspace_id:
        raise RunRefused("different plan workspace")
    expected_budget = Budget(
        run_id=_scope(job.binding),
        authority=plan.budget.authority,
        owner=job.binding.api_key_lookup_hash,
        batch=job.batch_id,
        count=job.quantity,
        per_item_maximum=unit_maximum,
    )
    if plan.budget != expected_budget:
        raise RunRefused("different plan budget")

    allow_from_s = _utc_seconds(plan.allow_from, "invalid allow_from")
    allow_until_s = _utc_seconds(plan.allow_until, "invalid allow_until")
    close_from_s = _utc_seconds(plan.close_from, "invalid close_from")
    assignment_until_s = _utc_seconds(plan.assignment_until, "invalid assignment_until")
    if assignment_until_s > job.binding.work_deadline:
        raise RunRefused("plan exceeds work deadline")

    value: dict[str, Any] = {
        "v": MANIFEST_VERSION,
        "workspace_id": job.binding.workspace_id,
        "owner": job.binding.api_key_lookup_hash,
        "run": job.binding.run,
        "generation": job.binding.generation,
        "work_deadline": job.binding.work_deadline,
        "batch_id": job.batch_id,
        "body_bytes": job.body_bytes,
        "shape": {
            "phase": shape.phase,
            "job": shape.job,
            "text_bytes": shape.text_bytes,
            "max_tokens": shape.max_tokens,
        },
        "create": {
            "nonce": create.nonce,
            "expires_at": create.expires_at,
        },
        "pin": {
            "boot_id": pin.boot_id,
            "kid": pin.kid,
            "image_digest": pin.image_digest,
            "valid_until": pin.valid_until,
        },
        "plan": {
            "authority": plan.budget.authority,
            "account": plan.account,
            "unit_maximum": unit_maximum,
            "references": list(plan.references),
            "allow_from": allow_from_s,
            "allow_until": allow_until_s,
            "close_from": close_from_s,
            "assignment_until": assignment_until_s,
        },
        "sequence": sequence,
        "route_digest": route_digest,
    }
    encoded = _canonical_json(value)
    if len(encoded) > MAX_MANIFEST_BYTES:
        raise RunRefused("manifest exceeds size limit")
    return value, encoded, record_digest


def manifest_value(
    *,
    job: Job,
    shape: Shape,
    create: Query,
    pin: Pin,
    plan: ReadyPlan,
    sequence: int,
    route_digest: str,
) -> dict[str, Any]:
    """Return the canonical, minimal bounded v1 JSON value from server terms."""
    value, _, _ = _build_manifest(
        job=job,
        shape=shape,
        create=create,
        pin=pin,
        plan=plan,
        sequence=sequence,
        route_digest=route_digest,
    )
    return value


def manifest_digest(
    *,
    job: Job,
    shape: Shape,
    create: Query,
    pin: Pin,
    plan: ReadyPlan,
    sequence: int,
    route_digest: str,
) -> str:
    """Return the expected SHA-256 commitment purely from trusted server terms."""
    _, encoded, _ = _build_manifest(
        job=job,
        shape=shape,
        create=create,
        pin=pin,
        plan=plan,
        sequence=sequence,
        route_digest=route_digest,
    )
    return hashlib.sha256(encoded).hexdigest()


def _require_mapping(value: object, expected_keys: frozenset[str], message: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != expected_keys:
        raise RunRefused(message)
    return value


def _decode_manifest(raw: object, *, expected_digest: str) -> Manifest:
    top = _require_mapping(raw, _TOP_KEYS, "invalid manifest record")
    _exact_int(top["v"], MANIFEST_VERSION, MANIFEST_VERSION, "unsupported manifest version")

    workspace_id = _require_str(top["workspace_id"], 512, "invalid manifest workspace")
    owner = _require_str(top["owner"], 64, "invalid manifest owner")
    run = _require_str(top["run"], 40, "invalid manifest run")
    generation = _exact_int(top["generation"], 1, _MAX_SEQUENCE, "invalid manifest generation")
    work_deadline = _exact_int(top["work_deadline"], 2, _MAX_TIME, "invalid work deadline")
    batch_id = _require_str(top["batch_id"], 38, "invalid manifest batch")
    body_bytes = _exact_int(top["body_bytes"], 1, 10 << 20, "invalid manifest body size")
    sequence = _exact_int(top["sequence"], 1, _MAX_SEQUENCE, "invalid permission sequence")
    route_hash = _require_digest(top["route_digest"], "invalid route digest")

    raw_shape = _require_mapping(top["shape"], _SHAPE_KEYS, "invalid manifest shape")
    phase = _require_str(raw_shape["phase"], 32, "invalid manifest phase")
    slot = _require_str(raw_shape["job"], 10, "invalid manifest slot")
    text_bytes = _exact_int(raw_shape["text_bytes"], 64, 1 << 20, "invalid manifest text size")
    max_tokens = _exact_int(raw_shape["max_tokens"], 2, 1_000_000, "invalid manifest tokens")

    raw_create = _require_mapping(top["create"], _CREATE_KEYS, "invalid manifest create query")
    nonce = _require_str(raw_create["nonce"], 32, "invalid create nonce")
    create_expires = _exact_int(raw_create["expires_at"], 2, _MAX_TIME, "invalid create expiry")

    raw_pin = _require_mapping(top["pin"], _PIN_KEYS, "invalid manifest pin")
    boot_id = _require_str(raw_pin["boot_id"], 32, "invalid manifest boot")
    kid = _require_str(raw_pin["kid"], 256, "invalid manifest kid")
    image_digest = _require_str(raw_pin["image_digest"], 71, "invalid manifest image")
    pin_valid_until = _exact_int(raw_pin["valid_until"], 1, _MAX_TIME, "invalid pin expiry")

    raw_plan = _require_mapping(top["plan"], _PLAN_KEYS, "invalid manifest plan")
    authority = _require_digest(raw_plan["authority"], "invalid manifest authority")
    account = _require_str(raw_plan["account"], 512, "invalid manifest account")
    unit_maximum = _exact_int(raw_plan["unit_maximum"], 1, _MAX_READY_TOTAL, "invalid budget")
    raw_refs = raw_plan["references"]
    if type(raw_refs) is not list or not 1 <= len(raw_refs) <= MAX_COUNT:
        raise RunRefused("invalid manifest references")
    references = tuple(_require_digest(ref, "invalid manifest reference") for ref in raw_refs)
    allow_from = _as_utc(raw_plan["allow_from"])
    allow_until = _as_utc(raw_plan["allow_until"])
    close_from = _as_utc(raw_plan["close_from"])
    assignment_until = _as_utc(raw_plan["assignment_until"])

    binding = Binding(workspace_id, owner, run, generation, work_deadline)
    job = Job(binding, batch_id, "managed", len(references), body_bytes)
    shape = Shape(phase, slot, text_bytes, max_tokens, 0, "")
    pin = Pin(boot_id, kid, image_digest, pin_valid_until)
    create = Query(owner, pin.boot_id, create_expires, nonce, "create", 1)
    budget = Budget(_scope(binding), authority, owner, batch_id, len(references), unit_maximum)
    plan = ReadyPlan(
        budget=budget,
        workspace=workspace_id,
        account=account,
        references=references,
        allow_from=allow_from,
        allow_until=allow_until,
        close_from=close_from,
        assignment_until=assignment_until,
    )

    _, rebuilt_bytes, record_digest = _build_manifest(
        job=job,
        shape=shape,
        create=create,
        pin=pin,
        plan=plan,
        sequence=sequence,
        route_digest=route_hash,
    )
    raw_bytes = _canonical_json(top)
    if len(raw_bytes) > MAX_MANIFEST_BYTES or raw_bytes != rebuilt_bytes:
        raise RunRefused("non-canonical manifest record")
    actual_digest = hashlib.sha256(raw_bytes).hexdigest()
    if not hmac.compare_digest(actual_digest, expected_digest):
        raise RunRefused("manifest digest mismatch")

    return Manifest(
        job=job,
        shape=shape,
        create=create,
        pin=pin,
        plan=plan,
        sequence=sequence,
        route_digest=route_hash,
        record_digest=record_digest,
        manifest_digest=actual_digest,
    )


def _verify_gateway_boot(boot: object, pin: Pin) -> GatewayBoot:
    if type(boot) is not GatewayBoot:
        raise RunRefused("missing gateway boot")
    try:
        verified = boot.verified
        attestation_kind = boot.attestation_kind
        kid = boot.kid
        image_digest = boot.image_digest
        jwk = boot.jwk
        # The registration has no expiry. A live authenticated roster
        # supplies the deadline in its exact pin. Refuse extra boot fields.
        if set(vars(boot)) != {item.name for item in fields(GatewayBoot)}:
            raise RunRefused("invalid registration fields")
    except AttributeError:
        raise RunRefused("incomplete gateway boot") from None

    if verified is not True:
        raise RunRefused("unverified gateway boot")
    if type(attestation_kind) is not str or attestation_kind != GCP_ATTESTATION_KIND:
        raise RunRefused("invalid boot attestation")
    if type(kid) is not str or not is_canonical_receipt_kid(kid) or kid != pin.kid:
        raise RunRefused("different boot kid")
    if type(image_digest) is not str or image_digest != pin.image_digest:
        raise RunRefused("different boot image")
    if type(jwk) is not dict:
        raise RunRefused("invalid boot jwk")
    try:
        derived_kid = receipt_kid(jwk)
    except (TypeError, ValueError, KeyError):
        raise RunRefused("invalid boot jwk") from None
    if type(derived_kid) is not str or derived_kid != pin.kid:
        raise RunRefused("different boot jwk")

    return boot


@dataclass(frozen=True, repr=False, slots=True)
class ManifestResolver:
    """Callable resolver for services.batch_creator.reserve_ready and confirm_admission."""

    store: EntityStore
    scope: CreatorScope
    expected_digest: str
    clock: Callable[[Any], int]
    check_live: LiveCheck

    def __post_init__(self) -> None:
        if not callable(getattr(self.store, "_read_entity_tx", None)):
            raise RunRefused("invalid manifest store")
        if type(self.scope) is not CreatorScope:
            raise RunRefused("invalid creator scope")
        _require_digest(self.expected_digest, "invalid manifest digest")
        if not callable(self.clock):
            raise RunRefused("invalid clock")
        if not callable(self.check_live):
            raise RunRefused("invalid live approval callback")

    def __call__(
        self,
        tx: Any,
        job: Job,
        shape: Shape,
        record_digest: str,
    ) -> ReadyPlan:
        # Standalone read for diagnostics. Only admit binds a live permit.
        return self._resolve(tx, job, shape, record_digest, permit_end=None)

    def _resolve(self, tx: Any, job: Job, shape: Shape, record_digest: str, *, permit_end: int | None) -> ReadyPlan:
        if tx is None:
            raise RunRefused("missing transaction")
        if type(job) is not Job or type(shape) is not Shape:
            raise RunRefused("invalid pinned work")
        _require_digest(record_digest, "invalid record digest")
        if job != self.scope.job or shape != self.scope.shape:
            raise RunRefused("different caller scope")

        now = self.clock(tx)
        _exact_int(now, 1, _MAX_TIME, "invalid clock")
        binding = self.scope.job.binding
        if not self.scope.run_starts_at <= now < binding.work_deadline:
            raise RunRefused("run inactive")

        owner = binding.api_key_lookup_hash
        batch_id = self.scope.job.batch_id
        raw = self.store._read_entity_tx(tx, MANIFEST_KIND, owner + ":" + batch_id, dict)
        manifest = _decode_manifest(raw, expected_digest=self.expected_digest)

        if manifest.job != self.scope.job or manifest.shape != self.scope.shape:
            raise RunRefused("different manifest work")
        if not hmac.compare_digest(manifest.record_digest, record_digest):
            raise RunRefused("different record digest")
        if manifest.pin.boot_id != self.scope.boot_id or manifest.create.boot_id != self.scope.boot_id:
            raise RunRefused("different manifest boot")
        if manifest.sequence != self.scope.sequence:
            raise RunRefused("different permission sequence")

        expected_budget = Budget(
            run_id=_scope(binding),
            authority=self.scope.authority,
            owner=owner,
            batch=batch_id,
            count=self.scope.job.quantity,
            per_item_maximum=self.scope.unit_maximum,
        )
        if manifest.plan.budget != expected_budget:
            raise RunRefused("different manifest budget")
        if manifest.plan.workspace != binding.workspace_id:
            raise RunRefused("different manifest workspace")
        if (
            manifest.plan.allow_from < _as_utc(self.scope.run_starts_at)
            or manifest.plan.assignment_until > _as_utc(binding.work_deadline)
        ):
            raise RunRefused("manifest plan outside run")

        now_dt = _as_utc(now)
        if now_dt >= manifest.plan.allow_until:
            raise RunRefused("plan allow window closed")
        if now >= manifest.pin.valid_until:
            raise RunRefused("boot pin expired")
        if permit_end is not None and permit_end > manifest.pin.valid_until:
            raise RunRefused("boot pin shorter than permission")

        registration = self.store._read_entity_tx(tx, GATEWAY_BOOT_KIND, manifest.pin.kid, GatewayBoot)
        boot = _verify_gateway_boot(registration, manifest.pin)

        live = self.check_live(tx, manifest, boot, now)
        if type(live) is not LiveApproval or live.approved is not True:
            raise RunRefused("live approval refused")
        trusted_pin = next((p for p in live.pins if p.boot_id == manifest.pin.boot_id), None)
        if trusted_pin != manifest.pin:
            raise RunRefused("untrusted boot pin")
        if boot.image_digest not in live.accepted_images:
            raise RunRefused("unaccepted boot image")
        live_route_digest = _require_digest(
            getattr(live, "route_digest", None), "invalid live route digest"
        )
        if not hmac.compare_digest(live_route_digest, manifest.route_digest):
            raise RunRefused("different live route digest")

        after = self.clock(tx)
        _exact_int(after, now, _MAX_TIME, "invalid clock")
        after_dt = _as_utc(after)
        if (
            after >= binding.work_deadline
            or after >= manifest.pin.valid_until
            or after_dt >= manifest.plan.allow_until
        ):
            raise RunRefused("manifest expired before commit")

        return manifest.plan


def admit(
    runs: BatchRuns,
    resolver: ManifestResolver,
    *,
    record_digest: str,
    authenticated_boot: str,
    sequence: int,
    pt: Any,
    confirm: bool,
    verify_original: Callable[[Any, Job, Shape, str], ReadyPlan | None],
) -> PinnedAdmission:
    """Bind one authenticated request and one complete permit to the approved manifest.

    Live policy must allow the whole permit window. The issuer supplies a fresh
    authenticated boot and sequence even for confirmation. The manifest and its
    commitment must have independent server provenance.
    """
    if (
        type(runs) is not BatchRuns
        or type(resolver) is not ManifestResolver
        or type(confirm) is not bool
    ):
        raise RunRefused("invalid creator")
    if not callable(verify_original):
        raise RunRefused("invalid original verifier")
    scope = resolver.scope
    _require_hex32(authenticated_boot, "invalid caller boot")
    _exact_int(sequence, 1, _MAX_SEQUENCE, "invalid caller sequence")
    if (runs._store is not resolver.store or authenticated_boot != scope.boot_id
            or sequence != scope.sequence or runs._owner != scope.job.binding.api_key_lookup_hash
            or runs._workspace != scope.job.binding.workspace_id):
        raise RunRefused("different creator scope")

    def bound(tx: Any, job: Job, shape: Shape, frame: str) -> ReadyPlan:
        run, policy = runs._current(tx)
        permit = runs._permission(tx, run, policy, authenticated_boot)
        if (run.binding != scope.job.binding or run.starts_at != scope.run_starts_at
                or permit is None or permit.sequence != sequence):
            raise RunRefused("different live permission")
        plan = resolver._resolve(tx, job, shape, frame, permit_end=permit.valid_until)
        verified = verify_original(tx, job, shape, frame)
        if type(verified) is not ReadyPlan or verified.valid() is not True or verified != plan:
            raise RunRefused("different original request")
        return plan

    operation = batch_creator.confirm_admission if confirm else batch_creator.reserve_ready
    return operation(
        runs, scope.job, scope.shape, record_digest=record_digest, boot_id=authenticated_boot,
        sequence=sequence, authority=scope.authority, unit_maximum=scope.unit_maximum,
        resolve=bound, pt=pt,
    )
