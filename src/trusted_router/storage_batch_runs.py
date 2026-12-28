"""Transactional boundary for restricted synthetic batch work.

Only the trusted provisioner initially claims a fresh, empty workspace.
Check its empty key index in the same serializable transaction. Install
permanent restrictions, write-once owner and workspace history, current
workspace role, policy, initial RunState and approved schedule together.
Never recycle a digest. Advance the role only after confirmed stop, with
a new owner-issued key. Keep all original history and restrictions for
cleanup. Never roll back or reseed a run. The owner and boot identity come from authenticated server
context. Any refusal or store exception stops the operation.

The store must provide serializable point reads (including absent rows),
bounded conflict retries and atomic commits. A trusted UTC clock samples
the current attempted transaction in seconds. Disallow uncertain time or
regression across operations at the source. Recheck all local deadlines
on receipt and before dispatch. A commit or a reply can arrive late.

Each operation owns its transaction. Its synchronous callbacks may only
stage the matching authoritative state update there, confirming with True.
Never perform external effects, nest transactions or edit run records in
callbacks. Discard aborted attempts. Use results only after commit.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from typing import Any, Protocol, TypeVar

from trusted_router.gateway_boot import GATEWAY_BOOT_KIND, BootAuthHeader
from trusted_router.receipt_keys import is_canonical_receipt_kid
from trusted_router.services.batch_classification import (
    PATH,
    Classification,
    Pin,
    Query,
    check_identity,
    verify_query,
)
from trusted_router.services.batch_runs import (
    Binding,
    Job,
    Limits,
    Reservation,
    Run,
    RunRefused,
)
from trusted_router.storage_codec import json_body
from trusted_router.storage_models import ApiKey, GatewayBoot, User, Workspace

_T = TypeVar("_T")
_Sample = Callable[[], int]
_in_transition = ContextVar("batch_run_transition", default=False)
_MAX_SEQUENCE = (1 << 64) - 1
_ZERO_DIGEST = "0" * 64
_PRICE = re.compile(r"(?:0\.(?:0[1-9]|[1-9][0-9]?)|[1-9][0-9]{0,3}(?:\.[0-9]{1,2})?|10000(?:\.00?)?)%")


class EntityStore(Protocol):
    def _run_in_transaction(self, func: Callable[[Any], _T]) -> _T: ...
    def _read_entity_tx(self, transaction: Any, kind: str, entity_id: str, cls: type[_T]) -> _T | None: ...
    def _write_entity_tx(self, transaction: Any, kind: str, entity_id: str, value: Any) -> None: ...


def _integer(value: int, low: int, high: int) -> None:
    if type(value) is not int or not low <= value <= high:
        raise RunRefused("invalid work bound")


def _boot(boot_id: str) -> None:
    if type(boot_id) is not str or not re.fullmatch("[a-f0-9]{32}", boot_id):
        raise RunRefused("invalid boot")


def _digest(value: str) -> None:
    if type(value) is not str or not re.fullmatch("[a-f0-9]{64}", value) or value == _ZERO_DIGEST:
        raise RunRefused("invalid record digest")


def _managed_work(job: Job, shape: Shape) -> None:
    if type(job) is not Job or type(shape) is not Shape or job.kind != "managed":
        raise RunRefused("invalid pinned work")


@dataclass(frozen=True, repr=False)
class WorkspaceHistory:
    binding: Binding


@dataclass(frozen=True, repr=False)
class WorkspaceRole:
    """Keep the previous binding even while there is no active run."""

    binding: Binding
    active: bool

    def __post_init__(self) -> None:
        if type(self.active) is not bool:
            raise RunRefused("invalid workspace role")


def _workspace_run(binding: Binding) -> str:
    # One owner for each workspace, run and generation. Leave the digest
    # and deadline out of this address and compare the entire stored value.
    identity = [binding.workspace_id, binding.run, binding.generation]
    return hashlib.sha256(json_body(identity).encode()).hexdigest()


@dataclass(frozen=True, repr=False)
class Policy:
    binding: Binding
    starts_at: int
    submit_deadline: int
    limits: Limits
    permission_seconds: int

    def __post_init__(self) -> None:
        RunState(
            self.binding, self.starts_at, self.submit_deadline, self.limits,
            permission_seconds=self.permission_seconds,
        )


@dataclass(frozen=True, repr=False, kw_only=True)
class RunState(Run):
    """Keep all immutable policy bounds beside the run counters."""

    permission_seconds: int

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer(self.permission_seconds, 1, self.binding.work_deadline - self.starts_at)
        if 0 < self.last_permission_end <= self.starts_at:
            raise RunRefused("invalid permission cutoff")


@dataclass(frozen=True, repr=False)
class Shape:
    """Approved loadrun.Shape. The Pool price is syntax, never a charge."""

    phase: str
    job: str
    text_bytes: int
    max_tokens: int
    finish_seconds: int
    max_price: str

    def __post_init__(self) -> None:
        if type(self.phase) is not str or not re.fullmatch("[a-z0-9][a-z0-9-]{0,31}", self.phase):
            raise RunRefused("invalid phase")
        if type(self.job) is not str or not re.fullmatch("[sc][1-9][0-9]{0,8}", self.job):
            raise RunRefused("invalid schedule slot")
        _integer(self.text_bytes, 64, 1 << 20)
        _integer(self.max_tokens, 2, 1_000_000)
        _integer(self.finish_seconds, 0, 2_419_200)
        if type(self.max_price) is not str:
            raise RunRefused("invalid price")

    def check(self, job: Job) -> None:
        # Match loadrun.Batch.usable and createSize without building the body.
        head = (f"trload/1 run={job.binding.run} phase={self.phase} kind={job.kind} "
                f"job={self.job} item={job.quantity - 1} pad=")
        if len(head) >= self.text_bytes:
            raise RunRefused("insufficient marker space")
        header: dict[str, Any] = {"endpoint": "/v1/chat/completions", "requests": []}
        if job.kind == "pool":
            if self.finish_seconds < 60 or not _PRICE.fullmatch(self.max_price):
                raise RunRefused("invalid Pool shape")
            header["model"] = "trustedrouter/efficient"
            header["pool"] = {"max_price": self.max_price, "finish_within": f"{self.finish_seconds}s",
                              "on_deadline": "cancel", "min_privacy": "open"}
        else:
            if self.finish_seconds or self.max_price:
                raise RunRefused("unexpected Pool terms")
            header["model"] = "trustedrouter/stand-in-chat"
        item = {"custom_id": f"trload-{self.job}-0",
                "body": {"messages": [{"role": "user", "content": ""}], "max_tokens": self.max_tokens}}
        size = len(json_body(header)) + job.quantity - 1
        size += job.quantity * (len(json_body(item)) + self.text_bytes)
        size += sum(max(0, job.quantity - n) for n in (10, 100, 1000, 10000))
        if job.body_bytes != size:
            raise RunRefused("different create size")


@dataclass(frozen=True, repr=False)
class Slot:
    binding: Binding
    kind: str
    quantity: int
    shape: Shape
    batch_id: str | None

    def __post_init__(self) -> None:
        _integer(self.quantity, 1, 50_000)


@dataclass(frozen=True, repr=False)
class Admission:
    reservation: Reservation
    shape: Shape


@dataclass(frozen=True, repr=False)
class PinnedAdmission(Admission):
    """Managed admission bound to the full recorded plaintext digest."""

    record_digest: str

    def __post_init__(self) -> None:
        if type(self.reservation) is not Reservation or type(self.shape) is not Shape:
            raise RunRefused("invalid pinned admission")
        _managed_work(self.reservation.job, self.shape)
        _digest(self.record_digest)


@dataclass(frozen=True, repr=False)
class _PinnedCompletion:
    """Immutable record of the exact terminal decision that released a slot."""

    job: Job
    shape: Shape
    record_digest: str
    admission_generation: int
    completion_digest: str

    def __post_init__(self) -> None:
        _managed_work(self.job, self.shape)
        _digest(self.record_digest)
        _integer(self.admission_generation, 1, (1 << 63) - 1)
        _digest(self.completion_digest)


@dataclass(frozen=True, repr=False)
class History:
    """Original accounting state for cleanup. Never conveys dispatch permission."""

    job: Job
    shape: Shape
    closed: bool


@dataclass(frozen=True, repr=False)
class Permission:
    binding: Binding
    boot_id: str
    sequence: int
    issued_at: int
    valid_until: int

    def __post_init__(self) -> None:
        _boot(self.boot_id)
        _integer(self.sequence, 1, _MAX_SEQUENCE)
        _integer(self.issued_at, 1, self.binding.work_deadline)
        _integer(self.valid_until, self.issued_at + 1, self.binding.work_deadline)


# Use the entity helpers' plain constructor form. It preserves the distinction
# between no row and a present row with a null or incomplete body.
class _Record:
    def __init__(self, *, v: int, value: dict[str, Any]) -> None:
        _integer(v, 1, 1)
        self.value = value


_KINDS = {
    Binding: "batch_run_binding",
    WorkspaceHistory: "batch_run_history",
    WorkspaceRole: "batch_run_workspace",
    Policy: "batch_run_owner",
    RunState: "batch_run",
    Slot: "batch_run_slot",
    Admission: "batch_run_admission",
    PinnedAdmission: "batch_run_admission",
    _PinnedCompletion: "batch_run_completion",
    Permission: "batch_run_permission",
}
_NESTED: dict[type[Any], dict[str, type[Any]]] = {
    WorkspaceHistory: {"binding": Binding},
    WorkspaceRole: {"binding": Binding},
    Policy: {"binding": Binding, "limits": Limits},
    RunState: {"binding": Binding, "limits": Limits},
    Slot: {"binding": Binding, "shape": Shape},
    Admission: {"reservation": Reservation, "shape": Shape},
    PinnedAdmission: {"reservation": Reservation, "shape": Shape},
    _PinnedCompletion: {"job": Job, "shape": Shape},
    Reservation: {"job": Job},
    Job: {"binding": Binding},
    Permission: {"binding": Binding},
}


def _decode(cls: type[_T], data: Any) -> _T:
    if not is_dataclass(cls) or type(data) is not dict or set(data) != {part.name for part in fields(cls)}:
        raise RunRefused("incomplete run record")
    values = data.copy()
    for name, child in _NESTED.get(cls, {}).items():
        values[name] = _decode(child, data[name])
    return cls(**values)


class _AdmissionRecord:
    """Version 2 requires the pin. Older readers refuse it before decoding."""

    def __init__(self, *, v: int, value: dict[str, Any]) -> None:
        _integer(v, 1, 2)
        self.admission = _decode(Admission if v == 1 else PinnedAdmission, value)


def _scope(binding: Binding) -> str:
    return hashlib.sha256(json_body(binding).encode()).hexdigest()


class BatchRuns:
    """Construct only for an independently authenticated owner."""

    def __init__(self, store: EntityStore, workspace_id: str, lookup_hash: str,
                 clock: Callable[[Any], int]) -> None:
        if type(lookup_hash) is not str or not re.fullmatch("[a-f0-9]{64}", lookup_hash):
            raise RunRefused("invalid owner")
        self._store = store
        self._workspace = workspace_id
        self._owner = lookup_hash
        self._clock = clock

    def _transact(self, action: Callable[[Any, _Sample], _T]) -> _T:
        # Buffered entity writes are invisible until commit. A second
        # transition could otherwise use a reservation just closed here.
        if _in_transition.get():
            raise RunRefused("nested run transaction")
        latest = 1

        def attempt(tx: Any) -> _T:
            def sample() -> int:
                nonlocal latest
                now = self._clock(tx)
                _integer(now, latest, 253_402_300_799)
                latest = now  # Retain the floor even across conflict retries.
                return now

            handle = _in_transition.set(True)
            try:
                return action(tx, sample)
            finally:
                _in_transition.reset(handle)

        return self._store._run_in_transaction(attempt)

    def _read(self, tx: Any, cls: type[_T], key: str) -> _T | None:
        try:
            row = self._store._read_entity_tx(tx, _KINDS[cls], key, _Record)
            return None if row is None else _decode(cls, row.value)
        except (TypeError, AttributeError, KeyError):
            raise RunRefused("invalid run record") from None

    def _require(self, tx: Any, cls: type[_T], key: str) -> _T:
        result = self._read(tx, cls, key)
        if result is None:
            raise RunRefused("missing run record")
        return result

    def _save(
        self, tx: Any, key: str, value: Run | Slot | Admission | Permission | _PinnedCompletion
    ) -> None:
        version = 2 if type(value) is PinnedAdmission else 1
        self._store._write_entity_tx(tx, _KINDS[type(value)], key, {"v": version, "value": asdict(value)})

    def _owned(self, tx: Any, binding: Binding) -> RunState:
        if (self._workspace, self._owner) != (binding.workspace_id, binding.api_key_lookup_hash):
            raise RunRefused("different owner")
        if self._require(tx, Binding, self._owner) != binding:
            raise RunRefused("different owner assignment")
        if self._require(tx, WorkspaceHistory, _workspace_run(binding)).binding != binding:
            raise RunRefused("different workspace assignment")
        run = self._require(tx, RunState, _scope(binding))
        if run.binding != binding:
            raise RunRefused("different run")
        return run

    def _identity(self, tx: Any, *, assigned: bool, valid_until: int) -> None:
        get = self._store._read_entity_tx
        lookup = get(tx, "api_key_lookup", self._owner, dict)
        if not lookup or type(lookup.get("key_id")) is not str or not lookup["key_id"]:
            raise RunRefused("missing batch identity")
        key = get(tx, "api_key", lookup["key_id"], ApiKey)
        if key is None or key.hash != lookup["key_id"] or key.workspace_id != self._workspace:
            raise RunRefused("different batch identity")
        workspace = get(tx, "workspace", self._workspace, Workspace)
        if workspace is None:
            raise RunRefused("missing batch workspace")
        check_identity(
            key, workspace, lookup_hash=self._owner, assigned=assigned, valid_until=valid_until,
        )
        if assigned:
            owner = get(tx, "user", workspace.owner_user_id, User)
            if (owner is None or owner.id != workspace.owner_user_id
                    or owner.disabled is not False or owner.suspended is not False):
                raise RunRefused("invalid workspace owner")

    def _current(self, tx: Any) -> tuple[Run, Policy]:
        policy = self._require(tx, Policy, self._owner)
        run = self._owned(tx, policy.binding)
        role = self._require(tx, WorkspaceRole, self._workspace)
        if not role.active or role.binding != policy.binding:
            raise RunRefused("inactive workspace assignment")
        if (run.starts_at, run.submit_deadline, run.limits, run.permission_seconds) != (
            policy.starts_at, policy.submit_deadline, policy.limits, policy.permission_seconds
        ):
            raise RunRefused("different policy")
        # Validate every active operation in the committing attempt. A grant
        # cannot outlive this identity. Historical cleanup uses _owned alone.
        self._identity(tx, assigned=True, valid_until=run.binding.work_deadline)
        return run, policy

    def classify(self) -> Binding:
        def read(tx: Any, sample: _Sample) -> Binding:
            run, _ = self._current(tx)
            return run.classify(self._workspace, self._owner, sample())

        return self._transact(read)

    def identify(
        self, *, authenticate_service: Callable[[], bool], method: str, path: str, body: bytes,
        auth: BootAuthHeader | None, pins: tuple[Pin, ...], accepted_images: frozenset[str],
    ) -> Classification:
        """Read-only classification. Never cache this in place of admission.

        A pre-resolved owner is only a hint here. Re-read all durable facts
        in one snapshot on every attempt, including absence of an assignment.
        The trusted caller supplies current pins, approved images and service
        authentication, never fields decoded from the query.
        """
        if authenticate_service() is not True or method != "POST" or path != PATH:
            raise RunRefused("invalid classification caller")
        if type(auth) is not BootAuthHeader or type(auth.kid) is not str or not is_canonical_receipt_kid(auth.kid):
            raise RunRefused("invalid batch caller")
        query = Query.parse(body)
        if query.api_key_lookup_hash != self._owner:
            raise RunRefused("different batch owner")

        def read(tx: Any, sample: _Sample) -> Classification:
            query.check_time(sample())
            get = self._store._read_entity_tx
            boot = get(tx, GATEWAY_BOOT_KIND, auth.kid, GatewayBoot)
            verify_query(body, query, auth, boot, pins, accepted_images, self._owner)
            if self._read(tx, Binding, self._owner) is None:
                self._identity(tx, assigned=False, valid_until=query.expires_at)
                if self._read(tx, WorkspaceRole, self._workspace) is not None:
                    raise RunRefused("reserved batch workspace")
                if self._read(tx, Policy, self._owner) is not None:
                    raise RunRefused("incomplete batch assignment")
                query.check_time(sample())
                return Classification(query, self._workspace, "ordinary", None)
            run, _ = self._current(tx)
            now = sample()
            query.check_time(now)
            if query.operation == "create" and query.expires_at > run.submit_deadline:
                raise RunRefused("submission closed")
            binding = run.classify(self._workspace, self._owner, now)
            return Classification(query, self._workspace, "restricted", binding)

        return self._transact(read)

    def _batch(self, batch_id: str) -> str:
        # A later run cannot reassign this owner's existing batch.
        if type(batch_id) is not str or not re.fullmatch(r"batch_(?:pool_)?[a-f0-9]{32}", batch_id):
            raise RunRefused("invalid batch")
        return self._owner + ":" + batch_id

    def _read_admission(self, tx: Any, batch_id: str) -> Admission | None:
        key = self._batch(batch_id)
        try:
            row = self._store._read_entity_tx(tx, _KINDS[Admission], key, _AdmissionRecord)
            return None if row is None else row.admission
        except (TypeError, AttributeError, KeyError):
            raise RunRefused("invalid run record") from None

    def _require_admission(self, tx: Any, batch_id: str) -> Admission:
        result = self._read_admission(tx, batch_id)
        if result is None:
            raise RunRefused("missing run record")
        return result

    def _match(
        self, tx: Any, run: Run, job: Job, shape: Shape, saved: Admission | None
    ) -> Slot:
        if run.binding != job.binding:
            raise RunRefused("wrong run")
        shape.check(job)
        prefix = _scope(run.binding) + ":"
        slot = self._require(tx, Slot, prefix + shape.job)
        expected = Slot(run.binding, job.kind, job.quantity, shape, job.batch_id if saved else None)
        if slot != expected or (saved and (saved.shape != shape or saved.reservation.job != job)):
            raise RunRefused("different approved work")
        return slot

    @staticmethod
    def _check(
        saved: Admission, job: Job, shape: Shape, *, record_digest: str | None,
    ) -> None:
        if saved.reservation.job != job or saved.shape != shape:
            raise RunRefused("different work")
        if record_digest is not None:
            _digest(record_digest)
            if type(saved) is not PinnedAdmission or saved.record_digest != record_digest:
                raise RunRefused("different work pin")
        elif type(saved) is not Admission:
            raise RunRefused("unexpected work pin")

    def _reserve(self, job: Job, shape: Shape, *, record_digest: str | None) -> Admission:
        def claim(tx: Any, sample: _Sample) -> Admission:
            run, _ = self._current(tx)
            saved = self._read_admission(tx, job.batch_id)
            slot = self._match(tx, run, job, shape, saved)
            if saved is not None:
                self._check(saved, job, shape, record_digest=record_digest)
            updated, reservation = run.reserve(job, saved.reservation if saved else None, sample())
            if saved is not None:
                return saved
            prefix = _scope(run.binding)
            result: Admission = (
                Admission(reservation, shape)
                if record_digest is None
                else PinnedAdmission(reservation, shape, record_digest)
            )
            self._save(tx, prefix, updated)
            self._save(tx, prefix + ":" + shape.job, replace(slot, batch_id=job.batch_id))
            self._save(tx, self._batch(job.batch_id), result)
            return result

        return self._transact(claim)

    def reserve(self, job: Job, shape: Shape) -> Admission:
        return self._reserve(job, shape, record_digest=None)

    def reserve_pinned(self, job: Job, shape: Shape, *, record_digest: str) -> PinnedAdmission:
        """Only for an authenticated creator with the exact RecordedRestricted frame.

        Use the digest returned by RecordJob before storage. Never pin a digest
        supplied by storage or reconstruct a missing pin during recovery.
        """
        _managed_work(job, shape)
        _digest(record_digest)
        result = self._reserve(job, shape, record_digest=record_digest)
        if not isinstance(result, PinnedAdmission):
            raise RunRefused("missing work pin")
        return result

    def _find(self, tx: Any, run: Run, batch_id: str) -> Admission:
        saved = self._require_admission(tx, batch_id)
        job = saved.reservation.job
        if job.batch_id != batch_id:
            raise RunRefused("different batch")
        self._match(tx, run, job, saved.shape, saved)
        return saved

    def reconcile(self, binding: Binding, batch_id: str) -> History:
        """Read original records after stop or expiry, even if policy was removed."""
        def read(tx: Any, _: _Sample) -> History:
            saved = self._find(tx, self._owned(tx, binding), batch_id)
            return History(saved.reservation.job, saved.shape, saved.reservation.closed)

        return self._transact(read)

    def _open(self, tx: Any, run: Run, batch_id: str, sample: _Sample) -> Admission:
        saved = self._find(tx, run, batch_id)
        run.check_job(saved.reservation.job, saved.reservation, sample())
        return saved

    def lookup(self, batch_id: str) -> Admission:
        def read(tx: Any, sample: _Sample) -> Admission:
            run, _ = self._current(tx)
            return self._open(tx, run, batch_id, sample)

        return self._transact(read)

    def recover_pinned(self, job: Job, shape: Shape) -> PinnedAdmission:
        """Read durable pin provenance without granting dispatch authority."""
        _managed_work(job, shape)

        def read(tx: Any, sample: _Sample) -> PinnedAdmission:
            run, _ = self._current(tx)
            saved = self._open(tx, run, job.batch_id, sample)
            if not isinstance(saved, PinnedAdmission):
                raise RunRefused("missing work pin")
            if saved.reservation.job != job or saved.shape != shape:
                raise RunRefused("different work")
            return saved

        return self._transact(read)

    def _permission(self, tx: Any, run: Run, policy: Policy, boot_id: str) -> Permission | None:
        _boot(boot_id)
        saved = self._read(tx, Permission, _scope(run.binding) + ":" + boot_id)
        if saved is not None and (
            saved.binding != run.binding or saved.boot_id != boot_id
            or saved.valid_until > run.last_permission_end or saved.issued_at < run.starts_at
            or saved.valid_until - saved.issued_at > policy.permission_seconds
        ):
            raise RunRefused("inconsistent permission")
        return saved

    def issue(self, binding: Binding, boot_id: str, sequence: int, valid_until: int) -> Permission:
        """The issuer supplies absolute exclusive seconds, fixed across retries."""
        def grant(tx: Any, sample: _Sample) -> Permission:
            run, policy = self._current(tx)
            saved = self._permission(tx, run, policy, boot_id)
            now = sample()
            updated = run.record_permission(binding, now, valid_until)
            result = Permission(binding, boot_id, sequence, now, valid_until)
            if valid_until - now > policy.permission_seconds:
                raise RunRefused("permission too long")
            if saved is not None:
                if not saved.issued_at <= now < saved.valid_until:
                    raise RunRefused("expired or regressed boot")
                if sequence == saved.sequence and valid_until == saved.valid_until:
                    return saved
            if sequence != (saved.sequence + 1 if saved else 1):
                raise RunRefused("unexpected permission sequence")
            key = _scope(binding)
            self._save(tx, key, updated)
            self._save(tx, key + ":" + boot_id, result)
            return result

        return self._transact(grant)

    def authorize(
        self, job: Job, shape: Shape, *, boot_id: str, sequence: int, lease_until: int,
        record_grant: Callable[[Any, int], bool], record_digest: str | None = None,
    ) -> int:
        """Stage the corresponding grant, capped by the exclusive dispatch end."""
        if record_digest is not None:
            _managed_work(job, shape)
            _digest(record_digest)

        def grant(tx: Any, sample: _Sample) -> int:
            run, policy = self._current(tx)
            saved = self._open(tx, run, job.batch_id, sample)
            self._check(saved, job, shape, record_digest=record_digest)
            permit = self._permission(tx, run, policy, boot_id)
            _integer(sequence, 1, _MAX_SEQUENCE)
            _integer(lease_until, 1, 253_402_300_799)
            now = sample()
            _integer(now, run.starts_at, run.binding.work_deadline - 1)
            if permit is None or permit.sequence != sequence:
                raise RunRefused("permission unavailable")
            end = min(permit.valid_until, lease_until)
            if not permit.issued_at <= now < end:
                raise RunRefused("dispatch expired")
            if record_grant(tx, end) is not True:
                raise RunRefused("grant incomplete")
            if sample() >= end:
                raise RunRefused("grant expired before commit")
            return end

        return self._transact(grant)

    def close(
        self, job: Job, shape: Shape, *, record_completion: Callable[[Any], bool]
    ) -> Admission:
        """Release capacity once. Only close_pinned verifies a completion receipt."""
        return self._close(job, shape, record_completion, None)

    def close_pinned(
        self, job: Job, shape: Shape, *, record_digest: str, admission_generation: int,
        completion_digest: str, record_completion: Callable[[Any], bool],
    ) -> PinnedAdmission:
        """Close a managed reservation, acknowledging only an exact retry.

        The trusted caller authenticates the original storage generation and
        supplies a stable digest of the terminal evidence. Before first close
        the callback must verify that evidence and reconciliation and stage
        the matching completion in this transaction. It can run again after
        a conflict. Neither object absence nor a refund establishes completion.

        Retain the receipt alongside the admission. Never reconstruct it from
        a retry, even for work previously closed by the general close method.
        """
        receipt = _PinnedCompletion(job, shape, record_digest, admission_generation, completion_digest)
        result = self._close(job, shape, record_completion, receipt)
        if not isinstance(result, PinnedAdmission):
            raise RunRefused("missing work pin")
        return result

    def _close(
        self, job: Job, shape: Shape, record_completion: Callable[[Any], bool],
        receipt: _PinnedCompletion | None,
    ) -> Admission:
        def finish(tx: Any, _: _Sample) -> Admission:
            run = self._owned(tx, job.binding)
            saved = self._require_admission(tx, job.batch_id)
            self._match(tx, run, job, shape, saved)
            key = self._batch(job.batch_id)
            if receipt is not None:
                self._check(saved, job, shape, record_digest=receipt.record_digest)
                previous = self._read(tx, _PinnedCompletion, key)
                expected = receipt if saved.reservation.closed else None
                if previous != expected:
                    raise RunRefused("completion receipt mismatch")
            updated, closed = run.close(job, saved.reservation)
            if saved.reservation.closed:
                return saved
            result = replace(saved, reservation=closed)
            if record_completion(tx) is not True:
                raise RunRefused("completion incomplete")
            if receipt is not None:
                self._save(tx, key, receipt)
            self._save(tx, _scope(job.binding), updated)
            self._save(tx, key, result)
            return result

        return self._transact(finish)

    def halt(self, binding: Binding) -> None:
        def stop(tx: Any, _: _Sample) -> None:
            run = self._owned(tx, binding)
            self._save(tx, _scope(binding), run.halt())

        self._transact(stop)

    def stop_confirmed(self, binding: Binding, *, stub_closed: bool,
                       earliest_boot_time: int | None) -> bool:
        def check(tx: Any, _: _Sample) -> bool:
            return self._owned(tx, binding).stop_confirmed(
                binding, stub_closed=stub_closed, earliest_boot_time=earliest_boot_time,
            )

        return self._transact(check)
