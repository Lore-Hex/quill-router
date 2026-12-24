"""Provider-neutral orchestration for historical and recurring trust scans."""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from trusted_router.storage_models import AdverseTrustEvent, TrustEvent
from trusted_router.storage_trust_reconciliation import TrustReconciliationRepository
from trusted_router.stripe_trust_history import StripeTrustScan
from trusted_router.synthetic.alerts import ops_alert
from trusted_router.trust_reconciliation import (
    OBJECT_FALLBACK_WATERMARK_PREFIX,
    BackfillMarker,
    CanonicalTrustRecord,
    OutstandingAdverse,
    _derived_targets,
    canonical_mapping,
    canonical_records_from_events,
    outstanding_is_beyond_horizon,
    reconcile_canonical_mappings,
    reconciliation_tail_start,
)

log = logging.getLogger(__name__)
_FALLBACK_OCCURRED_AT = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class TrustReconcileResult:
    #: The marker this pass computed. Persisted unless ``marker_saved`` is
    #: False: an unclean recurring tick reports its counts here but leaves the
    #: last clean marker in place (see ``reconcile_scan``).
    marker: BackfillMarker
    payments_seen: int
    adverse_seen: int
    outstanding_count: int
    watermark_advanced: bool
    uncredited_payment_refs: tuple[str, ...] = ()
    marker_saved: bool = True
    out_of_scope_ids: tuple[str, ...] = ()


def _event_canonical_key(row: TrustEvent) -> tuple[str, str, str] | None:
    if row.kind not in {"payment", "refund", "dispute"}:
        return None
    canonical_id = row.original_payment_ref if row.kind == "payment" else row.adverse_ref
    if not canonical_id:
        return None
    return (row.provider, row.kind, canonical_id)


def _mask_fallback_stamps(
    records: tuple[CanonicalTrustRecord, ...],
    fallback_keys: set[tuple[str, str, str]],
) -> tuple[CanonicalTrustRecord, ...]:
    if not fallback_keys:
        return records
    return tuple(
        dataclasses.replace(
            record,
            occurred_at=_FALLBACK_OCCURRED_AT,
            provider_subtype=None,
            provider_ordering_watermark=None,
        )
        if record.key in fallback_keys
        else record
        for record in records
    )


def _provider_mapping(
    scan: StripeTrustScan,
    *,
    repository: TrustReconciliationRepository,
    provider: str,
    range_start: datetime,
    range_end: datetime,
) -> tuple[dict[tuple[str, str, str], str], dict[tuple[str, str, str], str]]:
    source_records = tuple(
        record
        for record in canonical_records_from_events(scan.source_events)
        if record.provider == provider
    )
    fallback_keys = {
        record.key
        for record in source_records
        if record.kind in {"refund", "dispute"}
        and (record.provider_ordering_watermark or "").startswith(
            OBJECT_FALLBACK_WATERMARK_PREFIX
        )
    }
    source = canonical_mapping(_mask_fallback_stamps(source_records, fallback_keys))
    source_keys = set(source)
    # Payments are listed by both PaymentIntent.created and Checkout Session.created,
    # so a local payment inside the window must appear in the source even when
    # those clocks cross its boundary. Adverse facts use Event.created and the
    # live writer moves that on every status change, while the scan lists
    # refunds/disputes by the OBJECT's created: an old pending refund that
    # succeeds inside this window would be local-only by clock alone. Adverse
    # completeness is proven the other way (every in-scope refund/dispute needs
    # a local key; non-terminal ones are re-fetched), so local adverse facts
    # join the diff only when the source lists them (P1 review, finding 9).
    # Filter local adverse rows before deriving targets so both sides derive
    # recovery targets from the same set of claims.
    local_all = repository.list_provider_events(provider)
    selected_adverse_payments = {
        row.original_payment_ref
        for row in local_all
        if row.kind in {"refund", "dispute"}
        and _event_canonical_key(row) in source_keys
        and row.original_payment_ref
    }
    local_events = tuple(
        row
        for row in local_all
        if _event_canonical_key(row) in source_keys
        or (
            row.kind == "payment"
            and (
                range_start <= row.occurred_at < range_end
                or row.original_payment_ref in selected_adverse_payments
            )
        )
    )
    local_records = tuple(
        record
        for record in canonical_records_from_events(local_events)
        if record.key in source_keys
        or (record.kind == "payment" and range_start <= record.occurred_at < range_end)
    )
    return source, canonical_mapping(_mask_fallback_stamps(local_records, fallback_keys))


