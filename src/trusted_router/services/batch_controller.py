"""Route a classification request to one server-bound signed exchange."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from trusted_router.services.batch_classification import PATH, Query, _decode
from trusted_router.services.batch_prepare import PrepareQuery
from trusted_router.services.batch_recovery import RecoveryQuery
from trusted_router.services.batch_runs import RunRefused
from trusted_router.services.batch_transport import (
    MAX_BODY_BYTES,
    MAX_BOOT_HEADER_LENGTH,
    MAX_PROOF_LENGTH,
    MAX_REPLY_BYTES,
    Exchange,
    _is_visible_ascii,
)

__all__ = ["ClassificationController"]

_REFUSED = "batch classification unavailable"


@dataclass(frozen=True, slots=True, repr=False)
class ClassificationController:
    """Only the selected exchange may verify the boot and decide the operation."""

    identity: Exchange
    admission: Exchange

    def __post_init__(self) -> None:
        self._check_bindings()

    def _check_bindings(self) -> None:
        if (
            not callable(self.identity)
            or not callable(self.admission)
            or self.identity is self.admission
        ):
            raise RunRefused(_REFUSED)

    def _select_delegate(self, body: bytes) -> Exchange:
        payload = _decode(body)
        operation = payload.get("operation")
        if type(operation) is not str:
            raise RunRefused(_REFUSED)

        parsed: Query | RecoveryQuery | PrepareQuery
        if operation in ("create", "resume"):
            parsed = Query.parse(body)
            delegate = self.identity
        elif operation == "recover":
            parsed = RecoveryQuery.parse(body)
            delegate = self.identity
        elif operation in ("prepare", "confirm"):
            parsed = PrepareQuery.parse(body)
            delegate = self.admission
        else:
            raise RunRefused(_REFUSED)

        encoded = parsed.encode()
        if parsed.operation != operation or type(encoded) is not bytes or encoded != body:
            raise RunRefused(_REFUSED)
        return delegate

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
            self._check_bindings()
            if not callable(authenticate_service) or authenticate_service() is not True:
                raise RunRefused(_REFUSED)
            if type(method) is not str or method != "POST":
                raise RunRefused(_REFUSED)
            if type(path) is not str or path != PATH:
                raise RunRefused(_REFUSED)
            if type(boot_headers) is not tuple or len(boot_headers) != 1:
                raise RunRefused(_REFUSED)
            if not _is_visible_ascii(boot_headers[0], max_length=MAX_BOOT_HEADER_LENGTH):
                raise RunRefused(_REFUSED)
            if type(body) is not bytes or not 1 <= len(body) <= MAX_BODY_BYTES:
                raise RunRefused(_REFUSED)

            delegate = self._select_delegate(body)
            result = delegate(
                authenticate_service=authenticate_service,
                method=method,
                path=path,
                body=body,
                boot_headers=boot_headers,
            )

            if authenticate_service() is not True:
                raise RunRefused(_REFUSED)
            if type(result) is not tuple or len(result) != 2:
                raise RunRefused(_REFUSED)
            reply_body, proof = result
            if type(reply_body) is not bytes or not 1 <= len(reply_body) <= MAX_REPLY_BYTES:
                raise RunRefused(_REFUSED)
            if not _is_visible_ascii(proof, max_length=MAX_PROOF_LENGTH) or "," in proof:
                raise RunRefused(_REFUSED)
            return reply_body, proof
        except Exception:
            raise RunRefused(_REFUSED) from None
