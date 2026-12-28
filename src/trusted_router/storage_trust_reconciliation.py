"""Backend adapters for durable trust backfill markers and shard watermarks."""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any, Protocol

from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_counter_dml import insert_entity_dml_at
from trusted_router.storage_gcp_trust import (
    TRUST_EVENT_COLUMNS,
    RecordingReader,
    _read_payment_tx,
    drain_matching_trust_inbox_tx,
    insert_credit_trust_event,
)
from trusted_router.storage_models import AdverseTrustEvent, CreditProvenance, TrustEvent
from trusted_router.trust_reconciliation import (
    STRIPE_TRUST_SOURCE,
    STRIPE_TRUST_SOURCE_VERSION,
    BackfillMarker,
    OutstandingAdverse,
)

log = logging.getLogger(__name__)

# The watermark derivation's reads, as constants: the tier job's bulk pass
# (trust_tier_bulk.py) answers exactly these queries from one snapshot.
WORKSPACE_PAYMENT_PROVIDERS_SQL = (
    "SELECT DISTINCT provider FROM tr_trust_event "
    "WHERE workspace_id=@workspace_id AND kind='payment'"
)
MATCHING_MARKERS_SQL = (
    "SELECT closed_through FROM tr_trust_backfill "
    "WHERE provider=@provider AND completed_at IS NOT NULL "
    "AND unmatched_count=0 AND semantic_mismatch_count=0 "
    "AND environment=@environment AND source=@source "
    "AND source_version=@source_version"
)
SHARD_WATERMARKS_SQL = (
    "SELECT shard, trust_reconciled_through FROM tr_credit_balance "
    "WHERE workspace_id=@workspace_id ORDER BY shard"
)


def expected_reconciled_through(
    workspace_providers: Iterable[str],
    qualifying_providers: frozenset[str],
    matching_markers: Callable[[str], list[Any]],
) -> datetime | None:
    """The watermark a workspace's shards should hold.

    Its payment providers, whatever the payments' lifecycle status, that
    qualify; for each, exactly one matching marker across its account IDs.
    None when any provider has no matching marker or more than one, and
    otherwise the earliest ``closed_through``.
    """

    providers = set(workspace_providers) & qualifying_providers
    watermarks: list[datetime] = []
    for provider in sorted(providers):
        rows = matching_markers(provider)
        if len(rows) != 1:
            return None
        watermarks.append(rows[0])
    return min(watermarks) if watermarks else None


def read_expected_reconciled_through(
    reader: Any,
    types: Any,
    workspace_id: str,
    qualifying_providers: frozenset[str],
    *,
    environment: str,
) -> tuple[datetime | None, str]:
    """``expected_reconciled_through`` from ``reader``'s rows, with a digest."""

    from trusted_router.storage_gcp_trust import _digest_value, inputs_digest

    provider_rows = list(
        reader.execute_sql(
            WORKSPACE_PAYMENT_PROVIDERS_SQL,
            params={"workspace_id": workspace_id},
            param_types={"workspace_id": types.STRING},
        )
    )
    seen: dict[str, list[Any]] = {}

    def matching_markers(provider: str) -> list[Any]:
        rows = list(
            reader.execute_sql(
                MATCHING_MARKERS_SQL,
                params={
                    "provider": provider,
                    "environment": environment,
                    "source": STRIPE_TRUST_SOURCE,
                    "source_version": STRIPE_TRUST_SOURCE_VERSION,
                },
                param_types={
                    "provider": types.STRING,
                    "environment": types.STRING,
                    "source": types.STRING,
                    "source_version": types.STRING,
                },
            )
        )
        # Full precision: two markers that differ only below a microsecond must
        # sort the same way whichever order the reader returned them in.
        seen[provider] = sorted((row[0] for row in rows), key=_digest_value)
        return [row[0] for row in rows]

    providers = sorted({str(row[0]) for row in provider_rows})
    expected = expected_reconciled_through(providers, qualifying_providers, matching_markers)
    return expected, inputs_digest(providers, sorted(seen.items()), expected)