def _alert_uncredited_payment(payment: TrustEvent, *, provider: str) -> None:
    payment_ref = str(payment.original_payment_ref)
    log.warning(
        "trust.backfill.uncredited_payment provider=%s payment_ref=%s workspace_id=%s",
        provider,
        payment_ref,
        payment.workspace_id,
    )
    ops_alert(
        "trust.backfill.uncredited_payment "
        f"provider={provider} payment_ref={payment_ref} workspace_id={payment.workspace_id}",
        fingerprint=["trust.backfill.uncredited_payment", provider, payment_ref],
        tags={"provider": provider, "payment_ref": payment_ref},
    )


def _apply_scan(
    repository: TrustReconciliationRepository,
    scan: StripeTrustScan,
    *,
    provider: str,
    write_payments: bool,
) -> tuple[int, int, tuple[str, ...]]:
    """Apply a scan through the live writers.

    Payment facts are written only by the historical backfill
    (``write_payments=True``) and only when the repository finds local credit
    evidence in the same transaction; an uncredited PaymentIntent counts as
    unmatched and pages. The recurring pass compares payments and applies
    adverse facts only: the crediting webhook is the sole writer of a live
    payment fact, so a scan can never pre-empt it.
    """

    unmatched = len(scan.unmatched_ids)
    semantic_mismatches = 0
    uncredited: list[str] = []
    if write_payments:
        for payment in sorted(scan.payments, key=lambda row: (row.occurred_at, row.event_id)):
            if payment.provider != provider:
                continue
            payment_ref = str(payment.original_payment_ref)
            outcome = repository.write_payment_fact(
                payment,
                evidence_ids=tuple(scan.credit_evidence.get(payment_ref, ())),
            )
            if outcome == "uncredited":
                unmatched += 1
                uncredited.append(payment_ref)
                _alert_uncredited_payment(payment, provider=provider)
    for adverse in sorted(scan.adverse, key=lambda row: (row.occurred_at, row.event_id)):
        if adverse.provider != provider:
            continue
        outcome = repository.write_adverse_fact(adverse)
        if outcome == "inbox":
            unmatched += 1
        elif outcome in {"illegal", "stale"}:
            semantic_mismatches += 1
    return unmatched, semantic_mismatches, tuple(uncredited)


