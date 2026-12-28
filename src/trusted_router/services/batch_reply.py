"""Sign only the result of an authenticated, fresh batch classification.

Supply the actual single-route method, raw path, exact body and every boot
header value, before normalization. The service authenticator, approved
boot roster and current dedicated Ed25519 signer are trusted dependencies.
Return one proof header alongside the identical body over authenticated
transport. Refuse every error. This operation never authorizes dispatch.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from trusted_router.detached_jws import TrustedKey, b64encode, canonical, verify
from trusted_router.gateway_boot import boot_auth_digest, parse_boot_auth_header
from trusted_router.services.batch_classification import Pin
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_batch_runs import BatchRuns

PURPOSE = "tr-batch-classification-reply-v1"
PROOF_HEADER = "X-TR-Batch-Classification-Proof"
_TYPE = PURPOSE + "+jws"


@dataclass(frozen=True, repr=False)
class ReplyIssuer:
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
            or not 1 <= self.valid_from < self.valid_until <= 253_402_300_799
        ):
            raise RunRefused("invalid classification issuer")


def signed_classification(
    *, runs: BatchRuns, authenticate_service: Callable[[], bool], method: str, path: str,
    body: bytes, boot_headers: tuple[str, ...], pins: tuple[Pin, ...],
    accepted_images: frozenset[str], issuer: ReplyIssuer, sign: Callable[[bytes], bytes],
    clock: Callable[[], int],
) -> tuple[bytes, str]:
    """One read-only exchange. Keep both return values out of logs."""
    try:
        if type(boot_headers) is not tuple or len(boot_headers) != 1:
            raise RunRefused("invalid boot header count")
        field = boot_headers[0]
        if type(field) is not str or len(field) != 138:
            raise RunRefused("invalid boot header")
        auth = parse_boot_auth_header(field)
        if (
            auth is None or field != f"kid={auth.kid},sig={auth.signature}"
            or type(issuer) is not ReplyIssuer or issuer.kid == auth.kid
        ):
            raise RunRefused("invalid classification signer")
        result = runs.identify(
            authenticate_service=authenticate_service, method=method, path=path, body=body,
            auth=auth, pins=pins, accepted_images=accepted_images,
        )
        before = clock()
        result.query.check_time(before)
        if before < issuer.valid_from or result.query.expires_at > issuer.valid_until:
            raise RunRefused("outside issuer interval")

        reply = result.encode()
        header = canonical({"alg": "EdDSA", "kid": issuer.kid, "typ": _TYPE})
        payload = canonical({
            "boot_kid": auth.kid,
            "request_sha256": boot_auth_digest(method, path, body).hex(),
            "response_sha256": hashlib.sha256(reply).hexdigest(),
        })
        material = b64encode(header) + "." + b64encode(payload)
        signature = sign(material.encode("ascii"))
        if type(signature) is not bytes or len(signature) != 64:
            raise RunRefused("invalid classification signature")
        proof = material + "." + b64encode(signature)
        trusted = TrustedKey(issuer.kid, PURPOSE, b64encode(issuer.public))
        verify(proof, (trusted,), _TYPE, PURPOSE)
        after = clock()
        result.query.check_time(after)
        if after < before:
            raise RunRefused("clock changed")
        return reply, proof
    except Exception:
        raise RunRefused("batch classification unavailable") from None
