"""Bind a signed restricted dispatch to its original approval and a live positive hold.

The original boot may have retired. Its proof covers the classification
exchange. Independent approval binds the job and the stored terms. Only
the current authenticated worker may start work.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from trusted_router.sealed_ready import ReadyPlan, _is_precise_utc_datetime
from trusted_router.sealed_start import Hold
from trusted_router.services import batch_booking, batch_creator, batch_frame, batch_manifest
from trusted_router.services.batch_booking import Booking
from trusted_router.services.batch_classification import Pin
from trusted_router.services.batch_dispatch import DispatchIssuer, DispatchQuery, signed_dispatch
from trusted_router.services.batch_manifest import MANIFEST_KIND, LiveApproval, Manifest
from trusted_router.services.batch_origin import OriginalApproval, OriginalResolver
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_batch_runs import BatchRuns

__all__ = [
    "ProvisionedDispatch",
    "WorkerTerms",
]

_REFUSED = "batch dispatch unavailable"
_ZERO_DIGEST = "0" * 64


@dataclass(frozen=True, slots=True, repr=False)
class WorkerTerms:
    """Fresh authoritative transaction terms resolved for one dispatch attempt.

    Returned by the trusted ``resolve`` callback after reading current live
    approval, fixed booking, positive accounting hold, approved route fields,
    and earliest exclusive UTC deadline inside the active transaction only.
    """

    live: LiveApproval
    booking: Booking
    hold: Hold
    provider: str
    model: str
    revision: str
    until: datetime


@dataclass(frozen=True, slots=True, repr=False)
class ProvisionedDispatch:
    """Explicitly configured restricted managed dispatch delegate.

    The resolver must read the current worker roster, image, claim,
    permission, account, policy, route, booking and hold independently
    in the supplied transaction. It verifies both permit commitments
    and supplies the earliest exclusive deadline. Its arguments identify
    work only. The resolver must perform no writes or external effects.
    """

    runs: BatchRuns
    approval: OriginalApproval
    pt: Any
    pins: tuple[Pin, ...]
    accepted_images: frozenset[str]
    issuer: DispatchIssuer
    sign: Callable[[bytes], bytes]
    clock: Callable[[], int]
    resolve: Callable[[Any, Manifest, Pin, int], WorkerTerms]

    def _check_bindings(self) -> None:
        if (
            type(self) is not ProvisionedDispatch
            or type(self.runs) is not BatchRuns
            or type(self.approval) is not OriginalApproval
            or type(self.issuer) is not DispatchIssuer
            or self.pt is None or type(self.pt) is bool
            or not callable(self.sign) or not callable(self.resolve)
            or not callable(self.clock) or not callable(self.runs._clock)
        ):
            raise RunRefused(_REFUSED)
        self.approval.__post_init__()
        self.issuer.__post_init__()
        self._check_roster(self.pins, self.accepted_images)
        if (
            self.issuer.kid in (self.approval.pin.kid, self.approval.issuer.kid)
            or self.issuer.public == self.approval.issuer.public
        ):
            raise RunRefused(_REFUSED)

    def _check_roster(self, pins: tuple[Pin, ...], images: frozenset[str]) -> None:
        if (
            type(pins) is not tuple or not pins or not all(type(pin) is Pin for pin in pins)
            or len({pin.boot_id for pin in pins}) != len(pins)
            or len({pin.kid for pin in pins}) != len(pins)
            or type(images) is not frozenset or not images
            or not all(type(d) is str and batch_manifest._IMAGE_RE.fullmatch(d) for d in images)
        ):
            raise RunRefused(_REFUSED)
        for pin in pins:
            pin.__post_init__()
            if pin.kid in (self.issuer.kid, self.approval.issuer.kid):
                raise RunRefused(_REFUSED)

    def _history(self, tx: Any, query: DispatchQuery) -> Manifest:
        approval = self.approval
        scope = approval.scope
        job = scope.job
        store = self.runs._store
        plan = OriginalResolver(store, approval)(tx, job, scope.shape, query.record_digest)
        if type(plan) is not ReadyPlan or plan.valid() is not True or plan != approval.plan:
            raise RunRefused(_REFUSED)
        row = job.binding.api_key_lookup_hash + ":" + job.batch_id
        raw = store._read_entity_tx(tx, MANIFEST_KIND, row, dict)
        manifest = batch_manifest._decode_manifest(raw, expected_digest=approval.expected_digest)
        if (
            type(manifest) is not Manifest or manifest.job != job or manifest.shape != scope.shape
            or manifest.create != approval.create or manifest.pin != approval.pin
            or manifest.plan != plan or manifest.sequence != scope.sequence
            or not hmac.compare_digest(manifest.route_digest, approval.route_digest)
            or not hmac.compare_digest(manifest.record_digest, query.record_digest)
            or not hmac.compare_digest(manifest.manifest_digest, approval.expected_digest)
            or batch_creator._current_account(self.runs, tx) != plan.account
        ):
            raise RunRefused(_REFUSED)
        return manifest

    def _consume(
        self, tx: Any, query: DispatchQuery, sample: Callable[[Any], int],
    ) -> bool:
        """Run only as the transaction callback of signed_dispatch."""
        if tx is None or type(tx) is bool or type(query) is not DispatchQuery:
            return False
        scope = self.approval.scope
        manifest = self._history(tx, query)
        plan = manifest.plan
        expires = batch_manifest._as_utc(query.expires_at)
        now = sample(tx)
        if not (
            plan.allow_from <= batch_manifest._as_utc(now) < expires <= plan.allow_until
            and scope.run_starts_at <= now < scope.job.binding.work_deadline
            and type(query.index) is int and 0 <= query.index < len(plan.references)
        ):
            return False

        # A replacement has its own boot and permission sequence.
        pin = next((p for p in self.pins if p.boot_id == query.boot_id), None)
        if pin is None or pin.valid_until < query.expires_at or pin.image_digest not in self.accepted_images:
            return False

        # The signed query and booking can agree on the wrong item. Derive
        # the digest before route rewriting from this attempt's verified manifest.
        request_digest = batch_frame._restricted_request_digest(
            manifest.job, manifest.shape, query.index,
        )
        if not hmac.compare_digest(request_digest, query.request_sha256):
            return False
        terms = self.resolve(tx, manifest, pin, query.index)
        if type(terms) is not WorkerTerms or type(terms.live) is not LiveApproval:
            return False
        live = terms.live
        live.__post_init__()
        self._check_roster(live.pins, live.accepted_images)
        if live.approved is not True or pin not in live.pins or pin.image_digest not in live.accepted_images:
            return False

        booking = terms.booking
        if type(booking) is not Booking:
            return False
        booking.__post_init__()
        route = batch_manifest.route_digest(terms.provider, terms.model, terms.revision, scope.unit_maximum)
        if (
            booking.job != manifest.job or booking.budget != plan.budget
            or booking.index != query.index
            or not hmac.compare_digest(request_digest, booking.request_sha256)
            or not hmac.compare_digest(route, manifest.route_digest)
            or not hmac.compare_digest(route, live.route_digest)
            or not hmac.compare_digest(route, booking.route_sha256)
        ):
            return False
        hold = terms.hold
        if (
            type(hold) is not Hold or hold.valid() is not True or hold.account != plan.account
            or not hmac.compare_digest(hold.reference, plan.references[query.index])
            or hold.commitment == _ZERO_DIGEST
            or hmac.compare_digest(hold.commitment, query.permit_sha256)
            or hmac.compare_digest(hold.commitment, booking.permit_sha256)
        ):
            return False

        until = terms.until
        if not _is_precise_utc_datetime(until):
            return False
        upper = min(
            batch_manifest._as_utc(booking.expires_at),
            batch_manifest._as_utc(pin.valid_until),
            batch_manifest._as_utc(manifest.job.binding.work_deadline),
            plan.allow_until,
        )
        after = sample(tx)
        if not (expires <= until <= upper and type(after) is int and now <= after < query.expires_at):
            return False

        def supply_hold(transaction: Any, saved: Booking) -> tuple[Hold, datetime] | None:
            if transaction is not tx or saved is not booking:
                return None
            return hold, until

        return batch_booking.consume_held(
            tx, query, booking=booking, authority=scope.authority, provider=terms.provider,
            model=terms.model, revision=terms.revision, unit_maximum=scope.unit_maximum,
            pt=self.pt, resolve=supply_hold,
        ) is True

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
            if not callable(authenticate_service):
                raise RunRefused(_REFUSED)
            scope = self.approval.scope
            # Use a single database clock floor for authorization, resolution
            # and the last check before commit, including transaction retries.
            # The signing clock is separately checked by signed_dispatch.
            floor = 1
            parsed: DispatchQuery | None = None

            def sample(tx: Any) -> int:
                nonlocal floor, parsed
                if tx is None or authenticate_service() is not True:
                    raise RunRefused(_REFUSED)
                if parsed is None:
                    # signed_dispatch has already authenticated and parsed the body.
                    parsed = DispatchQuery.parse(body)
                now = self.runs._clock(tx)
                parsed.check_time(now)
                if now < floor or not self.issuer.valid_from <= now < self.issuer.valid_until:
                    raise RunRefused(_REFUSED)
                floor = now
                return now

            def consume(tx: Any, query: DispatchQuery) -> bool:
                if parsed is None or query != parsed:
                    return False
                return self._consume(tx, query, sample)

            runs = BatchRuns(self.runs._store, self.runs._workspace, self.runs._owner, sample)
            return signed_dispatch(
                runs=runs, pt=self.pt, authenticate_service=authenticate_service,
                method=method, path=path, body=body, boot_headers=boot_headers,
                pins=self.pins, accepted_images=self.accepted_images,
                job=scope.job, shape=scope.shape, consume=consume,
                issuer=self.issuer, sign=self.sign, clock=self.clock,
            )
        except Exception:
            raise RunRefused(_REFUSED) from None
