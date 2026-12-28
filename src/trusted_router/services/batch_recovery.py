"""Read-only signed recovery of durable admission for restricted managed jobs.

Supply the actual single-route method, raw path, exact body and every boot
header value, before normalization. The service authenticator, approved
boot roster and current dedicated Ed25519 signer are trusted dependencies.
Return one proof header alongside the identical body over authenticated
transport. Refuse every error. This operation never authorizes dispatch,
writes store state or changes authority.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Literal

from trusted_router.detached_jws import TrustedKey, b64encode, canonical, verify
from trusted_router.gateway_boot import (
    GATEWAY_BOOT_KIND,
    BootAuthHeader,
    boot_auth_digest,
    parse_boot_auth_header,
)
from trusted_router.receipt_keys import b64url_decode, is_canonical_receipt_kid
from trusted_router.services.batch_classification import (
    PATH,
    Pin,
    _check,
    _decode,
    _encode,
    _text,
    _time,
    _verify_pinned_query,
)
from trusted_router.services.batch_reply import PROOF_HEADER as PROOF_HEADER
from trusted_router.services.batch_reply import PURPOSE, ReplyIssuer, signed_classification
from trusted_router.services.batch_runs import Job, Reservation, RunRefused
from trusted_router.storage_batch_runs import BatchRuns, PinnedAdmission, Shape
from trusted_router.storage_models import GatewayBoot

_TYPE = PURPOSE + "+jws"
_MAX_GENERATION = (1 << 64) - 1
_MAX_MANAGED_QUANTITY = 60
_ZERO_DIGEST = "0" * 64


@dataclass(frozen=True, repr=False)
class RecoveryQuery:
    api_key_lookup_hash: str
    batch_id: str
    boot_id: str
    expires_at: int
    nonce: str
    operation: Literal["recover"]
    run_generation: int
    v: int

    def __post_init__(self) -> None:
        _check(type(self.v) is int and self.v == 1)
        _check(type(self.operation) is str and self.operation == "recover")
        _text("[a-f0-9]{64}", self.api_key_lookup_hash)
        _text("batch_[a-f0-9]{32}", self.batch_id)
        _text("[a-f0-9]{32}", self.boot_id)
        _text("[a-f0-9]{32}", self.nonce)
        _time(self.expires_at)
        _check(type(self.run_generation) is int and 1 <= self.run_generation <= _MAX_GENERATION)

    @classmethod
    def parse(cls, body: bytes) -> RecoveryQuery:
        try:
            return cls(**_decode(body))
        except TypeError:
            raise RunRefused("invalid recovery fields") from None

    def check_time(self, now: int) -> None:
        _time(now)
        _check(now < self.expires_at <= now + 30)

    def encode(self) -> bytes:
        return _encode(asdict(self))


@dataclass(frozen=True, repr=False)
class RecoveryReply:
    record_digest: str
    v: int

    def __post_init__(self) -> None:
        _check(type(self.v) is int and self.v == 1)
        _text("[a-f0-9]{64}", self.record_digest)
        _check(self.record_digest != _ZERO_DIGEST)

    @classmethod
    def parse(cls, body: bytes) -> RecoveryReply:
        try:
            return cls(**_decode(body))
        except TypeError:
            raise RunRefused("invalid recovery reply") from None

    def encode(self) -> bytes:
        return _encode(asdict(self))


def signed_recovery(
    *,
    runs: BatchRuns,
    authenticate_service: Callable[[], bool],
    method: str,
    path: str,
    body: bytes,
    boot_headers: tuple[str, ...],
    pins: tuple[Pin, ...],
    accepted_images: frozenset[str],
    issuer: ReplyIssuer,
    sign: Callable[[bytes], bytes],
    clock: Callable[[], int],
) -> tuple[bytes, str]:
    """One read-only recovery exchange. Keep both return values out of logs."""
    try:
        if type(runs) is not BatchRuns or authenticate_service() is not True:
            raise RunRefused("invalid recovery runs")
        if type(method) is not str or method != "POST" or type(path) is not str or path != PATH:
            raise RunRefused("invalid recovery caller")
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
            raise RunRefused("invalid recovery signer")
        if type(pins) is not tuple or any(type(p) is not Pin or p.kid == issuer.kid for p in pins):
            raise RunRefused("invalid recovery pins")
        if type(accepted_images) is not frozenset or any(type(d) is not str for d in accepted_images):
            raise RunRefused("invalid recovery images")

        query = RecoveryQuery.parse(body)
        if query.api_key_lookup_hash != runs._owner:
            raise RunRefused("different recovery owner")
        if query.expires_at > issuer.valid_until:
            raise RunRefused("outside issuer interval")

        def read(tx: Any, sample: Callable[[], int]) -> tuple[RecoveryReply, int, int]:
            if authenticate_service() is not True:
                raise RunRefused("invalid recovery caller")

            def checked_sample() -> int:
                now = sample()
                query.check_time(now)
                return now

            checked_sample()
            boot = runs._store._read_entity_tx(tx, GATEWAY_BOOT_KIND, auth.kid, GatewayBoot)
            _verify_pinned_query(
                path=PATH,
                body=body,
                boot_id=query.boot_id,
                signed_lookup_hash=query.api_key_lookup_hash,
                expires_at=query.expires_at,
                auth=auth,
                boot=boot,
                pins=pins,
                accepted_images=accepted_images,
                lookup_hash=runs._owner,
            )
            if (
                boot is None
                or type(boot.jwk) is not dict
                or type(boot.jwk.get("x")) is not str
                or b64url_decode(boot.jwk["x"]) == issuer.public
            ):
                raise RunRefused("invalid recovery signer")

            run, _ = runs._current(tx)
            binding = run.binding
            if (
                binding.workspace_id != runs._workspace
                or binding.api_key_lookup_hash != runs._owner
                or binding.api_key_lookup_hash != query.api_key_lookup_hash
                or binding.generation != query.run_generation
                or query.expires_at > binding.work_deadline
            ):
                raise RunRefused("different recovery run")

            saved = runs._open(tx, run, query.batch_id, checked_sample)
            if (
                type(saved) is not PinnedAdmission
                or type(saved.reservation) is not Reservation
                or saved.reservation.closed is not False
                or type(saved.shape) is not Shape
            ):
                raise RunRefused("missing work pin")
            job = saved.reservation.job
            if (
                type(job) is not Job
                or job.kind != "managed"
                or job.batch_id != query.batch_id
                or type(job.quantity) is not int
                or not 1 <= job.quantity <= _MAX_MANAGED_QUANTITY
                or job.binding != binding
            ):
                raise RunRefused("invalid recovery work")

            return (
                RecoveryReply(record_digest=saved.record_digest, v=1),
                max(run.starts_at, checked_sample()),
                binding.work_deadline,
            )

        result, floor, work_deadline = runs._transact(read)
        before = clock()
        query.check_time(before)
        if before < issuer.valid_from or before < floor or query.expires_at > issuer.valid_until:
            raise RunRefused("outside issuer interval")

        reply = result.encode()
        if RecoveryReply.parse(reply) != result:
            raise RunRefused("invalid recovery reply")
        header = canonical({"alg": "EdDSA", "kid": issuer.kid, "typ": _TYPE})
        payload = canonical({
            "boot_kid": auth.kid,
            "request_sha256": boot_auth_digest(method, path, body).hex(),
            "response_sha256": hashlib.sha256(reply).hexdigest(),
        })
        material = b64encode(header) + "." + b64encode(payload)
        signature = sign(material.encode("ascii"))
        if type(signature) is not bytes or len(signature) != 64:
            raise RunRefused("invalid recovery signature")
        proof = material + "." + b64encode(signature)
        trusted = TrustedKey(issuer.kid, PURPOSE, b64encode(issuer.public))
        verify(proof, (trusted,), _TYPE, PURPOSE)

        after = clock()
        query.check_time(after)
        if after < before or after >= work_deadline or after >= issuer.valid_until:
            raise RunRefused("clock changed")
        return reply, proof
    except Exception:
        raise RunRefused("batch recovery unavailable") from None


def signed_identity(
    *,
    runs: BatchRuns,
    authenticate_service: Callable[[], bool],
    method: str,
    path: str,
    body: bytes,
    boot_headers: tuple[str, ...],
    pins: tuple[Pin, ...],
    accepted_images: frozenset[str],
    issuer: ReplyIssuer,
    sign: Callable[[bytes], bytes],
    clock: Callable[[], int],
) -> tuple[bytes, str]:
    """Select one signed operation by its exact body. Never fall back."""
    operation = _decode(body).get("operation")
    if operation not in ("recover", "create", "resume"):
        raise RunRefused("invalid identity operation")
    exchange = signed_recovery if operation == "recover" else signed_classification
    return exchange(
        runs=runs, authenticate_service=authenticate_service, method=method, path=path,
        body=body, boot_headers=boot_headers, pins=pins, accepted_images=accepted_images,
        issuer=issuer, sign=sign, clock=clock,
    )
