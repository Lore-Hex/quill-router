"""PostgresStore's timestamps when the database session is not in UTC.

psycopg returns a TIMESTAMPTZ value as a datetime in the session's time zone.
When that zone is not UTC, string formatting carries a local offset, and Python
compares, hashes, and subtracts aware datetimes sharing one ZoneInfo by wall
clock (ignoring fold), breaking repeated-hour ordering and DST arithmetic.
These tests pin PostgresStore's contract:
- non-UTC pool connections register client-side UTC TIMESTAMPTZ loaders (text,
  binary, and arrays) without issuing SQL, while UTC sessions keep psycopg's
  default C loaders untouched;
- credit movements, stale trust inbox alerts, trust backfill markers and DST
  tail arithmetic, watermark replication, trust-tier computation, and
  outstanding adverse event ordering all operate on UTC instants across DST
  transitions;
- benchmark readers treat a naive cutoff string as UTC, matching explicit 'Z'.

CI's postgres:17 service runs in UTC, so the shared conformance backend cannot
show a bug that depends on the session's zone. The database tests here open
their own connections in America/Los_Angeles against
TR_CONFORMANCE_POSTGRES_DSN (and skip without it), each in a new, empty schema
dropped when the test finishes. The test of `_timestamp_string` needs no
database server, so it runs everywhere.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import os
from collections.abc import Iterator
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from trusted_router.services import trust_recovery
from trusted_router.storage_models import AdverseTrustEvent, CreditProvenance
from trusted_router.storage_trust_reconciliation import (
    PostgresTrustReconciliationRepository,
)
from trusted_router.trust_reconciliation import (
    STRIPE_TRUST_SOURCE,
    STRIPE_TRUST_SOURCE_VERSION,
    BackfillMarker,
    reconciliation_tail_start,
)
from trusted_router.trust_tiers import compute_trust_tier

from .conftest import _postgres_store, _with_connect_timeout, make_benchmark_sample

pytestmark = pytest.mark.xdist_group("conformance-postgres")

_SESSION_TIME_ZONE = "America/Los_Angeles"


@contextlib.contextmanager
def _session_tz_store(unique: str, *, time_zone: str) -> Iterator[Any]:
    """Open a PostgresStore in an empty schema with the requested session zone."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from trusted_router.storage_postgres import PostgresStore

    shared = _postgres_store()
    schema = f"session_tz_{unique}"
    schema_created = False
    store: Any = None
    try:
        shared._run_transaction(lambda conn: conn.execute(f"CREATE SCHEMA {schema}"))
        schema_created = True
        params = conninfo_to_dict(
            _with_connect_timeout(os.environ["TR_CONFORMANCE_POSTGRES_DSN"])
        )
        existing_options = str(params.get("options") or "")
        params["options"] = (
            f"{existing_options} -c search_path={schema} -c TimeZone={time_zone}"
        ).strip()
        store = PostgresStore(
            make_conninfo(**params),
            postgres_iam_auth=os.environ.get("TR_POSTGRES_IAM_AUTH", ""),
            postgres_iam_region=os.environ.get("TR_POSTGRES_IAM_REGION", ""),
        )
        store.apply_schema()
        with store._pool.connection() as conn:
            zone = conn.execute("SHOW TimeZone").fetchone()
        assert zone is not None and zone[0] == time_zone
        yield store
    finally:
        if store is not None:
            store.close()
        try:
            if schema_created:
                shared._run_transaction(
                    lambda conn: conn.execute(f"DROP SCHEMA {schema} CASCADE")
                )
        finally:
            shared.close()


@pytest.fixture
def pg_store(unique: str) -> Iterator[Any]:
    """A PostgresStore in an empty schema with a non-UTC session time zone."""
    with _session_tz_store(unique, time_zone=_SESSION_TIME_ZONE) as store:
        yield store


# Needs no database server, so it still runs when TR_CONFORMANCE_POSTGRES_DSN is unset.
def test_timestamp_string_normalizes_to_utc_z() -> None:
    from trusted_router.storage_postgres import _timestamp_string

    pacific = dt.datetime(2026, 9, 5, 5, tzinfo=ZoneInfo("America/Los_Angeles"))
    naive = dt.datetime(2026, 9, 5, 12)
    assert _timestamp_string(pacific) == "2026-09-05T12:00:00Z"
    assert _timestamp_string(naive) == "2026-09-05T12:00:00Z"
    assert _timestamp_string("2026-09-05T05:00:00-07:00") == "2026-09-05T12:00:00Z"


