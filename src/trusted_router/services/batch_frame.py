"""Pure frame and request digests for synthetic restricted managed batch work.

Compute lowercase SHA-256 from independently authenticated managed terms
for the hidden stand-in text chat model. The recorded frame additionally
requires a verified original create classification query. The item digest
covers the regenerated streaming request at the selected position.

Recompute each digest from trusted inputs on every new attempt. Neither
computation reads a caller body or reference digest, performs I/O, checks
live authority or selects a route. Query expiration is historical metadata.
Matching bytes never grant admission or dispatch permission.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass

from trusted_router.services.batch_classification import Query
from trusted_router.services.batch_runs import Binding, Job, RunRefused
from trusted_router.storage_batch_runs import Shape

__all__ = ["restricted_digest"]

_RECORD_START = b"\x00TRBI\x01"
_HEADER_LIMIT = 2048
_INPUT_LIMIT = 191 << 20
_CREATE_LIMIT = 10 << 20
_MAX_ITEMS = 60
_MAX_TIME = 253_402_300_799
_MAX_UINT64 = (1 << 64) - 1
_MIN_TEXT_BYTES = 64
_MAX_TEXT_BYTES = 1 << 20
_MIN_MAX_TOKENS = 2
_MAX_MAX_TOKENS = 1_000_000

_ENDPOINT = "/v1/chat/completions"
_HIDDEN_MODEL = "trustedrouter/stand-in-chat"
_HIDDEN_MODEL_BYTES = _HIDDEN_MODEL.encode("ascii")
_HIDDEN_MODEL_SHA256 = hashlib.sha256(_HIDDEN_MODEL_BYTES).hexdigest()

_WORKSPACE_RE = re.compile(r"[A-Za-z0-9_./:@+-]{1,512}", re.ASCII)
_HEX64_RE = re.compile(r"[a-f0-9]{64}", re.ASCII)
_HEX32_RE = re.compile(r"[a-f0-9]{32}", re.ASCII)
_RUN_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}", re.ASCII)
_BATCH_MANAGED_RE = re.compile(r"batch_[a-f0-9]{32}", re.ASCII)
_PHASE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}", re.ASCII)
_SLOT_RE = re.compile(r"[sc][1-9][0-9]{0,8}", re.ASCII)

_CREATE_HEADER_LEN = len(
    f'{{"endpoint":"{_ENDPOINT}","model":"{_HIDDEN_MODEL}","requests":[]}}'
)
_CREATE_ITEM_OVERHEAD = len(
    '{"custom_id":"trload--0","body":'
    '{"messages":[{"role":"user","content":""}],"max_tokens":}}'
)
_MARKER_STATIC_LEN = len("trload/1 run= phase= kind=managed job= item= pad=")
_PAD_CHUNK = b"x" * 4096
_PAD_VIEW = memoryview(_PAD_CHUNK)
_MODEL_END = b'"}],"model":"' + _HIDDEN_MODEL_BYTES + b'"'


def _exact_text(pattern: re.Pattern[str], value: object, message: str) -> str:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise RunRefused(message)
    return value


def _exact_int(value: object, low: int, high: int, message: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise RunRefused(message)
    return value


def _extra_id_digits(quantity: int) -> int:
    return sum(max(0, quantity - bound) for bound in (10, 100, 1000, 10000))


@dataclass(frozen=True, slots=True, repr=False)
class _ManagedTerms:
    workspace_id: str
    owner: str
    run: str
    generation: int
    work_deadline: int
    batch_id: str
    quantity: int
    phase: str
    slot: str
    text_bytes: int
    max_tokens: int

    def body_start(self) -> bytes:
        return (
            b'{"max_tokens":'
            + str(self.max_tokens).encode("ascii")
            + b',"messages":[{"role":"user","content":"'
        )

    def content(self, index: int) -> Iterator[bytes | memoryview]:
        marker = (
            f"trload/1 run={self.run} phase={self.phase} kind=managed job={self.slot} "
            f"item={index} pad="
        ).encode("ascii")
        yield marker
        chunks, remainder = divmod(self.text_bytes - len(marker), len(_PAD_CHUNK))
        for _ in range(chunks):
            yield _PAD_CHUNK
        if remainder:
            yield _PAD_VIEW[:remainder]


def _managed_terms(job: Job, shape: Shape) -> _ManagedTerms:
    """Snapshot and check the full schedule before generating any content."""
    if type(job) is not Job or type(shape) is not Shape:
        raise RunRefused("invalid frame inputs")
    try:
        binding = job.binding
        if type(binding) is not Binding:
            raise RunRefused("invalid frame binding")
        workspace_id = binding.workspace_id
        owner = binding.api_key_lookup_hash
        run = binding.run
        generation = binding.generation
        work_deadline = binding.work_deadline

        kind = job.kind
        batch_id = job.batch_id
        quantity = job.quantity
        body_bytes = job.body_bytes

        phase = shape.phase
        slot = shape.job
        text_bytes = shape.text_bytes
        max_tokens = shape.max_tokens
        finish_seconds = shape.finish_seconds
        max_price = shape.max_price
    except AttributeError:
        raise RunRefused("incomplete frame inputs") from None

    workspace_id = _exact_text(_WORKSPACE_RE, workspace_id, "invalid run owner")
    owner = _exact_text(_HEX64_RE, owner, "invalid lookup digest")
    run = _exact_text(_RUN_RE, run, "invalid run name")
    generation = _exact_int(generation, 1, _MAX_UINT64, "invalid run generation")
    work_deadline = _exact_int(work_deadline, 2, _MAX_TIME, "invalid work deadline")

    if type(kind) is not str or kind != "managed":
        raise RunRefused("unsupported batch format")
    batch_id = _exact_text(_BATCH_MANAGED_RE, batch_id, "invalid batch name")
    quantity = _exact_int(quantity, 1, _MAX_ITEMS, "invalid managed quantity")
    body_bytes = _exact_int(body_bytes, 1, _CREATE_LIMIT, "invalid body size")

    phase = _exact_text(_PHASE_RE, phase, "invalid phase")
    slot = _exact_text(_SLOT_RE, slot, "invalid schedule slot")
    text_bytes = _exact_int(text_bytes, _MIN_TEXT_BYTES, _MAX_TEXT_BYTES, "invalid text size")
    max_tokens = _exact_int(max_tokens, _MIN_MAX_TOKENS, _MAX_MAX_TOKENS, "invalid token bound")
    _exact_int(finish_seconds, 0, 0, "unexpected Pool terms")
    if type(max_price) is not str or max_price != "":
        raise RunRefused("unexpected Pool terms")

    if text_bytes > _CREATE_LIMIT // quantity:
        raise RunRefused("invalid text size")

    last_marker_len = (
        _MARKER_STATIC_LEN + len(run) + len(phase) + len(slot) + len(str(quantity - 1))
    )
    if last_marker_len >= text_bytes:
        raise RunRefused("insufficient marker space")

    extra_digits = _extra_id_digits(quantity)
    create_size = (
        _CREATE_HEADER_LEN
        + (quantity - 1)
        + quantity * (_CREATE_ITEM_OVERHEAD + len(slot) + len(str(max_tokens)) + text_bytes)
        + extra_digits
    )
    if create_size > _CREATE_LIMIT or body_bytes != create_size:
        raise RunRefused("different create size")

    return _ManagedTerms(
        workspace_id, owner, run, generation, work_deadline, batch_id, quantity,
        phase, slot, text_bytes, max_tokens,
    )


def _restricted_request_digest(job: Job, shape: Shape, index: int) -> str:
    """Hash one exact loadrun.Binding.Wire body before any route rewrite.

    Supply the independently authenticated managed job and approved shape.
    The digest covers only the synthetic body. The owner, batch, generation,
    route and live authority still require separate verification.
    """
    terms = _managed_terms(job, shape)
    if terms.owner == "0" * 64:
        raise RunRefused("invalid lookup digest")
    index = _exact_int(index, 0, terms.quantity - 1, "invalid managed position")
    hasher = hashlib.sha256(terms.body_start())
    for chunk in terms.content(index):
        hasher.update(chunk)
    hasher.update(_MODEL_END + b',"stream":true}')
    return hasher.hexdigest()


def restricted_digest(job: Job, shape: Shape, create: Query) -> str:
    """Return lowercase SHA-256 of the RecordedRestricted managed frame.

    Requires exact trusted Job, Binding, Shape and original create Query
    instances, revalidating every member before allocation. Recompute fresh
    on every new attempt. Does not verify authority, live timing or current
    boot, does not select work, and grants no admission.
    """
    if type(create) is not Query:
        raise RunRefused("invalid frame inputs")
    terms = _managed_terms(job, shape)
    try:
        version = create.v
        operation = create.operation
        create_owner = create.api_key_lookup_hash
        boot_id = create.boot_id
        nonce = create.nonce
        expires_at = create.expires_at
    except AttributeError:
        raise RunRefused("incomplete frame inputs") from None

    _exact_int(version, 1, 1, "invalid classification version")
    if type(operation) is not str or operation != "create":
        raise RunRefused("unsupported classification operation")
    create_owner = _exact_text(_HEX64_RE, create_owner, "invalid classification owner")
    boot_id = _exact_text(_HEX32_RE, boot_id, "invalid classification boot")
    nonce = _exact_text(_HEX32_RE, nonce, "invalid classification nonce")
    expires_at = _exact_int(expires_at, 2, _MAX_TIME, "invalid classification expiry")

    if create_owner != terms.owner:
        raise RunRefused("different batch owner")
    if expires_at > terms.work_deadline:
        raise RunRefused("classification exceeds work deadline")

    # Compact JSON in exact Go loadrun.recordHeader and loadrun.Shape field order.
    header_obj = {
        "classification": "restricted",
        "owner": terms.owner,
        "workspace": terms.workspace_id,
        "boot": boot_id,
        "nonce": nonce,
        "expires": expires_at,
        "run": terms.run,
        "generation": terms.generation,
        "deadline": terms.work_deadline,
        "batch": terms.batch_id,
        "kind": "managed",
        "count": terms.quantity,
        "endpoint": _ENDPOINT,
        "model_sha256": _HIDDEN_MODEL_SHA256,
        "shape": {
            "Phase": terms.phase,
            "Job": terms.slot,
            "TextBytes": terms.text_bytes,
            "MaxTokens": terms.max_tokens,
            "FinishSeconds": 0,
            "MaxPrice": "",
        },
    }
    header_bytes = json.dumps(
        header_obj,
        separators=(",", ":"),
        sort_keys=False,
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")

    input_prefix = b'{"api_key_lookup_hash":"' + terms.owner.encode("ascii") + b'","requests":['
    item_prefix = b'{"custom_id":"trload-' + terms.slot.encode("ascii") + b"-"
    item_mid = b'","body":' + terms.body_start()
    item_suffix = _MODEL_END + b"}}"

    header_len = len(header_bytes)
    quantity = terms.quantity
    payload_len = (
        len(input_prefix)
        + 2
        + (quantity - 1)
        + quantity * (len(item_prefix) + 1 + len(item_mid) + terms.text_bytes + len(item_suffix))
        + _extra_id_digits(quantity)
    )
    if (
        not 0 < header_len <= _HEADER_LIMIT
        or not 0 < payload_len <= _INPUT_LIMIT - len(_RECORD_START) - 2 - header_len
    ):
        raise RunRefused("frame exceeds record limit")

    hasher = hashlib.sha256()
    hasher.update(_RECORD_START)
    hasher.update(header_len.to_bytes(2, "big"))
    hasher.update(header_bytes)
    hasher.update(input_prefix)

    for index in range(quantity):
        if index:
            hasher.update(b",")
        hasher.update(item_prefix)
        hasher.update(str(index).encode("ascii"))
        hasher.update(item_mid)
        for chunk in terms.content(index):
            hasher.update(chunk)
        hasher.update(item_suffix)

    hasher.update(b"]}")
    return hasher.hexdigest()