def reconcile_scan(
    repository: TrustReconciliationRepository,
    scan: StripeTrustScan,
    *,
    provider: str,
    account_id: str,
    environment: str,
    source: str,
    source_version: str,
    history_start: datetime,
    closed_through: datetime,
    consistency_delay_seconds: int,
    now: datetime,
    previous_closed_through: datetime | None = None,
    extra_unmatched: int = 0,
    extra_semantic_mismatches: int = 0,
    outstanding_count: int = 0,
    comparison_start: datetime | None = None,
    write_payments: bool = True,
) -> TrustReconcileResult:
    """Apply through live writers, prove two-way parity, then persist marker.

    Marker persistence: the historical backfill (``write_payments=True``)
    always persists, so an unclean backfill is visible as ``completed_at
    NULL`` with ``closed_through=history_start`` and the recurring pass refuses
    it (P1-E). The recurring pass persists only a clean tick: an unclean tick
    (a tail webhook still being retried, a failed re-fetch, an adverse fact in
    the inbox) is transient, so it reports its counts, alerts through the CLI
    and leaves the last clean marker untouched. Fail-closed comes from
    ``trust_reconciled_through`` staleness (TR_TRUST_RECONCILE_MAX_AGE_SECONDS)
    while the next tick re-covers exactly the same tail; overwriting the marker
    with ``completed_at NULL`` would instead latch the job until an operator
    re-ran the full historical backfill (P1 review, findings 3/5/8).
    """

    unmatched, semantic, uncredited = _apply_scan(
        repository, scan, provider=provider, write_payments=write_payments
    )
    source_mapping, local_mapping = _provider_mapping(
        scan,
        repository=repository,
        provider=provider,
        range_start=comparison_start or history_start,
        range_end=closed_through,
    )
    diff = reconcile_canonical_mappings(source_mapping, local_mapping)
    # An uncredited PaymentIntent is already counted once above; its key is
    # also source-only in the two-way diff. Count each missing payment once.
    source_only_uncredited = sum(
        key[0] == provider and key[1] == "payment" and key[2] in uncredited
        for key in diff.source_only
    )
    unmatched += diff.unmatched_count - source_only_uncredited + extra_unmatched
    semantic += diff.semantic_mismatch_count + extra_semantic_mismatches
    clean = unmatched == 0 and semantic == 0
    persisted_closed_through = (
        closed_through
        if clean
        else previous_closed_through or history_start
    )
    marker = BackfillMarker(
        provider=provider,
        account_id=account_id,
        environment=environment,
        source=source,
        source_version=source_version,
        history_start=history_start,
        closed_through=persisted_closed_through,
        consistency_delay_seconds=consistency_delay_seconds,
        unmatched_count=unmatched,
        semantic_mismatch_count=semantic,
        completed_at=now if clean else None,
    )
    marker_saved = clean or write_payments
    if marker_saved:
        repository.save_marker(marker)
    out_of_scope_ids = tuple(
        ref for ref in scan.out_of_scope_ids
        if scan.out_of_scope_providers.get(ref, "stripe") == provider
    )
    if out_of_scope_ids:
        log.info(
            "trust.reconcile.out_of_scope provider=%s out_of_scope_ids=%s",
            provider,
            out_of_scope_ids,
        )
    log.info(
        "trust.backfill.unmatched provider=%s value=%d semantic_mismatch=%d",
        provider,
        unmatched,
        semantic,
    )
    log.info(
        "trust.reconcile.outstanding provider=%s value=%d",
        provider,
        outstanding_count,
    )
    return TrustReconcileResult(
        marker=marker,
        payments_seen=sum(row.provider == provider for row in scan.payments),
        adverse_seen=sum(row.provider == provider for row in scan.adverse),
        outstanding_count=outstanding_count,
        watermark_advanced=clean and persisted_closed_through != previous_closed_through,
        uncredited_payment_refs=uncredited,
        marker_saved=marker_saved,
        out_of_scope_ids=out_of_scope_ids,
    )


def run_historical_backfill(
    repository: TrustReconciliationRepository,
    scan: StripeTrustScan,
    *,
    provider: str,
    account_id: str,
    environment: str,
    source: str,
    source_version: str,
    history_start: datetime,
    closed_through: datetime,
    consistency_delay_seconds: int,
    now: datetime,
) -> TrustReconcileResult:
    if closed_through > now - timedelta(seconds=consistency_delay_seconds):
        raise ValueError("closed_through enters the provider consistency-delay window")
    return reconcile_scan(
        repository,
        scan,
        provider=provider,
        account_id=account_id,
        environment=environment,
        source=source,
        source_version=source_version,
        history_start=history_start,
        closed_through=closed_through,
        consistency_delay_seconds=consistency_delay_seconds,
        now=now,
        write_payments=True,
    )


@dataclass(frozen=True, slots=True)
class PaymentPlan:
    provider: str
    payment_ref: str
    workspace_id: str
    occurred_at: datetime
    payment_amount_micro: int
    credited_micro: int
    currency: str | None
    local_fact: bool
    credit_evidence: tuple[str, ...]
    credited_locally: bool
    action: str  # "write" | "already_present" | "refuse_uncredited"


@dataclass(frozen=True, slots=True)
class AdversePlan:
    provider: str
    kind: str
    adverse_ref: str
    payment_ref: str
    workspace_id: str | None
    lifecycle_status: str
    amount_micro: int
    action: str  # "apply" | "replay" | "inbox"
    recovery_target_micro: int
    recovery_debit_micro: int
    latch_implied: bool


@dataclass(frozen=True, slots=True)
class BackfillPlan:
    provider: str
    payments: tuple[PaymentPlan, ...]
    adverse: tuple[AdversePlan, ...]
    unmatched_ids: tuple[str, ...]
    out_of_scope_ids: tuple[str, ...] = ()

    @property
    def uncredited_count(self) -> int:
        return sum(row.action == "refuse_uncredited" for row in self.payments)