def watermark_digest(expected_digest: str, shard_rows: Any) -> str:
    """The digest of a watermark decision: its expected value's inputs and the
    shards' stored values, which decide whether anything is written."""

    from trusted_router.storage_gcp_trust import inputs_digest

    return inputs_digest(expected_digest, [list(row) for row in shard_rows])


def same_instant(left: datetime | None, right: datetime | None) -> bool:
    """Equal timestamps at full precision; NULL equals only NULL.

    Spanner TIMESTAMP keeps nanoseconds, but ``DatetimeWithNanoseconds``
    inherits ``datetime``'s microsecond equality, so two values that differ
    below a microsecond would compare equal and a stale shard would never be
    rewritten.
    """

    if left is None or right is None:
        return left is None and right is None
    left_ns = getattr(left, "nanosecond", left.microsecond * 1000)
    right_ns = getattr(right, "nanosecond", right.microsecond * 1000)
    return left == right and left_ns == right_ns

MARKER_KEY_COLUMNS = (
    "provider",
    "account_id",
    "environment",
    "source",
    "source_version",
)
MARKER_COLUMNS = (
    *MARKER_KEY_COLUMNS,
    "history_start",
    "closed_through",
    "consistency_delay_seconds",
    "unmatched_count",
    "semantic_mismatch_count",
    "completed_at",
)


class TrustReconciliationRepository(Protocol):
    def get_marker(
        self,
        provider: str,
        account_id: str,
        environment: str,
        source: str,
        source_version: str,
    ) -> BackfillMarker | None: ...

    def save_marker(self, marker: BackfillMarker) -> None: ...

    def write_payment_fact(
        self, event: TrustEvent, *, evidence_ids: tuple[str, ...] = ()
    ) -> str:
        """Insert a payment fact only with local credit evidence in the transaction.

        Returns ``"inserted"``, ``"duplicate"`` (a fact for this provider and
        PaymentIntent already exists; nothing written) or ``"uncredited"`` (no
        ``stripe_event`` marker under any of ``evidence_ids``; nothing written).
        A fact written before the crediting webhook is processed makes that
        webhook answer ``credited:false`` and Stripe stops retrying, so the
        evidence check and the insert share one transaction.

        The insert also writes a ``stripe_event`` marker under the fact's own
        ``event_id`` with ``credited_by_event_id`` naming the evidence that
        matched -- the convention ``credit_workspace_typed_direct`` uses when
        it credits a scan-written fact. Without it the typed credit path's
        second layer reads every backfilled fact as "written by a scan and
        never credited" and credits it again on the next distinct Stripe
        event for the same PaymentIntent.
        """
        ...

    def has_credit_evidence(self, evidence_ids: tuple[str, ...]) -> bool: ...
    def write_adverse_fact(self, event: AdverseTrustEvent) -> str: ...
    def list_provider_events(self, provider: str) -> tuple[TrustEvent, ...]: ...
    def list_outstanding(self, provider: str) -> tuple[OutstandingAdverse, ...]: ...
    def replicate_workspace_watermark(
        self,
        workspace_id: str,
        qualifying_providers: frozenset[str],
        *,
        environment: str = "production",
    ) -> datetime | None: ...


def credited_fact_marker_body(recorded_at: datetime, credited_by_event_id: str) -> dict[str, str]:
    """``stripe_event`` body for a payment fact whose credit evidence was ``credited_by_event_id``."""

    created_at = recorded_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return {"created_at": created_at, "credited_by_event_id": credited_by_event_id}


def _event_from_row(row: Any) -> TrustEvent:
    values = list(row)
    for index in (7, 8):
        if isinstance(values[index], str):
            values[index] = datetime.fromisoformat(values[index].replace("Z", "+00:00"))
    return TrustEvent(*values)


def _marker_from_row(row: Any) -> BackfillMarker:
    values = list(row)
    for index in (5, 6, 10):
        if isinstance(values[index], str):
            values[index] = datetime.fromisoformat(values[index].replace("Z", "+00:00"))
    return BackfillMarker(*values)


