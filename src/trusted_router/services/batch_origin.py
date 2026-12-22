"""Read-only historical classification origin verification for restricted managed batches.

Verifies independently provisioned server terms and a stored ``batch_run_origin``
row containing the original Ed25519-signed restricted classification proof.
The resolver compares historical evidence with independent server terms
on every attempt. The proof cannot grant live permission. Live authorization remains in
``signed_prepare`` and ``ManifestResolver``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from trusted_router.detached_jws import TrustedKey, b64encode, canonical, verify
from trusted_router.gateway_boot import boot_auth_digest
from trusted_router.sealed_ready import ReadyPlan
from trusted_router.services.batch_classification import PATH, Classification, Pin, Query
from trusted_router.services.batch_manifest import (
    CreatorScope,
    LiveCheck,
    ManifestResolver,
    _build_manifest,
    _require_digest,
)
from trusted_router.services.batch_prepare import signed_prepare
from trusted_router.services.batch_reply import PURPOSE, ReplyIssuer
from trusted_router.services.batch_runs import Job, RunRefused
from trusted_router.services.batch_transport import MAX_PROOF_LENGTH
from trusted_router.storage_batch_runs import BatchRuns, EntityStore, Shape

__all__ = [
    "ORIGIN_KIND",
    "OriginalApproval",
    "OriginalResolver",
    "ProvisionedAdmission",
    "origin_value",
]

ORIGIN_KIND = "batch_run_origin"
_ORIGIN_VERSION = 1
_TYPE = PURPOSE + "+jws"
_REFUSED = "batch origin unavailable"
_ORIGIN_KEYS = frozenset({"v", "manifest_digest", "classified_at", "proof"})


def _validate_approval(
    approval: OriginalApproval, job: Job, shape: Shape,
) -> tuple[dict[str, Any], str]:
    """Rebuild the manifest and recorded frame together from the authorized terms."""
    if type(approval) is not OriginalApproval:
        raise RunRefused(_REFUSED)
    scope = approval.scope
    create = approval.create
    pin = approval.pin
    plan = approval.plan
    route_digest = approval.route_digest
    issuer = approval.issuer
    classified_at = approval.classified_at
    expected_digest = approval.expected_digest

    if (
        type(scope) is not CreatorScope
        or type(create) is not Query
        or type(pin) is not Pin
        or type(plan) is not ReadyPlan
        or type(issuer) is not ReplyIssuer
        or type(classified_at) is not int
    ):
        raise RunRefused(_REFUSED)

    _require_digest(expected_digest, _REFUSED)

    scope.__post_init__()
    create.__post_init__()
    pin.__post_init__()
    issuer.__post_init__()
    if type(job) is not Job or type(shape) is not Shape or job != scope.job or shape != scope.shape:
        raise RunRefused(_REFUSED)
    binding = job.binding
    if (
        type(create.operation) is not str
        or create.operation != "create"
        or create.api_key_lookup_hash != binding.api_key_lookup_hash
        or create.boot_id != scope.boot_id
        or pin.boot_id != scope.boot_id
        or plan.budget.authority != scope.authority
        or plan.budget.per_item_maximum != scope.unit_maximum
        or issuer.kid == pin.kid
    ):
        raise RunRefused(_REFUSED)

    if plan.allow_from < dt.datetime.fromtimestamp(scope.run_starts_at, dt.UTC):
        raise RunRefused(_REFUSED)

    # Historical observation only: never compare to wall-clock time.
    if not scope.run_starts_at <= classified_at < binding.work_deadline:
        raise RunRefused(_REFUSED)
    create.check_time(classified_at)
    if classified_at < issuer.valid_from or create.expires_at > issuer.valid_until:
        raise RunRefused(_REFUSED)
    if classified_at >= pin.valid_until or create.expires_at > pin.valid_until:
        raise RunRefused(_REFUSED)

    value, encoded, frame = _build_manifest(
        job=job,
        shape=shape,
        create=create,
        pin=pin,
        plan=plan,
        sequence=scope.sequence,
        route_digest=route_digest,
    )
    if not hmac.compare_digest(hashlib.sha256(encoded).hexdigest(), expected_digest):
        raise RunRefused(_REFUSED)
    return value, frame


def _verified_origin_row(approval: OriginalApproval, proof: str) -> dict[str, Any]:
    if type(proof) is not str or not 1 <= len(proof) <= MAX_PROOF_LENGTH:
        raise RunRefused(_REFUSED)
    binding = approval.scope.job.binding
    create = approval.create
    classification = Classification(create, binding.workspace_id, "restricted", binding)
    request_digest = boot_auth_digest("POST", PATH, create.encode()).hex()
    response_digest = hashlib.sha256(classification.encode()).hexdigest()
    expected_payload = canonical({
        "boot_kid": approval.pin.kid,
        "request_sha256": request_digest,
        "response_sha256": response_digest,
    })

    issuer = approval.issuer
    trusted = TrustedKey(issuer.kid, PURPOSE, b64encode(issuer.public))
    claims, matched_key, payload = verify(proof, (trusted,), _TYPE, PURPOSE)
    if (
        matched_key != trusted
        or type(claims) is not dict
        or type(payload) is not bytes
        or not hmac.compare_digest(payload, expected_payload)
    ):
        raise RunRefused(_REFUSED)

    return {
        "v": _ORIGIN_VERSION,
        "manifest_digest": approval.expected_digest,
        "classified_at": approval.classified_at,
        "proof": proof,
    }


@dataclass(frozen=True, repr=False, slots=True)
class OriginalApproval:
    """Independently approved terms, never populated from a caller or manifest row.

    The issuer signs only the classification exchange. The server independently
    supplies its observation time, schedule, price, route and manifest commitment.
    """

    scope: CreatorScope
    create: Query
    pin: Pin
    plan: ReadyPlan
    route_digest: str
    issuer: ReplyIssuer
    classified_at: int
    expected_digest: str

    def __post_init__(self) -> None:
        try:
            _validate_approval(self, self.scope.job, self.scope.shape)
        except Exception:
            raise RunRefused(_REFUSED) from None

    @property
    def entity_id(self) -> str:
        self.__post_init__()
        return self._entity_id()

    def _entity_id(self) -> str:
        return f"{self.scope.job.binding.api_key_lookup_hash}:{self.create.nonce}"


def _verified_rows(
    approval: OriginalApproval, proof: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    manifest, _ = _validate_approval(approval, approval.scope.job, approval.scope.shape)
    return _verified_origin_row(approval, proof), manifest


def origin_value(approval: OriginalApproval, proof: str) -> dict[str, Any]:
    """Verify historical classification evidence and return the compact v1 value."""
    try:
        value, _ = _verified_rows(approval, proof)
        return value
    except Exception:
        raise RunRefused(_REFUSED) from None


@dataclass(frozen=True, repr=False, slots=True)
class OriginalResolver:
    """Read-only verify_original adapter backed by one batch_run_origin row."""

    store: EntityStore
    approval: OriginalApproval

    def __post_init__(self) -> None:
        try:
            if type(self) is not OriginalResolver:
                raise RunRefused(_REFUSED)
            if not callable(getattr(self.store, "_read_entity_tx", None)):
                raise RunRefused(_REFUSED)
            if type(self.approval) is not OriginalApproval:
                raise RunRefused(_REFUSED)
        except Exception:
            raise RunRefused(_REFUSED) from None

    def __call__(
        self,
        tx: Any,
        job: Job,
        shape: Shape,
        record_digest: str,
    ) -> ReadyPlan:
        try:
            if type(self) is not OriginalResolver:
                raise RunRefused(_REFUSED)
            if not callable(getattr(self.store, "_read_entity_tx", None)):
                raise RunRefused(_REFUSED)
            if tx is None:
                raise RunRefused(_REFUSED)
            _require_digest(record_digest, _REFUSED)
            _, frame = _validate_approval(self.approval, job, shape)
            if not hmac.compare_digest(frame, record_digest):
                raise RunRefused(_REFUSED)

            raw = self.store._read_entity_tx(tx, ORIGIN_KIND, self.approval._entity_id(), dict)
            if (
                type(raw) is not dict
                or len(raw) != len(_ORIGIN_KEYS)
                or not all(type(key) is str for key in raw)
                or set(raw) != _ORIGIN_KEYS
                or type(raw["v"]) is not int
                or type(raw["classified_at"]) is not int
                or type(raw["manifest_digest"]) is not str
                or raw != _verified_origin_row(self.approval, raw["proof"])
            ):
                raise RunRefused(_REFUSED)
            return self.approval.plan
        except Exception:
            raise RunRefused(_REFUSED) from None


@dataclass(frozen=True, slots=True, repr=False)
class ProvisionedAdmission:
    """One controller delegate with a single server approval for both reads.

    The historical issuer can differ from the active reply issuer. A current
    permission, verified boot and live route are still required on each attempt.
    """

    runs: BatchRuns
    approval: OriginalApproval
    check_live: LiveCheck
    pt: Any
    issuer: ReplyIssuer
    sign: Callable[[bytes], bytes]
    clock: Callable[[], int]

    def __call__(
        self,
        *,
        authenticate_service: Callable[[], bool],
        method: str,
        path: str,
        body: bytes,
        boot_headers: tuple[str, ...],
    ) -> tuple[bytes, str]:
        try:
            if type(self.runs) is not BatchRuns or type(self.approval) is not OriginalApproval:
                raise RunRefused(_REFUSED)
            original = OriginalResolver(self.runs._store, self.approval)
            resolver = ManifestResolver(
                store=original.store,
                scope=self.approval.scope,
                expected_digest=self.approval.expected_digest,
                clock=self.runs._clock,
                check_live=self.check_live,
            )
            return signed_prepare(
                runs=self.runs, resolver=resolver, pt=self.pt, issuer=self.issuer,
                sign=self.sign, clock=self.clock, verify_original=original,
                authenticate_service=authenticate_service, method=method, path=path,
                body=body, boot_headers=boot_headers,
            )
        except Exception:
            raise RunRefused(_REFUSED) from None