def plan_historical_backfill(
    repository: TrustReconciliationRepository,
    scan: StripeTrustScan,
    *,
    provider: str,
) -> BackfillPlan:
    """Read-only preview of what ``run_historical_backfill`` would write.

    Per PaymentIntent: whether it is credited locally (a stored fact whose
    ``stripe_event`` marker exists, or derivable evidence) and the action the
    apply run would take. Per refund/dispute: the transition, the recovery
    debit the writer would take (derived target minus what is already
    recovered) and whether the workspace latch is implied. Nothing is written.
    """

    local_events = repository.list_provider_events(provider)
    local_payments = {
        str(row.original_payment_ref): row
        for row in local_events
        if row.kind == "payment" and row.original_payment_ref
    }
    local_adverse = {
        str(row.adverse_ref): row for row in local_events if row.kind != "payment" and row.adverse_ref
    }
    payments: list[PaymentPlan] = []
    source_payments: dict[str, TrustEvent] = {}
    for payment in sorted(scan.payments, key=lambda row: (row.occurred_at, row.event_id)):
        if payment.provider != provider:
            continue
        payment_ref = str(payment.original_payment_ref)
        source_payments[payment_ref] = payment
        existing = local_payments.get(payment_ref)
        evidence = tuple(scan.credit_evidence.get(payment_ref, ()))
        probe = evidence if existing is None else tuple(dict.fromkeys((*evidence, existing.event_id)))
        credited_locally = repository.has_credit_evidence(probe)
        if existing is not None:
            action = "already_present"
        elif credited_locally:
            action = "write"
        else:
            action = "refuse_uncredited"
        payments.append(
            PaymentPlan(
                provider=provider,
                payment_ref=payment_ref,
                workspace_id=payment.workspace_id,
                occurred_at=payment.occurred_at,
                payment_amount_micro=int(payment.payment_amount_micro or 0),
                credited_micro=int(payment.credited_micro or 0),
                currency=payment.currency,
                local_fact=existing is not None,
                credit_evidence=evidence,
                credited_locally=credited_locally,
                action=action,
            )
        )
    adverse_plans: list[AdversePlan] = []
    source_adverse = {
        str(row.adverse_ref): row
        for row in scan.source_events
        if row.kind != "payment" and row.adverse_ref
    }
    projected_adverse: dict[str, dict[str, TrustEvent]] = {}
    for row in local_events:
        if row.kind != "payment" and row.original_payment_ref and row.adverse_ref:
            projected_adverse.setdefault(row.original_payment_ref, {})[row.adverse_ref] = row
    projected_target: dict[str, int] = {}
    for adverse in sorted(scan.adverse, key=lambda row: (row.occurred_at, row.event_id)):
        if adverse.provider != provider:
            continue
        payment_ref = adverse.original_payment_ref
        paid: TrustEvent | None = local_payments.get(payment_ref) or source_payments.get(
            payment_ref
        )
        existing_adverse = local_adverse.get(adverse.adverse_ref)
        if paid is None:
            action = "inbox"
        elif (
            existing_adverse is not None
            and existing_adverse.lifecycle_status == adverse.lifecycle_status
        ):
            action = "replay"
        else:
            action = "apply"
        target = 0
        debit = 0
        if paid is not None:
            claims = projected_adverse.setdefault(payment_ref, {})
            if payment_ref not in projected_target:
                projected_target[payment_ref] = int(
                    paid.recovery_target
                    if paid.recovery_target is not None
                    else (paid.recovered_micro or 0)
                )
            projected = source_adverse.get(adverse.adverse_ref)
            if action == "apply" and projected is not None:
                if (
                    existing_adverse is not None
                    and existing_adverse.recovery_target is not None
                ):
                    projected = dataclasses.replace(
                        projected, recovery_target=existing_adverse.recovery_target
                    )
                claims[adverse.adverse_ref] = projected
            target = _derived_targets([paid, *claims.values()]).get(
                (provider, payment_ref), 0
            )
            if action == "apply":
                debit = max(0, target - projected_target[payment_ref])
                projected_target[payment_ref] = target
        adverse_plans.append(
            AdversePlan(
                provider=provider,
                kind=adverse.kind,
                adverse_ref=adverse.adverse_ref,
                payment_ref=adverse.original_payment_ref,
                workspace_id=paid.workspace_id if paid is not None else None,
                lifecycle_status=adverse.lifecycle_status,
                amount_micro=adverse.amount_micro,
                action=action,
                recovery_target_micro=target,
                recovery_debit_micro=debit,
                latch_implied=action == "apply",
            )
        )
    return BackfillPlan(
        provider=provider,
        payments=tuple(payments),
        adverse=tuple(adverse_plans),
        unmatched_ids=tuple(
            ref for ref in scan.unmatched_ids
            if scan.unmatched_providers.get(ref, "stripe") == provider
        ),
        out_of_scope_ids=tuple(
            ref for ref in scan.out_of_scope_ids
            if scan.out_of_scope_providers.get(ref, "stripe") == provider
        ),
    )