def _outstanding(events: Iterable[TrustEvent]) -> tuple[OutstandingAdverse, ...]:
    rows: list[OutstandingAdverse] = []
    for event in events:
        if event.kind == "refund" and event.lifecycle_status == "pending":
            pass
        elif event.kind == "dispute" and event.lifecycle_status not in {
            "won",
            "lost",
            "closed",
            "terminal_by_horizon",
        }:
            pass
        else:
            continue
        assert event.adverse_ref is not None
        assert event.original_payment_ref is not None
        rows.append(
            OutstandingAdverse(
                provider=event.provider,
                kind=event.kind,
                adverse_ref=event.adverse_ref,
                original_payment_ref=event.original_payment_ref,
                lifecycle_status=str(event.lifecycle_status),
                occurred_at=event.occurred_at,
                provider_ordering_watermark=event.provider_ordering_watermark,
            )
        )
    return tuple(sorted(rows, key=lambda row: (row.occurred_at, row.adverse_ref)))


class SpannerTrustReconciliationRepository:
    def __init__(self, store: Any) -> None:
        self.store = store

    def get_marker(
        self,
        provider: str,
        account_id: str,
        environment: str,
        source: str,
        source_version: str,
    ) -> BackfillMarker | None:
        query = (
            "SELECT " + ", ".join(MARKER_COLUMNS) + " FROM tr_trust_backfill "  # noqa: S608 - fixed columns.
            "WHERE provider=@provider AND account_id=@account_id "
            "AND environment=@environment AND source=@source "
            "AND source_version=@source_version"
        )
        params = dict(
            zip(
                MARKER_KEY_COLUMNS,
                (provider, account_id, environment, source, source_version),
                strict=True,
            )
        )
        with self.store._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    query,
                    params=params,
                    param_types={key: self.store._param_types.STRING for key in params},
                )
            )
        if len(rows) > 1:
            raise RuntimeError("trust backfill marker primary key is not unique")
        return None if not rows else _marker_from_row(rows[0])

    def save_marker(self, marker: BackfillMarker) -> None:
        completed_at = marker.completed_at if marker.is_complete else None

        def txn(transaction: Any) -> None:
            params = dataclasses.asdict(marker)
            params["completed_at"] = completed_at
            types = self.store._param_types
            param_types = {
                **{key: types.STRING for key in MARKER_KEY_COLUMNS},
                "history_start": types.TIMESTAMP,
                "closed_through": types.TIMESTAMP,
                "consistency_delay_seconds": types.INT64,
                "unmatched_count": types.INT64,
                "semantic_mismatch_count": types.INT64,
                "completed_at": types.TIMESTAMP,
            }
            updated = transaction.execute_update(
                "UPDATE tr_trust_backfill SET history_start=@history_start, "
                "closed_through=@closed_through, "
                "consistency_delay_seconds=@consistency_delay_seconds, "
                "unmatched_count=@unmatched_count, "
                "semantic_mismatch_count=@semantic_mismatch_count, "
                "completed_at=@completed_at WHERE provider=@provider "
                "AND account_id=@account_id AND environment=@environment "
                "AND source=@source AND source_version=@source_version",
                params=params,
                param_types=param_types,
            )
            if int(updated) == 0:
                # DML, not a mutation: this transaction already issued DML and
                # Spanner-side policy (docs §5) forbids mixing the two.
                inserted = transaction.execute_update(
                    "INSERT INTO tr_trust_backfill ("  # noqa: S608 - fixed columns.
                    + ", ".join(MARKER_COLUMNS)
                    + ") VALUES ("
                    + ", ".join(f"@{column}" for column in MARKER_COLUMNS)
                    + ")",
                    params=params,
                    param_types=param_types,
                )
                if int(inserted) != 1:
                    raise RuntimeError("trust backfill marker insert did not write one row")
            elif int(updated) != 1:
                raise RuntimeError("trust backfill marker update was not unique")

        self.store._run_in_transaction(txn)

    def _credit_evidence_tx(
        self, transaction: Any, evidence_ids: tuple[str, ...]
    ) -> str | None:
        """Return the first evidence id whose ``stripe_event`` marker exists."""

        for evidence_id in evidence_ids:
            if evidence_id and (
                self.store._read_entity_tx(transaction, "stripe_event", evidence_id, dict)
                is not None
            ):
                return evidence_id
        return None

    def has_credit_evidence(self, evidence_ids: tuple[str, ...]) -> bool:
        if not any(evidence_ids):
            return False
        # One entity read per candidate id: a single-use snapshot permits one.
        with self.store._database.snapshot(multi_use=True) as snapshot:
            return self._credit_evidence_tx(snapshot, evidence_ids) is not None

    def write_payment_fact(
        self, event: TrustEvent, *, evidence_ids: tuple[str, ...] = ()
    ) -> str:
        if event.kind != "payment" or not event.original_payment_ref:
            raise ValueError("write_payment_fact accepts payment facts only")
        original_payment_ref = event.original_payment_ref

        def txn(transaction: Any) -> tuple[str, tuple[Any, ...]]:
            existing = _read_payment_tx(
                transaction,
                self.store._param_types,
                provider=event.provider,
                original_payment_ref=original_payment_ref,
            )
            if existing is not None:
                return "duplicate", ()
            credited_by = self._credit_evidence_tx(transaction, evidence_ids)
            if credited_by is None:
                return "uncredited", ()
            if not insert_credit_trust_event(transaction, self.store._param_types, event):
                raise RuntimeError("payment fact insert lost its dedup guard in-transaction")
            # The fact's own id is marked credited in the same transaction so
            # the typed credit path treats every later Stripe event for this
            # PaymentIntent as a replay (see the protocol docstring). A marker
            # left behind by a withdrawn fact (runbook rollback deletes
            # tr_trust_event rows only) is kept as it is.
            if (
                self.store._read_entity_tx(transaction, "stripe_event", event.event_id, dict)
                is None
            ):
                insert_entity_dml_at(
                    transaction,
                    self.store._param_types,
                    "stripe_event",
                    event.event_id,
                    json_body(credited_fact_marker_body(event.recorded_at, credited_by)),
                    event.recorded_at,
                )
            drained = drain_matching_trust_inbox_tx(
                transaction,
                self.store._param_types,
                provider=event.provider,
                original_payment_ref=original_payment_ref,
                now=event.recorded_at,
                read_entity_tx=self.store._read_entity_tx,
                write_entity_tx=self.store._write_entity_trust_dml_tx,
            )
            return "inserted", tuple(drained)

        outcome, drained = self.store._run_in_transaction(txn)
        for result in drained:
            self.store._alert_unrecovered_principal(result)
        return str(outcome)

    def write_adverse_fact(self, event: AdverseTrustEvent) -> str:
        return str(self.store.record_adverse_trust_event(event).outcome)

    def list_provider_events(self, provider: str) -> tuple[TrustEvent, ...]:
        query = (
            "SELECT " + ", ".join(TRUST_EVENT_COLUMNS) + " FROM tr_trust_event "  # noqa: S608 - fixed columns.
            "WHERE provider=@provider ORDER BY occurred_at, event_id"
        )
        with self.store._database.snapshot() as snapshot:
            rows = snapshot.execute_sql(
                query,
                params={"provider": provider},
                param_types={"provider": self.store._param_types.STRING},
            )
            return tuple(_event_from_row(row) for row in rows)

    def list_outstanding(self, provider: str) -> tuple[OutstandingAdverse, ...]:
        return _outstanding(self.list_provider_events(provider))

    def replicate_workspace_watermark(
        self,
        workspace_id: str,
        qualifying_providers: frozenset[str],
        *,
        environment: str = "production",
        observe: Callable[[str, str], None] | None = None,
    ) -> datetime | None:
        """Write the expected watermark to every shard that lacks it.

        ``observe`` is told ``("watermark_changed", digest)`` when the write
        changed a stored value. A write after a failed snapshot precheck that
        stores the value already there is not reported. It is told
        ``("watermark_refused", digest)`` when the derivation raised on the
        rows it read, before the error goes on.
        """

        types = self.store._param_types

        def reconciled_through(reader: Any) -> tuple[datetime | None, str]:
            return read_expected_reconciled_through(
                reader, types, workspace_id, qualifying_providers, environment=environment
            )

        # The tier job replicates every workspace's watermark each run, but the
        # value only moves when a provider backfill advances. Decide on a
        # lock-free snapshot first and skip the read-write transaction when every
        # shard already holds the value; on any read failure, fall through.
        database = getattr(self.store, "_database", None)
        if database is not None:
            try:
                with database.snapshot(multi_use=True) as snapshot:
                    expected, _digest = reconciled_through(snapshot)
                    current = list(
                        snapshot.execute_sql(
                            SHARD_WATERMARKS_SQL,
                            params={"workspace_id": workspace_id},
                            param_types={"workspace_id": types.STRING},
                        )
                    )
            except Exception:
                log.info(
                    "trust.watermark_snapshot_precheck_failed workspace_id=%s",
                    workspace_id,
                    exc_info=True,
                )
            else:
                if current and all(same_instant(row[1], expected) for row in current):
                    return expected

        changed: list[str] = []
        refused: list[str] = []

        def txn(transaction: Any) -> datetime | None:
            changed.clear()
            refused.clear()
            reader = RecordingReader(transaction)
            try:
                reconciled, digest = reconciled_through(reader)
                shard_rows = list(
                    reader.execute_sql(
                        SHARD_WATERMARKS_SQL,
                        params={"workspace_id": workspace_id},
                        param_types={"workspace_id": types.STRING},
                    )
                )
            except Exception:
                if (refusal := reader.refusal_digest()) is not None:
                    refused.append(refusal)
                raise
            if not all(same_instant(row[1], reconciled) for row in shard_rows):
                changed.append(watermark_digest(digest, shard_rows))
            updated = transaction.execute_update(
                "UPDATE tr_credit_balance SET trust_reconciled_through=@watermark "
                "WHERE workspace_id=@workspace_id",
                params={"watermark": reconciled, "workspace_id": workspace_id},
                param_types={"watermark": types.TIMESTAMP, "workspace_id": types.STRING},
            )
            if int(updated) != len(shard_rows):
                raise RuntimeError("trust watermark replication missed an active shard")
            return reconciled

        try:
            reconciled = self.store._run_in_transaction(txn)
        except Exception:
            if refused and observe is not None:
                observe("watermark_refused", refused[-1])
            raise
        if changed and observe is not None:
            observe("watermark_changed", changed[-1])
        return reconciled


