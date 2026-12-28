"""Admission rules for an owner-provisioned synthetic batch run.

These are transitions for the store transaction. Read the run by its
authenticated owner and the reservation by the same run and batch.
Commit both returned records together, including on retry. A missing
reservation means an authoritative absence, never a failed lookup.

A saved restriction is never a grant. Check the current run at every
authorization, even on replay. Settlement and closure only need ownership.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Literal


class RunRefused(ValueError):
    """The synthetic operation must stop without ordinary routing."""


def _natural(value: int, *, limit: int = (1 << 63) - 1, minimum: int = 1) -> None:
    if type(value) is not int or not minimum <= value <= limit:
        raise RunRefused("invalid run quantity or time")


@dataclass(frozen=True)
class Binding:
    workspace_id: str = field(repr=False)
    api_key_lookup_hash: str = field(repr=False)
    run: str = field(repr=False)
    generation: int
    work_deadline: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,512}", self.workspace_id):
            raise RunRefused("invalid run owner")
        if not re.fullmatch("[a-f0-9]{64}", self.api_key_lookup_hash):
            raise RunRefused("invalid lookup digest")
        if not re.fullmatch("[a-z0-9][a-z0-9-]{0,39}", self.run):
            raise RunRefused("invalid run name")
        _natural(self.generation, limit=(1 << 64) - 1)
        _natural(self.work_deadline, limit=253_402_300_799)


@dataclass(frozen=True)
class Limits:
    max_accepted_items: int
    max_outstanding_jobs: int
    max_outstanding_bytes: int

    def __post_init__(self) -> None:
        _natural(self.max_accepted_items, limit=1 << 40)
        _natural(self.max_outstanding_jobs, limit=1 << 30)
        _natural(self.max_outstanding_bytes, limit=1 << 50)


@dataclass(frozen=True)
class Job:
    binding: Binding
    batch_id: str = field(repr=False)
    kind: Literal["managed", "pool"]
    quantity: int
    body_bytes: int

    def __post_init__(self) -> None:
        if self.kind not in ("managed", "pool"):
            raise RunRefused("invalid batch kind")
        prefix = "batch_pool_" if self.kind == "pool" else "batch_"
        if not re.fullmatch(prefix + "[a-f0-9]{32}", self.batch_id):
            raise RunRefused("invalid batch name")
        _natural(self.quantity, limit=50_000)
        _natural(self.body_bytes, limit=10 << 20)

    @property
    def order_id(self) -> str:
        return self.batch_id.removeprefix("batch_") if self.kind == "pool" else ""


@dataclass(frozen=True)
class Reservation:
    job: Job
    closed: bool = False

    def __post_init__(self) -> None:
        if type(self.closed) is not bool:
            raise RunRefused("invalid reservation state")


@dataclass(frozen=True)
class Run:
    binding: Binding
    starts_at: int
    submit_deadline: int
    limits: Limits
    accepted_items: int = 0
    outstanding_jobs: int = 0
    outstanding_bytes: int = 0
    halted: bool = False
    last_permission_end: int = 0

    def __post_init__(self) -> None:
        _natural(self.starts_at)
        _natural(self.submit_deadline)
        if not self.starts_at < self.submit_deadline < self.binding.work_deadline:
            raise RunRefused("invalid admission interval")
        _natural(self.accepted_items, minimum=0, limit=self.limits.max_accepted_items)
        _natural(self.outstanding_jobs, minimum=0, limit=self.limits.max_outstanding_jobs)
        _natural(self.outstanding_bytes, minimum=0, limit=self.limits.max_outstanding_bytes)
        if self.outstanding_jobs > min(self.accepted_items, self.outstanding_bytes):
            raise RunRefused("inconsistent outstanding work")
        if not self.outstanding_jobs and self.outstanding_bytes:
            raise RunRefused("unaccounted outstanding bytes")
        if type(self.halted) is not bool:
            raise RunRefused("invalid stop state")
        _natural(self.last_permission_end, minimum=0, limit=self.binding.work_deadline)

    def _active(self, binding: Binding, now: int) -> None:
        _natural(now)
        if self.halted or not self.starts_at <= now < self.binding.work_deadline:
            raise RunRefused("run inactive")
        if binding != self.binding:
            raise RunRefused("run binding changed")

    def classify(self, workspace_id: str, lookup_hash: str, now: int) -> Binding:
        """Call only after the existing validation of the workspace and its caller."""
        self._active(self.binding, now)
        if (workspace_id, lookup_hash) != (self.binding.workspace_id, self.binding.api_key_lookup_hash):
            raise RunRefused("different run owner")
        return self.binding

    def reserve(
        self, job: Job, previous: Reservation | None, now: int
    ) -> tuple[Run, Reservation]:
        """Count a create before storage. An uncertain outcome stays charged."""
        self._active(job.binding, now)
        if now >= self.submit_deadline:
            raise RunRefused("submission closed")
        if previous is not None:
            self.check_job(job, previous, now)
            return self, previous
        updated = replace(
            self,
            accepted_items=self.accepted_items + job.quantity,
            outstanding_jobs=self.outstanding_jobs + 1,
            outstanding_bytes=self.outstanding_bytes + job.body_bytes,
        )
        return updated, Reservation(job)

    def _check_open(self, job: Job) -> None:
        # An open row without its share of the counters cannot prove
        # that a reservation was made. Both must be read together.
        others = self.outstanding_jobs - 1
        if (others < 0 or self.accepted_items < job.quantity + others
                or self.outstanding_bytes < job.body_bytes + others
                or (not others and self.outstanding_bytes != job.body_bytes)):
            raise RunRefused("unaccounted reservation")

    def check_job(self, job: Job, saved: Reservation, now: int) -> None:
        """Check a new or cached authorization, grant or renewal before use."""
        self._active(job.binding, now)
        if saved.closed or saved.job != job:
            raise RunRefused("reservation unavailable")
        self._check_open(job)

    def record_permission(self, binding: Binding, now: int, valid_until: int) -> Run:
        """Record the latest expiry before issuing any local dispatch permission."""
        self._active(binding, now)
        _natural(valid_until, limit=self.binding.work_deadline, minimum=now + 1)
        return replace(self, last_permission_end=max(valid_until, self.last_permission_end))

    def halt(self) -> Run:
        """Stop new admissions immediately. Already-issued permissions may be live."""
        return replace(self, halted=True)

    def stop_confirmed(
        self, binding: Binding, *, stub_closed: bool, earliest_boot_time: int | None
    ) -> bool:
        """Require the same run at the stub and a lower bound on every boot clock.

        The issuer's current time alone cannot establish this bound. Without
        one, a previously issued permission can still be used by a slow boot.
        """
        if binding != self.binding or not self.halted or stub_closed is not True:
            return False
        if not self.last_permission_end:
            return True
        if earliest_boot_time is None:
            return False
        _natural(earliest_boot_time)
        return earliest_boot_time >= self.last_permission_end

    def close(self, job: Job, saved: Reservation) -> tuple[Run, Reservation]:
        """Release capacity once after authoritative completion, including after halt."""
        if job.binding != self.binding or saved.job != job:
            raise RunRefused("different reservation")
        if saved.closed:
            return self, saved
        self._check_open(job)
        updated = replace(
            self,
            outstanding_jobs=self.outstanding_jobs - 1,
            outstanding_bytes=self.outstanding_bytes - job.body_bytes,
        )
        return updated, replace(saved, closed=True)