RefetchAdverse = Callable[
    [OutstandingAdverse, datetime],
    tuple[AdverseTrustEvent, OutstandingAdverse]
    | tuple[AdverseTrustEvent, OutstandingAdverse, TrustEvent],
]
AlertHorizon = Callable[[OutstandingAdverse], None]


def run_recurring_reconciliation(
    repository: TrustReconciliationRepository,
    scan_tail: Callable[[datetime, datetime], StripeTrustScan],
    refetch_adverse: RefetchAdverse,
    *,
    provider: str,
    account_id: str,
    environment: str,
    source: str,
    source_version: str,
    cadence_seconds: int,
    now: datetime,
    alert_horizon: AlertHorizon,
) -> TrustReconcileResult:
    marker = repository.get_marker(
        provider, account_id, environment, source, source_version
    )
    if marker is None:
        raise RuntimeError("historical trust marker is absent; recurring pass refused")
    if marker.completed_at is None or not marker.is_complete:
        # Only the historical backfill persists an incomplete marker (an
        # unclean recurring tick leaves the last clean one in place, see
        # reconcile_scan), and it does so with closed_through=history_start.
        # Rescanning from there every tick would re-list the whole history and
        # re-page on every PaymentIntent it already refused; the fix is a clean
        # re-run of the historical job, never the recurring pass.
        raise RuntimeError(
            "historical trust marker is incomplete (completed_at IS NULL); "
            "recurring pass refused"
        )
    tail_start = reconciliation_tail_start(
        marker.closed_through,
        consistency_delay_seconds=marker.consistency_delay_seconds,
        cadence_seconds=cadence_seconds,
    )
    tail_end = now.astimezone(UTC) - timedelta(
        seconds=marker.consistency_delay_seconds
    )
    scan = scan_tail(tail_start, tail_end)
    failed_refetches = 0
    refetch_semantic_mismatches = 0
    outstanding = repository.list_outstanding(provider)
    merged_source: dict[tuple[str, str, str], TrustEvent] = {}
    unkeyed_source: list[TrustEvent] = []
    if outstanding:
        for item in scan.source_events:
            key = _event_canonical_key(item)
            if key is None:
                unkeyed_source.append(item)
            else:
                merged_source[key] = item
    # The ledger as the re-fetch finds it, by canonical key.
    ledger = {
        key: item
        for item in (repository.list_provider_events(provider) if outstanding else ())
        if (key := _event_canonical_key(item)) is not None
    }
    refetched_any = False
    for row in outstanding:
        try:
            fetched = refetch_adverse(row, now)
            refetched_payment: TrustEvent | None
            if len(fetched) == 3:
                event, refreshed, refetched_payment = fetched
            else:
                event, refreshed = fetched
                refetched_payment = None
            if (
                event.provider != row.provider
                or event.adverse_ref != row.adverse_ref
                or event.kind != row.kind
                or event.original_payment_ref != row.original_payment_ref
            ):
                refetch_semantic_mismatches += 1
                continue
            if refetched_payment is not None and (
                refetched_payment.kind != "payment"
                or refetched_payment.provider != row.provider
                or refetched_payment.original_payment_ref != row.original_payment_ref
            ):
                refetch_semantic_mismatches += 1
                continue
            pre_horizon_status = event.lifecycle_status
            if outstanding_is_beyond_horizon(refreshed, now=now):
                alert_horizon(refreshed)
                # The horizon ends the fact as the ledger has it: it is no Event
                # of the provider, whose own may be gone by now. So it sorts
                # after the ledger's last Event and keeps that one's stamps.
                known = ledger.get((row.provider, row.kind, row.adverse_ref))
                if known is not None and (
                    str(known.provider_ordering_watermark or "")
                    > event.provider_ordering_watermark
                ):
                    event = dataclasses.replace(
                        event,
                        occurred_at=known.occurred_at,
                        provider_subtype=str(known.provider_subtype or ""),
                        provider_ordering_watermark=str(known.provider_ordering_watermark),
                    )
                event = dataclasses.replace(
                    event,
                    lifecycle_status="terminal_by_horizon",
                    provider_ordering_watermark=(
                        event.provider_ordering_watermark + ":terminal_by_horizon"
                    ),
                )
            outcome = repository.write_adverse_fact(event)
            if outcome == "inbox":
                failed_refetches += 1
                continue
            if outcome in {"illegal", "stale"}:
                refetch_semantic_mismatches += 1
            payment_event = refetched_payment
            if payment_event is None:
                payment_event = ledger.get((row.provider, "payment", event.original_payment_ref))
            if payment_event is not None:
                payment_key = _event_canonical_key(payment_event)
                if payment_key is not None:
                    existing_payment = merged_source.get(payment_key)
                    if existing_payment is None:
                        merged_source[payment_key] = payment_event
                    elif refetched_payment is not None and (
                        existing_payment.workspace_id != payment_event.workspace_id
                        or existing_payment.payment_amount_micro
                        != payment_event.payment_amount_micro
                        or existing_payment.credited_micro != payment_event.credited_micro
                        or existing_payment.currency != payment_event.currency
                        or existing_payment.occurred_at != payment_event.occurred_at
                        or existing_payment.provider_subtype != payment_event.provider_subtype
                        or existing_payment.lifecycle_status != payment_event.lifecycle_status
                    ):
                        refetch_semantic_mismatches += 1
                preserved_target = (
                    payment_event.credited_micro
                    if (
                        event.lifecycle_status == "terminal_by_horizon"
                        and event.kind == "dispute"
                        and pre_horizon_status in {"succeeded", "lost"}
                    )
                    else None
                )
                source_adverse = TrustEvent(
                    workspace_id=payment_event.workspace_id,
                    event_id=event.event_id,
                    kind=event.kind,
                    provider=event.provider,
                    amount_micro=event.amount_micro,
                    original_payment_ref=event.original_payment_ref,
                    adverse_ref=event.adverse_ref,
                    occurred_at=event.occurred_at,
                    recorded_at=now,
                    payment_amount_micro=payment_event.payment_amount_micro,
                    currency=payment_event.currency,
                    credited_micro=payment_event.credited_micro,
                    recovered_micro=None,
                    provider_subtype=event.provider_subtype,
                    lifecycle_status=event.lifecycle_status,
                    cumulative_refunded=None,
                    recovery_target=preserved_target,
                    debit_status=None,
                    unrecovered_micro=None,
                    provider_ordering_watermark=event.provider_ordering_watermark,
                )
                adverse_key = _event_canonical_key(source_adverse)
                if adverse_key is not None:
                    merged_source[adverse_key] = source_adverse
                    refetched_any = True
        except Exception:
            log.exception(
                "trust adverse re-fetch failed provider=%s adverse_ref=%s",
                provider,
                row.adverse_ref,
            )
            failed_refetches += 1
    if refetched_any:
        scan = dataclasses.replace(
            scan,
            source_events=(*unkeyed_source, *merged_source.values()),
        )
    return reconcile_scan(
        repository,
        scan,
        provider=provider,
        account_id=account_id,
        environment=environment,
        source=source,
        source_version=source_version,
        history_start=marker.history_start,
        closed_through=tail_end,
        consistency_delay_seconds=marker.consistency_delay_seconds,
        now=now,
        previous_closed_through=marker.closed_through,
        extra_unmatched=failed_refetches,
        extra_semantic_mismatches=refetch_semantic_mismatches,
        outstanding_count=len(outstanding),
        comparison_start=tail_start,
        write_payments=False,
    )