def test_driver_returns_utc_timestamptz_across_formats_arrays_and_pool(
    pg_store: Any,
) -> None:
    """Every pool connection decodes TIMESTAMPTZ (text, binary, and arrays) in
    UTC so repeated-hour DST instants remain distinct and ordered."""
    expected_early = dt.datetime(2026, 11, 1, 8, 30, tzinfo=dt.UTC)
    expected_late = dt.datetime(2026, 11, 1, 9, 30, tzinfo=dt.UTC)
    pair_sql = (
        "SELECT '2026-11-01T08:30:00Z'::timestamptz, "
        "'2026-11-01T09:30:00Z'::timestamptz"
    )
    array_sql = (
        "SELECT ARRAY["
        "'2026-11-01T09:30:00Z'::timestamptz, "
        "'2026-11-01T08:30:00Z'::timestamptz"
        "]"
    )

    def assert_pair(early: dt.datetime, late: dt.datetime) -> None:
        assert early.utcoffset() == dt.timedelta(0)
        assert late.utcoffset() == dt.timedelta(0)
        assert early == expected_early
        assert late == expected_late
        assert early != late
        assert len({early, late}) == 2
        assert sorted([late, early]) == [early, late]

    with contextlib.ExitStack() as stack:
        connections = [
            stack.enter_context(pg_store._pool.connection()) for _ in range(4)
        ]
        for conn in connections:
            assert conn.execute("SHOW TimeZone").fetchone() == (_SESSION_TIME_ZONE,)
            for binary in (False, True):
                row = conn.execute(pair_sql, binary=binary).fetchone()
                assert row is not None
                assert_pair(row[0], row[1])
                array_row = conn.execute(array_sql, binary=binary).fetchone()
                assert array_row is not None
                values = array_row[0]
                assert len(values) == 2
                assert_pair(values[1], values[0])


def test_credit_movements_return_utc_timestamps_in_non_utc_session(
    pg_store: Any, unique: str
) -> None:
    """Replayed transfers and movement listings format UTC 'Z' timestamps even
    when the PostgreSQL session time zone is non-UTC."""
    sender_user = pg_store.ensure_user(
        f"tz-sender-{unique}",
        f"tz-sender-{unique}@example.com",
        trial_credit_microdollars=0,
    )
    recipient_user = pg_store.ensure_user(
        f"tz-recipient-{unique}",
        f"tz-recipient-{unique}@example.com",
        trial_credit_microdollars=0,
    )
    sender_workspace = pg_store.create_workspace(
        sender_user.id, f"tz-sender-{unique}", trial_credit_microdollars=0
    )
    recipient_workspace = pg_store.create_workspace(
        recipient_user.id, f"tz-recipient-{unique}", trial_credit_microdollars=0
    )
    assert pg_store.credit_workspace_once(
        sender_workspace.id, 100, f"evt-tz-fund-{unique}"
    )

    when = dt.datetime(2026, 9, 5, 12, tzinfo=dt.UTC)
    transfer_id = f"tz-transfer-{unique}"
    outcome, first = pg_store.transfer_workspace_credits(
        sender_workspace.id,
        recipient_workspace.id,
        60,
        transfer_id,
        daily_cap_microdollars=100,
        now=when,
    )
    replay, repeated = pg_store.transfer_workspace_credits(
        sender_workspace.id,
        recipient_workspace.id,
        60,
        transfer_id,
        daily_cap_microdollars=100,
        now=when,
    )
    assert outcome == "accepted" and first is not None
    assert replay == "duplicate" and repeated is not None
    assert first.created_at == "2026-09-05T12:00:00Z"
    assert repeated.created_at.endswith("Z")
    assert repeated.created_at == first.created_at
    assert repeated == first

    outgoing = pg_store.list_credit_movements(
        sender_workspace.id, kinds=["user_transfer_out"]
    )
    incoming = pg_store.list_credit_movements(
        recipient_workspace.id, kinds=["user_transfer_in"]
    )
    assert len(outgoing) == len(incoming) == 1
    assert outgoing[0].created_at.endswith("Z")
    assert outgoing[0].created_at == first.created_at
    assert incoming[0].created_at.endswith("Z")
    assert incoming[0].created_at == first.created_at


