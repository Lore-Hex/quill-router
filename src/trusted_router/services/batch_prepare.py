"""Authenticated internal preparation and confirmation of restricted managed batches.

Supply the actual single-route method, raw path, exact canonical body and every
boot header value before normalization. The runs boundary, manifest resolver,
service authenticator, original-request verifier and dedicated Ed25519 reply
signer are trusted server dependencies. Return one request-bound proof header
alongside the RecoveryReply body over authenticated transport. Refuse every
error with a constant RunRefused. Signing after commit may fail; treat any
refusal as uncertain and non-authorizing, and confirm only with a fresh signed
confirmation request.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

from trusted_router.detached_jws import TrustedKey, b64encode, canonical, verify
from trusted_router.gateway_boot import (
    BootAuthHeader,
    boot_auth_digest,
    parse_boot_auth_header,
)
from trusted_router.receipt_keys import b64url_decode, is_canonical_receipt_kid
from trusted_router.sealed_ready import ReadyPlan
from trusted_router.services import batch_creator, batch_manifest
from trusted_router.services.batch_classification import (
    PATH,
    _check,
    _decode,
    _encode,
    _text,
    _time,
    _verify_pinned_query,
)
from trusted_router.services.batch_manifest import LiveApproval, Manifest, ManifestResolver
from trusted_router.services.batch_recovery import RecoveryReply
from trusted_router.services.batch_reply import PROOF_HEADER as PROOF_HEADER
from trusted_router.services.batch_reply import PURPOSE, ReplyIssuer
from trusted_router.services.batch_runs import Job, Reservation, RunRefused
from trusted_router.storage_batch_runs import BatchRuns, PinnedAdmission, Shape
from trusted_router.storage_models import GatewayBoot

__all__ = ["PROOF_HEADER", "PrepareQuery", "signed_prepare"]

_TYPE = PURPOSE + "+jws"
_MAX_UINT64 = (1 << 64) - 1
_ZERO_DIGEST = "0" * 64


@dataclass(frozen=True, repr=False)
class PrepareQuery:
    api_key_lookup_hash: str
    batch_id: str
    boot_id: str
    expires_at: int
    nonce: str
    operation: Literal["prepare", "confirm"]
    record_digest: str
    run_generation: int
    sequence: int
    v: int

    def __post_init__(self) -> None:
        _check(type(self.v) is int and self.v == 1)
        _check(type(self.operation) is str and self.operation in ("prepare", "confirm"))
        _text("[a-f0-9]{64}", self.api_key_lookup_hash)
        _text("batch_[a-f0-9]{32}", self.batch_id)
        _text("[a-f0-9]{32}", self.boot_id)
        _text("[a-f0-9]{32}", self.nonce)
        _text("[a-f0-9]{64}", self.record_digest)
        _check(self.record_digest != _ZERO_DIGEST)
        _time(self.expires_at)
        _check(type(self.run_generation) is int and 1 <= self.run_generation <= _MAX_UINT64)
        _check(type(self.sequence) is int and 1 <= self.sequence <= _MAX_UINT64)

    @classmethod
    def parse(cls, body: bytes) -> PrepareQuery:
        try:
            return cls(**_decode(body))
        except TypeError:
            raise RunRefused("invalid prepare fields") from None

    def check_time(self, now: int) -> None:
        _time(now)
        _check(now < self.expires_at <= now + 30)

    def encode(self) -> bytes:
        return _encode(asdict(self))


def signed_prepare(
    *,
    runs: BatchRuns,
    resolver: ManifestResolver,
    pt: Any,
    authenticate_service: Callable[[], bool],
    method: str,
    path: str,
    body: bytes,
    boot_headers: tuple[str, ...],
    issuer: ReplyIssuer,
    sign: Callable[[bytes], bytes],
    clock: Callable[[], int],
    verify_original: Callable[[Any, Job, Shape, str], ReadyPlan | None],
) -> tuple[bytes, str]:
    """Bind one authenticated internal prepare or confirm request to batch_manifest.admit."""
    try:
        if (
            type(runs) is not BatchRuns
            or type(resolver) is not ManifestResolver
            or not callable(authenticate_service)
            or not callable(sign)
            or not callable(clock)
            or not callable(verify_original)
        ):
            raise RunRefused("invalid prepare dependencies")
        base_clock = runs._clock
        if not callable(base_clock) or resolver.clock is not base_clock:
            raise RunRefused("invalid prepare clock")
        if authenticate_service() is not True:
            raise RunRefused("invalid prepare caller")
        if type(method) is not str or method != "POST" or type(path) is not str or path != PATH:
            raise RunRefused("invalid prepare route")
        if type(boot_headers) is not tuple or len(boot_headers) != 1:
            raise RunRefused("invalid boot header count")
        field = boot_headers[0]
        if type(field) is not str or len(field) != 138:
            raise RunRefused("invalid boot header")
        auth = parse_boot_auth_header(field)
        if (
            type(auth) is not BootAuthHeader
            or type(auth.kid) is not str
            or not is_canonical_receipt_kid(auth.kid)
            or field != f"kid={auth.kid},sig={auth.signature}"
            or type(issuer) is not ReplyIssuer
            or issuer.kid == auth.kid
        ):
            raise RunRefused("invalid prepare signer")

        query = PrepareQuery.parse(body)
        scope = resolver.scope
        scope_binding = scope.job.binding
        if (
            runs._store is not resolver.store
            or runs._workspace != scope_binding.workspace_id
            or runs._owner != scope_binding.api_key_lookup_hash
            or query.api_key_lookup_hash != runs._owner
            or query.batch_id != scope.job.batch_id
            or query.boot_id != scope.boot_id
            or query.run_generation != scope_binding.generation
            or query.sequence != scope.sequence
        ):
            raise RunRefused("different prepare scope")
        if query.expires_at > issuer.valid_until or query.expires_at > scope_binding.work_deadline:
            raise RunRefused("outside prepare interval")

        confirm = query.operation == "confirm"
        orig_check_live = resolver.check_live
        tx_floor = 0
        last_tx: Any = None
        verified_tx: Any = None

        def wrapped_clock(tx: Any) -> int:
            nonlocal tx_floor, last_tx
            if tx is None or authenticate_service() is not True:
                raise RunRefused("invalid prepare caller")
            now = base_clock(tx)
            _time(now)
            if now < tx_floor:
                raise RunRefused("clock regressed")
            query.check_time(now)
            if now < issuer.valid_from or now >= issuer.valid_until:
                raise RunRefused("outside issuer interval")
            tx_floor = now
            last_tx = tx
            return now

        local_runs = BatchRuns(runs._store, runs._workspace, runs._owner, wrapped_clock)

        def wrapped_check_live(
            tx: Any,
            manifest: Manifest,
            boot: GatewayBoot,
            now: int,
        ) -> LiveApproval:
            nonlocal verified_tx
            if tx is None or authenticate_service() is not True:
                raise RunRefused("invalid prepare caller")
            _time(now)
            if now < tx_floor:
                raise RunRefused("clock regressed")
            query.check_time(now)
            if now < issuer.valid_from or query.expires_at > issuer.valid_until:
                raise RunRefused("outside issuer interval")

            run, policy = local_runs._current(tx)
            binding = run.binding
            if (
                binding != scope_binding
                or run.starts_at != scope.run_starts_at
                or binding.workspace_id != local_runs._workspace
                or binding.api_key_lookup_hash != local_runs._owner
                or binding.api_key_lookup_hash != query.api_key_lookup_hash
                or binding.generation != query.run_generation
                or not run.starts_at <= now < binding.work_deadline
                or query.expires_at > binding.work_deadline
            ):
                raise RunRefused("different prepare run")
            if not confirm and (
                now >= run.submit_deadline or query.expires_at > run.submit_deadline
            ):
                raise RunRefused("submission closed")

            permit = local_runs._permission(tx, run, policy, query.boot_id)
            first, end = batch_creator._valid_window(
                run, permit, sequence=query.sequence, for_create=not confirm,
            )
            if not first <= now < end or query.expires_at > end:
                raise RunRefused("permission does not cover request")

            if (
                type(manifest) is not Manifest
                or manifest.job != scope.job
                or manifest.shape != scope.shape
                or manifest.pin.boot_id != query.boot_id
                or manifest.pin.kid != auth.kid
                or manifest.sequence != query.sequence
                or not hmac.compare_digest(manifest.record_digest, query.record_digest)
            ):
                raise RunRefused("different prepare manifest")
            if dt.datetime.fromtimestamp(query.expires_at, dt.UTC) > manifest.plan.allow_until:
                raise RunRefused("plan allow window does not cover request")
            if query.expires_at > manifest.pin.valid_until:
                raise RunRefused("pin does not cover request")
            if (
                type(boot) is not GatewayBoot
                or boot.kid != auth.kid
                or type(boot.jwk) is not dict
                or type(boot.jwk.get("x")) is not str
                or b64url_decode(boot.jwk["x"]) == issuer.public
            ):
                raise RunRefused("invalid prepare signer")

            live = orig_check_live(tx, manifest, boot, now)
            if type(live) is not LiveApproval or live.approved is not True:
                raise RunRefused("live approval refused")
            if any(pin.kid == issuer.kid for pin in live.pins):
                raise RunRefused("invalid prepare pins")

            _verify_pinned_query(
                path=PATH,
                body=body,
                boot_id=query.boot_id,
                signed_lookup_hash=query.api_key_lookup_hash,
                expires_at=query.expires_at,
                auth=auth,
                boot=boot,
                pins=live.pins,
                accepted_images=live.accepted_images,
                lookup_hash=local_runs._owner,
            )
            verified_tx = tx
            return live

        local_resolver = replace(
            resolver,
            clock=wrapped_clock,
            check_live=wrapped_check_live,
        )
        saved = batch_manifest.admit(
            local_runs,
            local_resolver,
            record_digest=query.record_digest,
            authenticated_boot=query.boot_id,
            sequence=query.sequence,
            pt=pt,
            confirm=confirm,
            verify_original=verify_original,
        )
        if (
            verified_tx is None
            or verified_tx is not last_tx
            or tx_floor < 1
            or type(saved) is not PinnedAdmission
            or type(saved.reservation) is not Reservation
            or saved.reservation.closed is not False
            or type(saved.shape) is not Shape
            or saved.shape != scope.shape
            or saved.reservation.job != scope.job
            or not hmac.compare_digest(saved.record_digest, query.record_digest)
        ):
            raise RunRefused("invalid prepare admission")

        floor = max(scope.run_starts_at, tx_floor)
        work_deadline = scope_binding.work_deadline
        if authenticate_service() is not True:
            raise RunRefused("invalid prepare caller")
        before = clock()
        query.check_time(before)
        if before < issuer.valid_from or before < floor or query.expires_at > issuer.valid_until:
            raise RunRefused("outside issuer interval")

        result = RecoveryReply(record_digest=saved.record_digest, v=1)
        reply = result.encode()
        if RecoveryReply.parse(reply) != result:
            raise RunRefused("invalid prepare reply")

        header = canonical({"alg": "EdDSA", "kid": issuer.kid, "typ": _TYPE})
        payload = canonical({
            "boot_kid": auth.kid,
            "request_sha256": boot_auth_digest(method, path, body).hex(),
            "response_sha256": hashlib.sha256(reply).hexdigest(),
        })
        material = b64encode(header) + "." + b64encode(payload)
        signature = sign(material.encode("ascii"))
        if type(signature) is not bytes or len(signature) != 64:
            raise RunRefused("invalid prepare signature")
        proof = material + "." + b64encode(signature)
        trusted = TrustedKey(issuer.kid, PURPOSE, b64encode(issuer.public))
        verify(proof, (trusted,), _TYPE, PURPOSE)

        if authenticate_service() is not True:
            raise RunRefused("invalid prepare caller")
        after = clock()
        query.check_time(after)
        if after < before or after >= work_deadline or after >= issuer.valid_until:
            raise RunRefused("clock changed")
        return reply, proof
    except Exception:
        raise RunRefused("batch prepare unavailable") from None
