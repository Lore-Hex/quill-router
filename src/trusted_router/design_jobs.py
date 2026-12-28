"""Content-free purchase records for native Juice jobs, separate from the video poller."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from trusted_router.design_billing import (
    ENDPOINT,
    JUICE_V1,
    MODEL,
    PROVIDER,
    juice_completed_charge,
)
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

JOB_KIND = "juice_design_job_v1"
DUE_KIND = "juice_design_due_v1"
_GEN = re.compile(r"gen_[A-Za-z0-9_-]{1,128}")


@dataclass(frozen=True)
class DesignJob:
    id: str
    workspace_id: str
    key_hash: str
    authorization_id: str
    tariff_version: str
    held_microdollars: int
    next_poll: int
    revision: int = 0
    status: str = "submitting"
    provider_id: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    images_generated: int = 0
    cost: int = 0

    @property
    def due_id(self) -> str:
        return f"{self.next_poll:016d}#{self.id}" if self.next_poll else ""

    @property
    def pointer(self) -> dict:
        return {"id": self.id, "next_poll": self.next_poll}


def public_id(authorization_id: str) -> str:
    return "design_" + hashlib.sha256(("juice-v1:" + authorization_id).encode()).hexdigest()


class DesignJobs:
    def __init__(
        self,
        get: Callable[[str], DesignJob | None],
        swap: Callable[[DesignJob | None, DesignJob], bool],
        due: Callable[[int], list[dict]],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.get = get
        self._swap = swap
        self._due = due
        self._clock = clock

    @staticmethod
    def reservation(auth: GatewayAuthorization, now: int) -> DesignJob:
        job_id = public_id(auth.id)
        if not (
            auth.id
            and auth.workspace_id
            and auth.key_hash
            and auth.idempotency_key
            and auth.credit_reservation_id
            and auth.usage_type == UsageType.CREDITS
            and auth.model_id == MODEL
            and auth.provider == PROVIDER
            and auth.endpoint_id == ENDPOINT
            and auth.additional_cost_reservation_microdollars
            == auth.estimated_microdollars
            == JUICE_V1.hold
        ):
            raise ValueError("Invalid Juice purchase authorization")
        return DesignJob(
            job_id,
            auth.workspace_id,
            auth.key_hash,
            auth.id,
            JUICE_V1.version,
            JUICE_V1.hold,
            now + 45,
            status="reserved",
        )

    def reserve(self, auth: GatewayAuthorization) -> None:
        if auth.settled:
            raise ValueError("Cannot reserve a settled design")
        self._swap(None, self.reservation(auth, int(self._clock())))

    def prepare(self, auth: GatewayAuthorization) -> tuple[DesignJob, bool]:
        expected = self.reservation(auth, int(self._clock()))
        prior = self.owned(expected.id, auth.workspace_id, auth.key_hash)
        if prior is None or prior.authorization_id != auth.id:
            raise ValueError("No matching Juice purchase")
        if prior.status != "reserved" or auth.settled:
            return prior, False
        submitting = replace(prior, status="submitting", revision=prior.revision + 1,
                             next_poll=expected.next_poll)
        if self._swap(prior, submitting):
            return submitting, True
        current = self.get(prior.id)
        if current is None:
            raise ValueError("Missing Juice purchase")
        return current, False

    def owned(self, job_id: str, workspace_id: str, key_hash: str) -> DesignJob | None:
        if not re.fullmatch(r"design_[a-f0-9]{64}", job_id) or not workspace_id or not key_hash:
            return None
        job = self.get(job_id)
        return job if job and (job.workspace_id, job.key_hash) == (workspace_id, key_hash) else None

    def claim(self, limit: int = 4) -> list[DesignJob]:
        now = int(self._clock())
        result = []
        for pointer in self._due(min(max(limit, 1), 16)):
            if int(pointer["next_poll"]) > now:
                break
            old = self.get(pointer["id"])
            if not old or old.next_poll != pointer["next_poll"] or old.next_poll <= 0:
                continue
            # Only a never-dispatched reservation may be refunded without a receipt.
            leased = replace(old, next_poll=now + 90, revision=old.revision + 1,
                             status="refund_due" if old.status == "reserved" else old.status)
            if self._swap(old, leased):
                result.append(leased)
        return result

    def observe(self, old: DesignJob, receipt: Mapping[str, object]) -> DesignJob:
        if old.status == "reserved":
            raise ValueError("Design not dispatched")
        provider_id = receipt.get("id")
        status = receipt.get("status")
        if (
            not isinstance(provider_id, str)
            or not _GEN.fullmatch(provider_id)
            or (old.provider_id and provider_id != old.provider_id)
            or receipt.get("model") != "juice-1"
            or receipt.get("object") != "generation"
            or receipt.get("client_user_id") != old.id
            or receipt.get("external_reference") != old.id
        ):
            raise ValueError("Juice observation does not match the purchase")
        if old.status in {"settle_due", "refund_due", "completed", "failed"}:
            return old
        new = replace(
            old,
            provider_id=provider_id,
            next_poll=int(self._clock()) + 15,
            revision=old.revision + 1,
        )
        if status == "completed":
            charge = juice_completed_charge(
                receipt,
                job_id=provider_id,
                operation_tag=old.id,
                tariff_version=old.tariff_version,
                held_microdollars=old.held_microdollars,
            )
            new = replace(
                new,
                status="settle_due",
                cost=charge.microdollars,
                prompt_tokens=charge.prompt_tokens,
                completion_tokens=charge.completion_tokens,
                images_generated=charge.images_generated,
            )
        elif status in ("failed", "canceled"):
            new = replace(new, status="refund_due")
        elif status in ("pending", "processing"):
            new = replace(new, status="processing" if old.status == "processing" else str(status))
        else:
            raise ValueError("Unrecognized Juice observation")
        return self._advance(old, new)

    def rejected(self, old: DesignJob) -> DesignJob:
        # Only the enclave that attempted create can attest an explicit rejection.
        # The recovery worker must never infer rejection from a missing provider ID.
        if old.status != "submitting" or old.provider_id:
            raise ValueError("Cannot reject an accepted design")
        return self._advance(
            old,
            replace(
                old,
                status="refund_due",
                next_poll=int(self._clock()) + 1,
                revision=old.revision + 1,
            ),
        )

    def finalize(self, old: DesignJob, auth: GatewayAuthorization) -> DesignJob:
        success = old.status == "settle_due"
        if (
            old.status not in {"settle_due", "refund_due"}
            or not auth.settled
            or (
                auth.id,
                auth.workspace_id,
                auth.key_hash,
                auth.model_id,
                auth.provider,
                auth.endpoint_id,
            )
            != (old.authorization_id, old.workspace_id, old.key_hash, MODEL, PROVIDER, ENDPOINT)
            or auth.finalized_cost_microdollars != old.cost
            or auth.finalization_outcome != ("settled" if success else "refunded")
        ):
            raise ValueError("Juice ledger result does not match the purchase")
        return self._advance(
            old,
            replace(
                old,
                status="completed" if success else "failed",
                next_poll=0,
                revision=old.revision + 1,
            ),
        )

    def _advance(self, old: DesignJob, new: DesignJob) -> DesignJob:
        if self._swap(old, new):
            return new
        latest = self.get(old.id)
        if not latest:
            raise ValueError("Missing Juice purchase")
        return latest