def test_stale_trust_inbox_alerts_with_utc_received_at_in_non_utc_session(
    pg_store: Any, unique: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale trust inbox rows carry the stored UTC instant so operator alerts
    emit UTC regardless of the PostgreSQL session time zone or clock skew."""
    adverse_ref = f"re_tz_{unique}"
    fixed_received_at = dt.datetime(2026, 9, 5, 12, tzinfo=dt.UTC)
    event = AdverseTrustEvent(
        event_id=f"evt_tz_{unique}",
        provider="stripe",
        kind="refund",
        adverse_ref=adverse_ref,
        original_payment_ref=f"pi_tz_{unique}",
        amount_micro=500,
        provider_subtype="refund",
        lifecycle_status="succeeded",
        occurred_at=fixed_received_at,
        provider_ordering_watermark=f"1788609600:evt_tz_{unique}",
        payload="{}",
    )
    assert pg_store.record_adverse_trust_event(event).outcome == "inbox"

    with pg_store._pool.connection() as conn:
        updated = conn.execute(
            "UPDATE tr_trust_inbox SET received_at = %s "
            "WHERE provider = %s AND adverse_ref = %s",
            (fixed_received_at, "stripe", adverse_ref),
        )
        assert updated.rowcount == 1

    rows = pg_store.list_stale_trust_inbox(
        older_than=fixed_received_at + dt.timedelta(minutes=5)
    )
    assert len(rows) == 1
    row = rows[0]
    assert (row.provider, row.adverse_ref) == ("stripe", adverse_ref)
    assert row.received_at == fixed_received_at
    assert row.received_at.utcoffset() == dt.timedelta(0)

    calls: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        trust_recovery,
        "ops_alert",
        lambda message, *, fingerprint, tags: calls.append(
            (message, fingerprint, tags)
        ),
    )
    assert (
        trust_recovery.alert_stale_trust_inbox(
            pg_store, now=fixed_received_at + dt.timedelta(minutes=20)
        )
        == 1
    )
    assert len(calls) == 1
    message = calls[0][0]
    assert message == (
        f"trust.inbox_stale provider=stripe adverse_ref={adverse_ref} "
        "received_at=2026-09-05T12:00:00+00:00"
    )
    assert message.endswith("+00:00")


def test_trust_backfill_marker_round_trip_and_dst_tail_start(
    pg_store: Any, unique: str
) -> None:
    """Saved trust backfill markers load in UTC so JSON serialization and DST
    tail-start arithmetic match UTC."""
    repo = PostgresTrustReconciliationRepository(pg_store)
    marker = BackfillMarker(
        provider="stripe",
        account_id=f"acct_{unique}",
        environment="production",
        source=STRIPE_TRUST_SOURCE,
        source_version=STRIPE_TRUST_SOURCE_VERSION,
        history_start=dt.datetime(2026, 3, 1, 12, tzinfo=dt.UTC),
        closed_through=dt.datetime(2026, 3, 8, 10, 30, tzinfo=dt.UTC),
        consistency_delay_seconds=900,
        unmatched_count=0,
        semantic_mismatch_count=0,
        completed_at=dt.datetime(2026, 3, 8, 11, tzinfo=dt.UTC),
    )
    repo.save_marker(marker)

    loaded = repo.get_marker(
        marker.provider,
        marker.account_id,
        marker.environment,
        marker.source,
        marker.source_version,
    )
    assert loaded is not None
    tail_start = reconciliation_tail_start(
        loaded.closed_through,
        consistency_delay_seconds=900,
        cadence_seconds=900,
    )
    assert tail_start.astimezone(dt.UTC) == dt.datetime(2026, 3, 8, 9, 45, tzinfo=dt.UTC)
    assert tail_start == dt.datetime(2026, 3, 8, 9, 45, tzinfo=dt.UTC)
    assert tail_start.utcoffset() == dt.timedelta(0)
    assert json.dumps(dataclasses.asdict(loaded), default=str, sort_keys=True) == (
        json.dumps(dataclasses.asdict(marker), default=str, sort_keys=True)
    )
    assert loaded.history_start.utcoffset() == dt.timedelta(0)
    assert loaded.closed_through.utcoffset() == dt.timedelta(0)
    assert loaded.completed_at is not None
    assert loaded.completed_at.utcoffset() == dt.timedelta(0)


def test_replicate_workspace_watermark_advances_across_repeated_dst_hour(
    pg_store: Any, unique: str
) -> None:
    """Watermark replication advances shards across the autumn DST repeated
    hour rather than treating 08:30Z and 09:30Z as the same instant."""
    repo = PostgresTrustReconciliationRepository(pg_store)
    before = dt.datetime(2026, 11, 1, 8, 30, tzinfo=dt.UTC)
    after = dt.datetime(2026, 11, 1, 9, 30, tzinfo=dt.UTC)
    marker = BackfillMarker(
        provider="stripe",
        account_id=f"acct_{unique}",
        environment="production",
        source=STRIPE_TRUST_SOURCE,
        source_version=STRIPE_TRUST_SOURCE_VERSION,
        history_start=dt.datetime(2026, 9, 5, 12, tzinfo=dt.UTC),
        closed_through=after,
        consistency_delay_seconds=900,
        unmatched_count=0,
        semantic_mismatch_count=0,
        completed_at=dt.datetime(2026, 11, 2, tzinfo=dt.UTC),
    )
    repo.save_marker(marker)

    owner = pg_store.ensure_user(
        f"tz-wm-{unique}",
        f"tz-wm-{unique}@example.com",
        trial_credit_microdollars=0,
    )
    workspace = pg_store.create_workspace(
        owner.id, f"tz-wm-{unique}", trial_credit_microdollars=0
    )
    assert pg_store.credit_workspace_typed_direct(
        workspace.id,
        100,
        f"evt-tz-wm-{unique}",
        provenance=CreditProvenance(
            "checkout",
            "stripe",
            f"pi_tz_wm_{unique}",
            marker.history_start,
        ),
        payment_amount_microdollars=100,
        currency="usd",
    )
    with pg_store._pool.connection() as conn:
        updated = conn.execute(
            "UPDATE tr_credit_balance SET trust_reconciled_through = %s "
            "WHERE workspace_id = %s",
            (before, workspace.id),
        )
        assert updated.rowcount >= 1

    replicated = repo.replicate_workspace_watermark(
        workspace.id, frozenset({"stripe"})
    )
    with pg_store._pool.connection() as conn:
        rows = conn.execute(
            "SELECT trust_reconciled_through FROM tr_credit_balance "
            "WHERE workspace_id = %s ORDER BY shard",
            (workspace.id,),
        ).fetchall()
    assert rows
    assert all(row[0].astimezone(dt.UTC) == after for row in rows)
    assert all(
        row[0] == after and row[0].utcoffset() == dt.timedelta(0) for row in rows
    )
    assert replicated == after
    assert replicated is not None and replicated.utcoffset() == dt.timedelta(0)


def test_trust_tier_orders_repeated_dst_hour_payments_in_utc(
    pg_store: Any, unique: str
) -> None:
    """Trust tier picks the earlier 08:45Z payment over 09:15Z across the
    autumn DST repeated hour, qualifying the workspace for tier 3."""
    repo = PostgresTrustReconciliationRepository(pg_store)
    owner = pg_store.ensure_user(
        f"tz-tier-{unique}",
        f"tz-tier-{unique}@example.com",
        trial_credit_microdollars=0,
    )
    workspace = pg_store.create_workspace(
        owner.id, f"tz-tier-{unique}", trial_credit_microdollars=0
    )
    for label, occurred_at in (
        ("early", dt.datetime(2026, 11, 1, 8, 45, tzinfo=dt.UTC)),
        ("late", dt.datetime(2026, 11, 1, 9, 15, tzinfo=dt.UTC)),
    ):
        assert pg_store.credit_workspace_typed_direct(
            workspace.id,
            100,
            f"evt-tz-tier-{label}-{unique}",
            provenance=CreditProvenance(
                "checkout",
                "stripe",
                f"pi_tz_tier_{label}_{unique}",
                occurred_at,
            ),
            payment_amount_microdollars=100,
            currency="usd",
        )

    events = repo.list_provider_events("stripe")
    assert len(events) == 2
    decision = compute_trust_tier(
        events,
        owner_identity_status="approved",
        trust_latched_at=None,
        trust_override_tier=None,
        qualifying_providers=frozenset({"stripe"}),
        tier3_min_days=30,
        tier3_min_paid_microdollars=1,
        now=dt.datetime(2026, 12, 1, 9, tzinfo=dt.UTC),
    )
    assert decision.computed_tier == 3
    assert all(event.occurred_at.utcoffset() == dt.timedelta(0) for event in events)


def test_outstanding_adverse_events_order_repeated_dst_hour_in_utc(
    pg_store: Any, unique: str
) -> None:
    """Outstanding adverse events sort by UTC instant across the autumn DST
    repeated hour, returning 08:45Z before 09:15Z."""
    repo = PostgresTrustReconciliationRepository(pg_store)
    owner = pg_store.ensure_user(
        f"tz-out-{unique}",
        f"tz-out-{unique}@example.com",
        trial_credit_microdollars=0,
    )
    workspace = pg_store.create_workspace(
        owner.id, f"tz-out-{unique}", trial_credit_microdollars=0
    )
    early_ref = f"re_early_{unique}"
    late_ref = f"re_late_{unique}"
    for label, ref, occurred_at, watermark in (
        ("early", early_ref, dt.datetime(2026, 11, 1, 8, 45, tzinfo=dt.UTC), "1793522700:early"),
        ("late", late_ref, dt.datetime(2026, 11, 1, 9, 15, tzinfo=dt.UTC), "1793524500:late"),
    ):
        payment_ref = f"pi_tz_out_{label}_{unique}"
        assert pg_store.credit_workspace_typed_direct(
            workspace.id,
            1000,
            f"evt-tz-out-pay-{label}-{unique}",
            provenance=CreditProvenance(
                "checkout",
                "stripe",
                payment_ref,
                dt.datetime(2026, 10, 1, 12, tzinfo=dt.UTC),
            ),
            payment_amount_microdollars=1000,
            currency="usd",
        )
        result = pg_store.record_adverse_trust_event(
            AdverseTrustEvent(
                event_id=f"evt_{ref}",
                provider="stripe",
                kind="refund",
                adverse_ref=ref,
                original_payment_ref=payment_ref,
                amount_micro=100,
                provider_subtype="refund",
                lifecycle_status="pending",
                occurred_at=occurred_at,
                provider_ordering_watermark=watermark,
                payload="{}",
            )
        )
        assert result.outcome == "applied"

    outstanding = repo.list_outstanding("stripe")
    assert [row.adverse_ref for row in outstanding] == [early_ref, late_ref]
    assert all(row.occurred_at.utcoffset() == dt.timedelta(0) for row in outstanding)


@pytest.mark.parametrize(
    ("method", "limit_name"),
    [
        ("provider_balanced_benchmark_samples", "per_provider_limit"),
        ("provider_route_benchmark_samples", "per_route_limit"),
        ("provider_account_refusal_samples", "per_route_limit"),
    ],
)
def test_benchmark_readers_treat_naive_cutoff_as_utc(
    pg_store: Any, unique: str, method: str, limit_name: str
) -> None:
    """A cutoff without an offset means UTC in all three benchmark readers."""
    sample_id = f"bench-tz-{unique}"
    sample = dataclasses.replace(
        make_benchmark_sample(
            sample_id=sample_id,
            provider="acme",
            model="acme/m1",
            status="error",
            created_at="2026-09-05T13:00:00Z",
        ),
        source="synthetic",
        usage_type="Credits",
        error_status=403,
        error_type="provider_error",
    )
    pg_store.record_provider_benchmark(sample)

    reader = getattr(pg_store, method)
    kwargs = {limit_name: 10, "limit": 10}
    utc_ids = [row.id for row in reader(cutoff="2026-09-05T12:00:00Z", **kwargs)]
    naive_ids = [row.id for row in reader(cutoff="2026-09-05T12:00:00", **kwargs)]
    assert utc_ids == [sample_id]
    assert naive_ids == utc_ids
    if method == "provider_balanced_benchmark_samples":
        assert [row.id for row in reader(cutoff=None, **kwargs)] == [sample_id]


def test_utc_session_keeps_default_psycopg_timestamptz_loaders(
    pg_store: Any, unique: str
) -> None:
    """UTC sessions keep psycopg's default TIMESTAMPTZ loaders untouched while
    non-UTC sessions register the UTC loaders."""
    import psycopg

    from trusted_router.storage_postgres import (
        _UtcTimestamptzBinaryLoader,
        _UtcTimestamptzTextLoader,
    )

    oid = psycopg.postgres.types["timestamptz"].oid
    expected_custom = {
        psycopg.pq.Format.TEXT: _UtcTimestamptzTextLoader,
        psycopg.pq.Format.BINARY: _UtcTimestamptzBinaryLoader,
    }
    with _session_tz_store(f"{unique}_utc", time_zone="UTC") as utc_store:
        with (
            utc_store._pool.connection() as utc_conn,
            pg_store._pool.connection() as non_utc_conn,
        ):
            for fmt, custom_loader in expected_custom.items():
                default_loader = psycopg.adapters.get_loader(oid, fmt)
                assert default_loader is not None
                assert utc_conn.adapters.get_loader(oid, fmt) is default_loader
                assert non_utc_conn.adapters.get_loader(oid, fmt) is custom_loader
                assert custom_loader is not default_loader
