"""Authorize and sign one authenticated, atomic batch item dispatch.

Supply the actual single-route method, raw path, exact body and every boot
header value, before normalization. The service authenticator, resolved
managed job, approved shape, consumption callback, boot roster and current
dedicated Ed25519 signer are trusted server dependencies. Issue one proof
header alongside the fixed reply only after the single transaction commits
within every bound. Refuse every error or ambiguous outcome without retries.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from trusted_router.detached_jws import TrustedKey, b64encode, canonical, verify
from trusted_router.gateway_boot import (
    GATEWAY_BOOT_KIND,
    boot_auth_digest,
    parse_boot_auth_header,
)
from trusted_router.receipt_keys import (
    b64url_decode,
    is_canonical_receipt_kid,
    normalize_receipt_jwk,
)
from trusted_router.services.batch_classification import Pin, _verify_pinned_query
from trusted_router.services.batch_runs import Binding, Job, RunRefused
from trusted_router.storage_batch_runs import BatchRuns, Shape
from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_counter_dml import entity_insert_statement
from trusted_router.storage_models import GatewayBoot

PATH = "/internal/gateway/batch-dispatch"
PURPOSE = "tr-batch-dispatch-reply-v1"
PROOF_HEADER = "X-TR-Batch-Dispatch-Proof"
REPLY_BODY = b'{"consumed":true,"v":1}'
DISPATCH_KIND = "batch_run_dispatch"
_TYPE = PURPOSE + "+jws"
_END = 253_402_300_799
_MAX_UINT64 = (1 << 64) - 1
_MAX_MANAGED_ITEMS = 60
_ZERO_HEX64 = "0" * 64


def _check(valid: bool) -> None:
    if valid is not True:
        raise RunRefused("invalid batch dispatch")


def _integer(value: int, low: int, high: int) -> None:
    _check(type(value) is int and low <= value <= high)


def _text(pattern: str, value: str) -> None:
    _check(type(value) is str and re.fullmatch(pattern, value) is not None)


def _nonzero_hex64(value: str) -> None:
    _text("[a-f0-9]{64}", value)
    _check(value != _ZERO_HEX64)


def _time(value: int) -> None:
    _integer(value, 1, _END)


def _encode(values: dict[str, Any]) -> bytes:
    return json.dumps(values, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("ascii")


def _decode(body: bytes) -> dict[str, Any]:
    _check(type(body) is bytes and 0 < len(body) <= 1536)
    try:
        obj = json.loads(body.decode("ascii"))
        if type(obj) is dict and _encode(obj) == body:
            return obj
    except (ValueError, RecursionError):
        pass
    raise RunRefused("invalid dispatch bytes")


@dataclass(frozen=True, repr=False)
class DispatchQuery:
    api_key_lookup_hash: str
    batch_id: str
    boot_id: str
    claim_generation: int
    expires_at: int
    index: int
    nonce: str
    permit_sha256: str
    record_digest: str
    request_sha256: str
    run_generation: int
    sequence: int
    v: int

    def __post_init__(self) -> None:
        _integer(self.v, 1, 1)
        _text("[a-f0-9]{64}", self.api_key_lookup_hash)
        _text("batch_[a-f0-9]{32}", self.batch_id)
        _text("[a-f0-9]{32}", self.boot_id)
        _integer(self.claim_generation, 1, _MAX_UINT64)
        _time(self.expires_at)
        _integer(self.index, 0, _MAX_MANAGED_ITEMS - 1)
        _text("[a-f0-9]{32}", self.nonce)
        _nonzero_hex64(self.permit_sha256)
        _nonzero_hex64(self.record_digest)
        _nonzero_hex64(self.request_sha256)
        _integer(self.run_generation, 1, _MAX_UINT64)
        _integer(self.sequence, 1, _MAX_UINT64)

    @classmethod
    def parse(cls, body: bytes) -> DispatchQuery:
        try:
            return cls(**_decode(body))
        except TypeError:
            raise RunRefused("invalid dispatch fields") from None

    def check_time(self, now: int) -> None:
        _time(now)
        _check(now < self.expires_at <= now + 30)

    def encode(self) -> bytes:
        return _encode(asdict(self))


@dataclass(frozen=True, repr=False)
class DispatchIssuer:
    """Independently validated public deployment pin, exclusive UTC expiry."""

    public: bytes
    kid: str
    purpose: str
    valid_from: int
    valid_until: int

    def __post_init__(self) -> None:
        if (
            type(self.public) is not bytes or len(self.public) != 32
            or self.public in (bytes(32), b"\x01" + bytes(31))
            or type(self.kid) is not str or self.kid != b64encode(hashlib.sha256(self.public).digest())
            or type(self.purpose) is not str or self.purpose != PURPOSE
            or type(self.valid_from) is not int or type(self.valid_until) is not int
            or not 1 <= self.valid_from < self.valid_until <= _END
        ):
            raise RunRefused("invalid dispatch issuer")


@dataclass(frozen=True, repr=False)
class DispatchRecord:
    """Write-once dispatch marker with minimal immutable metadata."""

    binding: Binding
    batch_id: str
    index: int
    boot_id: str
    sequence: int
    claim_generation: int
    record_digest: str
    request_sha256: str
    expires_at: int

    def __post_init__(self) -> None:
        _check(type(self.binding) is Binding)
        _text("batch_[a-f0-9]{32}", self.batch_id)
        _integer(self.index, 0, _MAX_MANAGED_ITEMS - 1)
        _text("[a-f0-9]{32}", self.boot_id)
        _integer(self.sequence, 1, _MAX_UINT64)
        _integer(self.claim_generation, 1, _MAX_UINT64)
        _nonzero_hex64(self.record_digest)
        _nonzero_hex64(self.request_sha256)
        _integer(self.expires_at, 1, self.binding.work_deadline)


class _Record:
    def __init__(self, *, v: int, value: dict[str, Any]) -> None:
        _integer(v, 1, 1)
        self.value = value


def _dispatch_key(owner: str, batch_id: str, index: int) -> str:
    _text("[a-f0-9]{64}", owner)
    _text("batch_[a-f0-9]{32}", batch_id)
    _integer(index, 0, _MAX_MANAGED_ITEMS - 1)
    return f"{owner}:{batch_id}:{index}"


def signed_dispatch(
    *,
    runs: BatchRuns,
    pt: Any,
    authenticate_service: Callable[[], bool],
    method: str,
    path: str,
    body: bytes,
    boot_headers: tuple[str, ...],
    pins: tuple[Pin, ...],
    accepted_images: frozenset[str],
    job: Job,
    shape: Shape,
    consume: Callable[[Any, DispatchQuery], bool],
    issuer: DispatchIssuer,
    sign: Callable[[bytes], bytes],
    clock: Callable[[], int],
) -> tuple[bytes, str]:
    """One atomic dispatch exchange. Keep both return values out of logs.

    The trusted consume callback must use the supplied transaction on every
    attempt. It must match the exact booking, run, live claim and worker,
    request, route, fixed amount, reservation and permit, consume once and
    cover the full requested interval. It may stage DML only. Do not mix DML with buffered mutations.
    Returning anything except True aborts the transaction. Never send work
    or sign from this callback. The transaction runner may repeat it.
    """
    try:
        if (
            authenticate_service() is not True
            or type(method) is not str or method != "POST"
            or type(path) is not str or path != PATH
        ):
            raise RunRefused("invalid dispatch caller")
        if type(boot_headers) is not tuple or len(boot_headers) != 1:
            raise RunRefused("invalid boot header count")
        field = boot_headers[0]
        if type(field) is not str or len(field) != 138:
            raise RunRefused("invalid boot header")
        auth = parse_boot_auth_header(field)
        if (
            auth is None or field != f"kid={auth.kid},sig={auth.signature}"
            or not is_canonical_receipt_kid(auth.kid)
            or type(issuer) is not DispatchIssuer or issuer.kid == auth.kid
        ):
            raise RunRefused("invalid dispatch signer")
        if type(pins) is not tuple or not pins or not all(type(p) is Pin for p in pins):
            raise RunRefused("invalid boot roster")
        if type(accepted_images) is not frozenset or not accepted_images:
            raise RunRefused("invalid accepted images")
        pin_table = {p.boot_id: p for p in pins}
        if len(pin_table) != len(pins) or len({p.kid for p in pins}) != len(pins):
            raise RunRefused("duplicate boot roster")
        if any(p.kid == issuer.kid for p in pins):
            raise RunRefused("mixed dispatch signer")
        if (
            type(job) is not Job or type(job.binding) is not Binding
            or type(shape) is not Shape
            or not callable(consume) or not callable(sign) or not callable(clock)
        ):
            raise RunRefused("invalid dispatch dependencies")
        if job.kind != "managed" or not 1 <= job.quantity <= _MAX_MANAGED_ITEMS:
            raise RunRefused("unsupported batch job")
        shape.check(job)

        query = DispatchQuery.parse(body)
        if (
            query.api_key_lookup_hash != job.binding.api_key_lookup_hash
            or query.batch_id != job.batch_id
            or query.run_generation != job.binding.generation
            or query.index >= job.quantity
            or query.expires_at > job.binding.work_deadline
        ):
            raise RunRefused("mismatched dispatch query")
        if type(runs) is not BatchRuns or (
            runs._workspace, runs._owner
        ) != (job.binding.workspace_id, job.binding.api_key_lookup_hash):
            raise RunRefused("different batch owner")

        pin = pin_table.get(query.boot_id)
        if (
            pin is None or auth.kid != pin.kid
            or pin.valid_until < query.expires_at
            or pin.image_digest not in accepted_images
        ):
            raise RunRefused("unknown batch caller")

        high_water = 1

        def check_now() -> int:
            nonlocal high_water
            now = clock()
            _time(now)
            if now < high_water:
                raise RunRefused("clock regressed")
            high_water = now
            query.check_time(now)
            if now < issuer.valid_from or query.expires_at > issuer.valid_until:
                raise RunRefused("outside issuer interval")
            return now

        check_now()
        dispatch_key = _dispatch_key(job.binding.api_key_lookup_hash, job.batch_id, query.index)
        record = DispatchRecord(
            binding=job.binding,
            batch_id=job.batch_id,
            index=query.index,
            boot_id=query.boot_id,
            sequence=query.sequence,
            claim_generation=query.claim_generation,
            record_digest=query.record_digest,
            request_sha256=query.request_sha256,
            expires_at=query.expires_at,
        )
        granted = False

        def record_grant(tx: Any, end: int) -> bool:
            nonlocal granted
            granted = False
            if type(end) is not int or end != query.expires_at:
                raise RunRefused("dispatch lease mismatch")
            check_now()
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
                lookup_hash=job.binding.api_key_lookup_hash,
            )
            if boot is None or b64url_decode(normalize_receipt_jwk(boot.jwk)["x"]) == issuer.public:
                raise RunRefused("mixed dispatch signer")
            if runs._store._read_entity_tx(tx, DISPATCH_KIND, dispatch_key, _Record) is not None:
                raise RunRefused("item already dispatched")
            if consume(tx, query) is not True:
                raise RunRefused("dispatch consumption refused")
            # Use an insert, never an upsert. This must be the last DML
            # in the billing transaction, after the conditional start.
            sql, params, types = entity_insert_statement(
                pt, DISPATCH_KIND, dispatch_key, json_body({"v": 1, "value": asdict(record)}),
            )
            written = tx.execute_update(sql, params=params, param_types=types)
            if type(written) is not int or written != 1:
                raise RunRefused("dispatch record incomplete")
            check_now()
            granted = True
            return True

        end = runs.authorize(
            job,
            shape,
            boot_id=query.boot_id,
            sequence=query.sequence,
            lease_until=query.expires_at,
            record_digest=query.record_digest,
            record_grant=record_grant,
        )
        if not granted or type(end) is not int or end != query.expires_at:
            raise RunRefused("dispatch incomplete")

        check_now()
        header = canonical({"alg": "EdDSA", "kid": issuer.kid, "typ": _TYPE})
        payload = canonical({
            "boot_kid": auth.kid,
            "request_sha256": boot_auth_digest(method, path, body).hex(),
            "response_sha256": hashlib.sha256(REPLY_BODY).hexdigest(),
        })
        material = b64encode(header) + "." + b64encode(payload)
        signature = sign(material.encode("ascii"))
        if type(signature) is not bytes or len(signature) != 64:
            raise RunRefused("invalid dispatch signature")
        proof = material + "." + b64encode(signature)
        trusted = TrustedKey(issuer.kid, PURPOSE, b64encode(issuer.public))
        verify(proof, (trusted,), _TYPE, PURPOSE)
        check_now()
        return REPLY_BODY, proof
    except Exception:
        raise RunRefused("batch dispatch unavailable") from None
