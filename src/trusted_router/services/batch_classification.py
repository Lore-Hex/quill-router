"""Exact signed queries and closed replies for batch classification.

Only the server selects the authenticated boot roster. Each pin must stem
from verified custody evidence, be unique for the lifetime of its boot and
never be reassigned. Authenticate the service independently and check the
actual method, path, single boot header and raw body. Reply bytes require
an authenticated channel. Use a fresh nonce per exchange, consume one
matching response and discard all ambiguous outcomes. None of these
records grants permission to dispatch.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Literal

from trusted_router.gateway_boot import BootAuthHeader, verify_boot_auth
from trusted_router.receipt_keys import GCP_ATTESTATION_KIND, is_canonical_receipt_kid, receipt_kid
from trusted_router.scopes import (
    BATCH_RESTRICTION,
    BATCH_SCOPE,
    KNOWN_SCOPES,
    SCOPE_INFERENCE,
    batch_marked,
    batch_only,
)
from trusted_router.services.batch_runs import Binding, RunRefused
from trusted_router.storage_models import ApiKey, GatewayBoot, Workspace, workspace_billing_paused

PATH = "/internal/gateway/batch-classification"
_END = 253_402_300_799


def _check(valid: bool) -> None:
    if valid is not True:
        raise RunRefused("invalid batch classification")


def _text(pattern: str, value: str) -> None:
    _check(type(value) is str and re.fullmatch(pattern, value) is not None)


def _time(value: int) -> None:
    _check(type(value) is int and 1 <= value <= _END)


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
    raise RunRefused("invalid classification bytes")


@dataclass(frozen=True, repr=False)
class Query:
    api_key_lookup_hash: str
    boot_id: str
    expires_at: int
    nonce: str
    operation: Literal["create", "resume"]
    v: int

    def __post_init__(self) -> None:
        _check(type(self.v) is int and self.v == 1 and self.operation in ("create", "resume"))
        _text("[a-f0-9]{64}", self.api_key_lookup_hash)
        _text("[a-f0-9]{32}", self.boot_id)
        _text("[a-f0-9]{32}", self.nonce)
        _time(self.expires_at)

    @classmethod
    def parse(cls, body: bytes) -> Query:
        try:
            return cls(**_decode(body))
        except TypeError:
            raise RunRefused("invalid classification fields") from None

    def check_time(self, now: int) -> None:
        _time(now)
        _check(now < self.expires_at <= now + 30)

    def encode(self) -> bytes:
        return _encode(asdict(self))


@dataclass(frozen=True, repr=False)
class Pin:
    boot_id: str
    kid: str
    image_digest: str
    valid_until: int

    def __post_init__(self) -> None:
        _text("[a-f0-9]{32}", self.boot_id)
        _text("sha256:[a-f0-9]{64}", self.image_digest)
        _time(self.valid_until)
        _check(type(self.kid) is str and is_canonical_receipt_kid(self.kid))


def _verify_pinned_query(
    *, path: str, body: bytes, boot_id: str, signed_lookup_hash: str, expires_at: int,
    auth: BootAuthHeader, boot: GatewayBoot | None, pins: tuple[Pin, ...],
    accepted_images: frozenset[str], lookup_hash: str,
) -> None:
    _check(type(path) is str and bool(path))
    _text("[a-f0-9]{32}", boot_id)
    _text("[a-f0-9]{64}", signed_lookup_hash)
    _time(expires_at)
    _check(type(pins) is tuple and all(type(p) is Pin for p in pins))
    _check(type(accepted_images) is frozenset)
    table = {p.boot_id: p for p in pins}
    _check(len(table) == len(pins) == len({p.kid for p in pins}))
    pin = table.get(boot_id)
    if boot is None or pin is None or auth.kid != pin.kid:
        raise RunRefused("unknown batch caller")
    _check(pin.valid_until >= expires_at and pin.image_digest == boot.image_digest)
    _check(boot.attestation_kind == GCP_ATTESTATION_KIND and boot.verified is True)
    # Unpadded base64url of 64 bytes has four zero bits in its final symbol.
    _text("[A-Za-z0-9_-]{85}[AQgw]", auth.signature)
    _check(verify_boot_auth(
        boot=boot, auth=auth, method="POST", path=path, exact_body_bytes=body,
        signed_lookup_hash=signed_lookup_hash, resolved_lookup_hash=lookup_hash,
        accepted_image_digests=accepted_images,
    ))
    _check(receipt_kid(boot.jwk) == pin.kid)


def verify_query(
    body: bytes, query: Query, auth: BootAuthHeader, boot: GatewayBoot | None,
    pins: tuple[Pin, ...], accepted_images: frozenset[str], lookup_hash: str,
) -> None:
    _verify_pinned_query(
        path=PATH, body=body, boot_id=query.boot_id,
        signed_lookup_hash=query.api_key_lookup_hash, expires_at=query.expires_at,
        auth=auth, boot=boot, pins=pins, accepted_images=accepted_images,
        lookup_hash=lookup_hash,
    )


def check_identity(
    key: ApiKey, workspace: Workspace, *, lookup_hash: str, assigned: bool, valid_until: int,
) -> None:
    """Require both markers on assigned work and neither on ordinary work."""
    _check(key.workspace_id == workspace.id and key.lookup_hash == lookup_hash)
    _check(key.disabled is False and workspace.deleted is False and not workspace_billing_paused(workspace))
    _check(type(key.scopes) is list and all(type(scope) is str for scope in key.scopes))
    marked = batch_only(key) or batch_marked(workspace)
    if not marked and assigned is False:
        scopes = frozenset(key.scopes)
        _check(not scopes or (SCOPE_INFERENCE in scopes and scopes <= KNOWN_SCOPES))
    else:
        _check(assigned is True and key.batch_restriction == workspace.batch_restriction == BATCH_RESTRICTION)
        _check(key.scopes == [BATCH_SCOPE] and key.python_admission_only is True)
        _check(key.management is False and key.lenient is False and key.app_id == "")
        _check(key.federated_home == workspace.federated_home == "" and workspace.origin_policy == "unrestricted")
        _check(key.creator_user_id == workspace.owner_user_id and bool(workspace.owner_user_id))
        _check(key.expires_at is not None)
    if key.expires_at is not None:
        try:
            expiry = dt.datetime.fromisoformat(key.expires_at.replace("Z", "+00:00"))
            _check(expiry.tzinfo is not None and expiry >= dt.datetime.fromtimestamp(valid_until, dt.UTC))
        except (AttributeError, ValueError, OverflowError, OSError):
            raise RunRefused("invalid batch expiry") from None


@dataclass(frozen=True, repr=False)
class Classification:
    query: Query
    workspace_id: str
    kind: Literal["ordinary", "restricted"]
    binding: Binding | None

    def __post_init__(self) -> None:
        _text("[A-Za-z0-9_./:@+-]{1,512}", self.workspace_id)
        if self.binding is None:
            _check(self.kind == "ordinary")
        else:
            _check(self.kind == "restricted" and self.workspace_id == self.binding.workspace_id)
            _check(self.query.api_key_lookup_hash == self.binding.api_key_lookup_hash)
            _check(self.query.expires_at <= self.binding.work_deadline)

    def encode(self) -> bytes:
        data = dict(asdict(self.query), workspace_id=self.workspace_id, classification=self.kind)
        if self.binding is not None:
            data.update(asdict(self.binding))
        return _encode(data)

    @classmethod
    def from_authenticated(
        cls, body: bytes, expected: Query, now: int, *, previous: Classification | None = None,
    ) -> Classification:
        """Only over an authenticated response to this outstanding query."""
        expected.check_time(now)
        data = _decode(body)
        try:
            kind = data["classification"]
            workspace_id = data["workspace_id"]
            binding = None
            if kind == "restricted":
                binding = Binding(workspace_id, expected.api_key_lookup_hash, data["run"],
                                  data["generation"], data["work_deadline"])
            result = cls(expected, workspace_id, kind, binding)
            _check(result.encode() == body)
            if previous is None:
                _check(expected.operation == "create")
            else:
                # Never reclassify a persisted job on recovery.
                _check(expected.operation == "resume" and expected.nonce != previous.query.nonce)
                _check(expected.api_key_lookup_hash == previous.query.api_key_lookup_hash)
                _check((kind, workspace_id, binding) == (previous.kind, previous.workspace_id, previous.binding))
            return result
        except (KeyError, TypeError):
            raise RunRefused("invalid classification reply") from None