class PostgresTrustReconciliationRepository:
    def __init__(self, store: Any) -> None:
        self.store = store

    def get_marker(
        self,
        provider: str,
        account_id: str,
        environment: str,
        source: str,
        source_version: str,
    ) -> BackfillMarker | None:
        def read(conn: Any) -> BackfillMarker | None:
            row = conn.execute(
                "SELECT " + ", ".join(MARKER_COLUMNS) + " FROM tr_trust_backfill "  # noqa: S608 - fixed columns.
                "WHERE provider=%s AND account_id=%s AND environment=%s "
                "AND source=%s AND source_version=%s",
                (provider, account_id, environment, source, source_version),
            ).fetchone()
            return None if row is None else _marker_from_row(row)

        return self.store._run_transaction(read)

    def save_marker(self, marker: BackfillMarker) -> None:
        completed_at = marker.completed_at if marker.is_complete else None
        values = [getattr(marker, column) for column in MARKER_COLUMNS]
        values[-1] = completed_at

        def write(conn: Any) -> None:
            conn.execute(
                "INSERT INTO tr_trust_backfill (" + ", ".join(MARKER_COLUMNS) + ") "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (provider, account_id, environment, source, source_version) "
                "DO UPDATE SET history_start=EXCLUDED.history_start, "
                "closed_through=EXCLUDED.closed_through, "
                "consistency_delay_seconds=EXCLUDED.consistency_delay_seconds, "
                "unmatched_count=EXCLUDED.unmatched_count, "
                "semantic_mismatch_count=EXCLUDED.semantic_mismatch_count, "
                "completed_at=EXCLUDED.completed_at",
                tuple(values),
            )

        self.store._run_transaction(write)

    def _credit_evidence_tx(self, conn: Any, evidence_ids: tuple[str, ...]) -> str | None:
        """Return the first evidence id whose ``stripe_event`` marker exists."""

        for evidence_id in evidence_ids:
            if evidence_id and (
                self.store._read_entity_tx(conn, "stripe_event", evidence_id, dict) is not None
            ):
                return evidence_id
        return None

    def has_credit_evidence(self, evidence_ids: tuple[str, ...]) -> bool:
        if not any(evidence_ids):
            return False
        return (
            self.store._run_transaction(
                lambda conn: self._credit_evidence_tx(conn, evidence_ids)
            )
            is not None
        )

    def write_payment_fact(
        self, event: TrustEvent, *, evidence_ids: tuple[str, ...] = ()
    ) -> str:
        if event.kind != "payment" or not event.original_payment_ref:
            raise ValueError("write_payment_fact accepts payment facts only")
        provenance = CreditProvenance(
            source=str(event.provider_subtype),
            provider=event.provider,
            external_ref=event.original_payment_ref,
            occurred_at=event.occurred_at,
        )

        def write(conn: Any) -> str:
            existing = conn.execute(
                "SELECT 1 FROM tr_trust_event WHERE provider=%s AND kind='payment' "
                "AND original_payment_ref=%s",
                (event.provider, event.original_payment_ref),
            ).fetchone()
            if existing is not None:
                return "duplicate"
            credited_by = self._credit_evidence_tx(conn, evidence_ids)
            if credited_by is None:
                return "uncredited"
            inserted = self.store._insert_credit_trust_event_tx(
                conn,
                workspace_id=event.workspace_id,
                event_id=event.event_id,
                amount_microdollars=int(event.credited_micro or 0),
                provenance=provenance,
                recorded_at=event.recorded_at,
                payment_amount_microdollars=event.payment_amount_micro,
                currency=event.currency,
            )
            if not inserted:
                raise RuntimeError("payment fact insert lost its dedup guard in-transaction")
            # Same convention as the Spanner writer and the typed credit path:
            # the fact id carries a marker naming the evidence that credited it.
            self.store._insert_entity_once_tx(
                conn,
                "stripe_event",
                event.event_id,
                {
                    **credited_fact_marker_body(event.recorded_at, credited_by),
                    "workspace_id": event.workspace_id,
                },
            )
            conn.execute(
                "UPDATE tr_trust_event SET provider_ordering_watermark=%s "
                "WHERE workspace_id=%s AND event_id=%s AND kind='payment'",
                (
                    event.provider_ordering_watermark,
                    event.workspace_id,
                    event.event_id,
                ),
            )
            from trusted_router.provider_trust_postgres import drain_provider_inbox_tx

            drain_provider_inbox_tx(self.store, conn, event.provider, event.original_payment_ref)
            return "inserted"

        return str(self.store._run_transaction(write))

    def write_adverse_fact(self, event: AdverseTrustEvent) -> str:
        return str(self.store.record_adverse_trust_event(event).outcome)

    def list_provider_events(self, provider: str) -> tuple[TrustEvent, ...]:
        def read(conn: Any) -> tuple[TrustEvent, ...]:
            rows = conn.execute(
                "SELECT " + ", ".join(TRUST_EVENT_COLUMNS) + " FROM tr_trust_event "  # noqa: S608 - fixed columns.
                "WHERE provider=%s ORDER BY occurred_at, event_id",
                (provider,),
            ).fetchall()
            return tuple(_event_from_row(row) for row in rows)

        return self.store._run_transaction(read)

    def list_outstanding(self, provider: str) -> tuple[OutstandingAdverse, ...]:
        return _outstanding(self.list_provider_events(provider))

    def replicate_workspace_watermark(
        self,
        workspace_id: str,
        qualifying_providers: frozenset[str],
        *,
        environment: str = "production",
    ) -> datetime | None:
        def write(conn: Any) -> datetime | None:
            provider_rows = conn.execute(
                "SELECT DISTINCT provider FROM tr_trust_event "
                "WHERE workspace_id=%s AND kind='payment'",
                (workspace_id,),
            ).fetchall()
            providers = {str(row[0]) for row in provider_rows} & qualifying_providers
            watermarks: list[datetime] = []
            for provider in sorted(providers):
                rows = conn.execute(
                    "SELECT closed_through FROM tr_trust_backfill "
                    "WHERE provider=%s AND completed_at IS NOT NULL "
                    "AND unmatched_count=0 AND semantic_mismatch_count=0 "
                    "AND environment=%s AND source=%s AND source_version=%s",
                    (
                        provider,
                        environment,
                        STRIPE_TRUST_SOURCE,
                        STRIPE_TRUST_SOURCE_VERSION,
                    ),
                ).fetchall()
                if len(rows) != 1:
                    watermarks = []
                    break
                watermarks.append(rows[0][0])
            reconciled = min(watermarks) if watermarks and providers else None
            shard_rows = conn.execute(
                "SELECT shard, trust_reconciled_through FROM tr_credit_balance "
                "WHERE workspace_id=%s ORDER BY shard",
                (workspace_id,),
            ).fetchall()
            # Same rule as Spanner: the value moves only when a backfill advances.
            if shard_rows and all(same_instant(row[1], reconciled) for row in shard_rows):
                return reconciled
            updated = conn.execute(
                "UPDATE tr_credit_balance SET trust_reconciled_through=%s "
                "WHERE workspace_id=%s",
                (reconciled, workspace_id),
            )
            if updated.rowcount != len(shard_rows):
                raise RuntimeError("trust watermark replication missed an active shard")
            return reconciled

        return self.store._run_transaction(write)


def trust_reconciliation_repository(store: Any) -> TrustReconciliationRepository:
    target = getattr(store, "_backend", store)
    if hasattr(target, "_database") and hasattr(target, "_param_types"):
        return SpannerTrustReconciliationRepository(target)
    if hasattr(target, "_run_transaction"):
        return PostgresTrustReconciliationRepository(target)
    raise TypeError(f"unsupported trust reconciliation store: {type(target).__name__}")


def tier_job_replicates_watermark(store: Any) -> bool:
    """False only for lightweight test stores without the backfill table."""

    target = getattr(store, "_backend", store)
    database = getattr(target, "_database", None)
    fake_tables = getattr(database, "typed", None)
    return not (isinstance(fake_tables, dict) and "tr_trust_backfill" not in fake_tables)


def replicate_tier_job_watermark(
    store: Any,
    workspace_id: str,
    qualifying_providers: frozenset[str],
    *,
    environment: str,
    observe: Callable[[str, str], None] | None = None,
) -> tuple[bool, datetime | None]:
    """Replicate when supported, while preserving lightweight tier-job fakes.

    ``observe`` reaches the Spanner repository, which reports a write that
    changed a stored watermark (the tier job's shadow comparison).
    """

    replicate = getattr(store, "replicate_workspace_trust_reconciled_through", None)
    if callable(replicate):
        return True, replicate(
            workspace_id,
            qualifying_providers,
            environment=environment,
        )
    if not tier_job_replicates_watermark(store):
        return False, None
    try:
        repository = trust_reconciliation_repository(store)
    except TypeError:
        return False, None
    if isinstance(repository, SpannerTrustReconciliationRepository):
        return True, repository.replicate_workspace_watermark(
            workspace_id, qualifying_providers, environment=environment, observe=observe
        )
    return True, repository.replicate_workspace_watermark(
        workspace_id,
        qualifying_providers,
        environment=environment,
    )
