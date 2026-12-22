"""Exercise emitted SQL variants using production builders and parameter maps."""
from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import product
from types import SimpleNamespace
from typing import Any, cast, get_type_hints

from google.cloud.spanner_v1 import param_types as pt
from google.rpc.status_pb2 import Status

from trusted_router import storage_gcp_counter_dml as counters
from trusted_router.spend_windows import window_floors
from trusted_router.storage_gcp_analytics_outbox import SpannerAnalyticsOutbox
from trusted_router.storage_gcp_batch_dml import DmlStatement
from trusted_router.storage_gcp_generation_records import generation_insert_statement
from trusted_router.storage_gcp_operational_analytics_outbox import (
    SpannerOperationalAnalyticsOutbox,
)
from trusted_router.storage_gcp_request_records import (
    _SETTLED_PAYLOAD_SQL,
    _settled_payload_sql,
    gateway_authorization_insert_statement,
    gateway_authorization_retention_clear_statement,
    gateway_authorization_settled_statement,
    gateway_authorization_zero_reap_mark_statement,
    gateway_authorization_zero_reap_settle_statement,
)
from trusted_router.storage_gcp_settle_outbox import (
    _DONE_ROW_SQL,
    SpannerSettleOutbox,
    done_retention_statements,
    resolved_intent_statements,
    speculative_done_statements,
)
from trusted_router.storage_gcp_strict_budget import reserve_strict_key
from trusted_router.storage_models import (
    GatewayAuthorization,
    Generation,
    ProviderBenchmarkSample,
    SettleOutboxRow,
)
from trusted_router.types import UsageType

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass
class SQLCase:
    name: str
    statements: list[DmlStatement]
    batch: bool = False
    seed: list[DmlStatement] | None = None
    expected_counts: list[int] | None = None
    expected_rows: list[list[Any]] | None = None


class Capture:
    """Only records emitted SQL; does not interpret or accept any SQL dialect."""
    def __init__(self):
        self.statements = []

    def execute_update(self, sql, *, params=None, param_types=None):
        self.statements.append((sql, params or {}, param_types or {}))
        return 0  # also collect the release_key rollover fallback

    def batch_update(self, statements):
        self.statements.extend(statements)
        return Status(), [1] * len(statements)

    def execute_sql(self, sql, *, params=None, param_types=None):
        self.statements.append((sql, params or {}, param_types or {}))
        return []


def builder_cases() -> list[SQLCase]:
    cases = []
    from trusted_router.async_settle_shadow_evidence import CONTROL, COUNTER, SAMPLE
    from trusted_router.storage_gcp_async_settle_shadow import (
        day_statement,
        finalization_statement,
        point_statement,
    )
    cases.extend([
        SQLCase("shadow-finalization", [finalization_statement("shadow-auth")]),
        *[SQLCase("shadow-day-" + kind, [day_statement(kind, "2026-10-06")]) for kind in (SAMPLE, COUNTER, CONTROL)],
        *[SQLCase("shadow-point-" + kind, [point_statement(kind, "2026-10-06/key")]) for kind in (SAMPLE, COUNTER, CONTROL)],
    ])
    from trusted_router.storage_gcp_async_admission import admission_statement
    cases.append(SQLCase("async_admission", [admission_statement("admission-ws")]))
    from trusted_router.storage_gcp_async_admission import (
        control_statement,
        grace_statement,
        leased_wait_statement,
        unresolved_statement,
    )
    from trusted_router.storage_gcp_settle_outbox import shard_due_statement
    # In the range, only the non-async pending row the drain has neither attempted
    # nor parked is in its grace; an async, an attempted, a dead and a parked row are not.
    grace_seed = [(
        "INSERT INTO tr_settle_outbox (authorization_id, intent_kind, settle_origin, actual_cost_micro, "
        "status, attempts, async_version, last_error, created_at, next_attempt_at) "
        "VALUES (@id, 'settle', 'repair', 1, @status, @attempts, @version, @note, @created, @due)",
        {"id": f"grace-health-{i}", "status": status, "attempts": attempts, "version": version, "note": note,
         "created": NOW + timedelta(seconds=i), "due": NOW + timedelta(seconds=60 + i)},
        {"id": pt.STRING, "status": pt.STRING, "attempts": pt.INT64, "version": pt.INT64, "note": pt.STRING,
         "created": pt.TIMESTAMP, "due": pt.TIMESTAMP},
    ) for i, (version, attempts, status, note) in enumerate(
        ((None, 0, "pending", None), (1, 0, "pending", None), (None, 1, "pending", None),
         (None, 0, "dead", None), (None, 0, "pending", "typed store unavailable")))]
    # In the range, only the pending row parked with the drain's note for an undecided
    # leased intent waits on the fast path; an unparked, an otherwise parked and a dead row do not.
    wait_seed = [(
        "INSERT INTO tr_settle_outbox (authorization_id, intent_kind, settle_origin, actual_cost_micro, "
        "status, attempts, async_version, last_error, created_at, next_attempt_at) "
        "VALUES (@id, 'settle', 'repair', 1, @status, 0, 1, @note, @created, @due)",
        {"id": f"leased-wait-health-{i}", "status": status, "note": note,
         "created": NOW + timedelta(seconds=i), "due": NOW + timedelta(seconds=300 + i)},
        {"id": pt.STRING, "status": pt.STRING, "note": pt.STRING, "created": pt.TIMESTAMP, "due": pt.TIMESTAMP},
    ) for i, (status, note) in enumerate(
        (("pending", "fast path undecided"), ("pending", None), ("pending", "typed store unavailable"),
         ("dead", "fast path undecided")))]
    cases.extend([
        SQLCase("drain-health-leased-wait", [leased_wait_statement("2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z")],
                seed=wait_seed, expected_rows=[[NOW + timedelta(seconds=300), NOW]]),
    ])
    cases.extend([
        SQLCase("drain-health-point", [control_statement("fleet-v1")]),
        SQLCase("drain-health-cadence-point", [control_statement("health-publish-v1")]),
        SQLCase("drain-health-unresolved", [unresolved_statement()]),
        SQLCase("drain-health-grace", [grace_statement("2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z")],
                seed=grace_seed, expected_rows=[[NOW, NOW + timedelta(seconds=60)]]),
        SQLCase("drain-shard-due", [shard_due_statement(pt, 0, NOW.isoformat().replace("+00:00", "Z"))]),
        SQLCase("drain-shard-due-async-only", [shard_due_statement(pt, 0, NOW.isoformat().replace("+00:00", "Z"), async_only=True)]),
    ])
    # Exercise generated-column membership for inline done inserts and for
    # pending rows resolved to done/dead, without changing production INSERTs.
    for transitioned in (False, True):
        seed = []
        for i, status in enumerate(("done", "pending", "dead")):
            seed.append((
                "INSERT INTO tr_settle_outbox "
                "(authorization_id, intent_kind, settle_origin, actual_cost_micro, status, created_at) "
                "VALUES (@id, 'settle', 'repair', @micro, @status, @created)",
                {"id": f"sparse-health-{i}", "micro": i + 1,
                 "status": "pending" if transitioned else status, "created": NOW + timedelta(seconds=i)},
                {"id": pt.STRING, "micro": pt.INT64, "status": pt.STRING, "created": pt.TIMESTAMP},
            ))
            if transitioned:
                seed.append(("UPDATE tr_settle_outbox SET status=@status WHERE authorization_id=@id "
                             "AND intent_kind='settle'", {"id": f"sparse-health-{i}", "status": status},
                             {"id": pt.STRING, "status": pt.STRING}))
        cases.append(SQLCase(f"drain-health-sparse-{transitioned}", [unresolved_statement()], seed=seed,
                             expected_rows=[[NOW + timedelta(seconds=1), 2, "pending"],
                                            [NOW + timedelta(seconds=2), 3, "dead"]]))
    # The DDL column is ARRAY<STRING(32)>, not serialized JSON. Edge strings
    # below are individual causes, so even ['[]'] and [''] are paused.
    from trusted_router.trust_eligibility import billing_paused_row

    for index, causes in enumerate([None, [], [''], ['[]'], ['["x"]'], [' '], ['[ ]'], ['x'], ['x', 'y']]):
        for armed in (False, True):
            seed = (
                "INSERT INTO tr_credit_balance "
                "(workspace_id, shard, total_credits, total_usage, reserved, billing_pause_causes) "
                "VALUES (@ws, 0, 1000, 0, 0, @causes)",
                {"ws": "hold-time-ws", "causes": causes},
                {"ws": pt.STRING, "causes": pt.Array(pt.STRING)},
            )
            statement = counters.reserve_credit_statement(
                pt, "hold-time-ws", 100, check_pause=armed,
            )
            cases.append(SQLCase(
                f"authorize_hold_time_pause/{index}/{armed}", [statement], batch=True,
                seed=[seed], expected_counts=[int(not armed or not billing_paused_row([causes, None]))],
            ))
    authorization = GatewayAuthorization(
        id="acceptance-auth", workspace_id="acceptance-ws", key_hash="acceptance-key",
        model_id="acceptance-model", provider="acceptance-provider", usage_type=UsageType.CREDITS,
        estimated_microdollars=1, credit_reservation_id="acceptance-reservation",
        finalization_outcome="settled", finalized_cost_microdollars=1,
    )
    generation = Generation(
        id="acceptance-generation", request_id="acceptance-request", workspace_id="acceptance-ws",
        key_hash="acceptance-key", model="acceptance-model", provider_name="acceptance-provider",
        app="acceptance", tokens_prompt=1, tokens_completion=1, total_cost_microdollars=1,
        usage_type=UsageType.CREDITS, speed_tokens_per_second=1.0, finish_reason="stop",
        status="success", streamed=False, created_at=NOW.isoformat().replace("+00:00", "Z"),
    )
    outbox = SpannerOperationalAnalyticsOutbox(None, pt)
    insert_auth = gateway_authorization_insert_statement(pt, authorization, created_at=NOW)
    insert_auth_leased = gateway_authorization_insert_statement(
        pt, authorization, created_at=NOW, lease_id="acceptance-lease-01234",
    )
    insert_reservation = counters.reservation_insert_statement(
        pt, reservation_id="acceptance-reservation", workspace_id="acceptance-ws",
        key_hash="acceptance-key", ws_shard=0, credit_shard=0, key_shard=0,
        credit_reserved_micro=1, key_reserved_micro=1, hold_usage_type="credits",
        authorization_id="acceptance-auth", idempotency_scope="acceptance-scope",
        idempotency_fingerprint="acceptance-fingerprint", expires_at=NOW,
    )
    entity = counters.entity_insert_statement(pt, "acceptance", "acceptance", "{}")
    reserve_key = counters.reserve_key_statement(pt, "acceptance-key", 1, is_byok=False, shard=0)
    gen = generation_insert_statement(pt, generation, terminal_at=NOW)
    activity = outbox.activity_insert_statement(generation)
    for name, statement in (("authorization", insert_auth),
                            ("authorization-leased", insert_auth_leased),
                            ("reservation", insert_reservation), ("entity", entity),
                            ("reserve-key", reserve_key), ("generation", gen), ("activity", activity)):
        cases.append(SQLCase(name, [statement]))
    # The common speculative authorize shapes, including fallback ownership.
    cases.append(SQLCase("authorize-batch", [reserve_key, insert_reservation, insert_auth], batch=True))
    cases.append(SQLCase("authorize-leased-batch", [insert_reservation, insert_auth_leased], batch=True))
    cases.append(SQLCase("authorize-legacy-batch", [reserve_key, insert_reservation, entity], batch=True))
    cases.append(SQLCase("authorize-sequential-batch", [insert_reservation, insert_auth], batch=True))
    cases.append(SQLCase("authorize-sequential-legacy-batch", [insert_reservation, entity], batch=True))
    assert _settled_payload_sql() == _SETTLED_PAYLOAD_SQL
    settled = gateway_authorization_settled_statement(pt, authorization)
    cases.append(SQLCase("settle-metadata-batch", [settled, gen, activity], batch=True, seed=[insert_auth]))
    zero_reap_auth = replace(
        authorization,
        settled=True,
        finalization_outcome="refunded",
        finalized_cost_microdollars=0,
        finalized_generation_id=generation.id,
        gateway_request_id="rlog_00112233445566778899aabbccddeeff",
    )
    zero_reap_update = gateway_authorization_zero_reap_settle_statement(pt, zero_reap_auth)
    seed_zero_reap_mark = (
        "UPDATE tr_gateway_authorization SET settled=true, finalization_outcome='refunded', "
        "finalized_cost_microdollars=0, zero_reap_at=@zero_reap_at "
        "WHERE authorization_id=@authorization_id",
        {"authorization_id": authorization.id, "zero_reap_at": NOW},
        {"authorization_id": pt.STRING, "zero_reap_at": pt.TIMESTAMP},
    )
    zero_reap_mark = gateway_authorization_zero_reap_mark_statement(pt, authorization.id)
    cases.append(SQLCase(
        "zero-reap-mark-settled",
        [zero_reap_mark],
        seed=[insert_auth, settled],
        expected_counts=[1],
    ))
    cases.append(SQLCase(
        "zero-reap-mark-unsettled",
        [zero_reap_mark],
        seed=[insert_auth],
        expected_counts=[0],
    ))
    cases.append(SQLCase(
        "zero-reap-settle-marked",
        [zero_reap_update],
        seed=[insert_auth, seed_zero_reap_mark],
        expected_counts=[1],
    ))
    cases.append(SQLCase(
        "zero-reap-settle-unmarked",
        [zero_reap_update],
        seed=[insert_auth, settled],
        expected_counts=[0],
    ))
    cases.append(SQLCase(
        "zero-reap-settle-already-has-generation",
        [zero_reap_update],
        seed=[insert_auth, seed_zero_reap_mark, zero_reap_update],
        expected_counts=[0],
    ))
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_gcp_generations import SpannerGenerations

    benchmark_outbox = SpannerAnalyticsOutbox(None, pt)
    zero_reap_store = SpannerStore.__new__(SpannerStore)
    zero_reap_store._param_types = pt
    zero_reap_store.generation_store = SpannerGenerations(
        cast(Any, None),
        param_types=pt,
        generation_records_enabled=True,
        add_usage_to_key=lambda *_args, **_kwargs: None,
        analytics_outbox=benchmark_outbox,
        operational_analytics_outbox=outbox,
    )
    zero_reap_generation = SpannerStore._zero_reap_generation(authorization.id, generation)
    # The three inserts target standalone tables with no parent or foreign key.
    cases.append(SQLCase(
        "zero-reap-settle-records",
        zero_reap_store._zero_reap_settle_record_statements(
            zero_reap_generation,
            terminal_at=NOW,
            activity_outbox=outbox,
            benchmark_outbox=benchmark_outbox,
        ),
        batch=True,
        expected_counts=[1, 1, 1],
    ))
    # Materialize all six preserved-heartbeat null/non-null combinations. These
    # are DATA variants of one SQL shape, not 64 hand-written SQL alternatives.
    from trusted_router.storage_gcp_request_records import _AUTHORIZATION_HEARTBEAT_FIELDS

    heartbeat_values: dict[str, Any] = {
        "started_at": NOW.isoformat().replace("+00:00", "Z"), "heartbeat_seq": 1, "heartbeat_at": NOW.isoformat().replace("+00:00", "Z"),
        "heartbeat_hash": "hash", "selected_endpoint_id": "endpoint", "delivered_usage": json.dumps({"tokens": 1}, sort_keys=True, separators=(",", ":")),
    }
    annotations = get_type_hints(GatewayAuthorization)
    assert heartbeat_values.keys() == set(_AUTHORIZATION_HEARTBEAT_FIELDS)
    for field, value in heartbeat_values.items():
        assert isinstance(value, annotations[field]), (field, value, annotations[field])
    for bits in product((False, True), repeat=len(_AUTHORIZATION_HEARTBEAT_FIELDS)):
        fields = {field: heartbeat_values[field] if bit else None for field, bit in zip(_AUTHORIZATION_HEARTBEAT_FIELDS, bits, strict=True)}
        seed = gateway_authorization_insert_statement(pt, replace(authorization, **fields), created_at=NOW)
        cases.append(SQLCase("settled-heartbeat-" + "".join(str(int(bit)) for bit in bits), [settled], seed=[seed], expected_counts=[1]))
    for guarded, expired, deferred, async_fence in product((False, True), repeat=4):
        claim = counters.claim_reservation_statement(
            pt, "acceptance-reservation", actual_micro=1, settled_usage_type="credits",
            terminal_at=NOW, outbox_available=guarded, expires_before=NOW if expired else None,
            defer_retention=deferred, async_fence=async_fence,
        )
        cases.append(SQLCase(f"claim-{guarded}-{expired}-{deferred}-{async_fence}", [claim]))
    clear = [gateway_authorization_retention_clear_statement(pt, "acceptance-auth"),
             counters.reservation_retention_clear_statement(pt, "acceptance-reservation")]
    cases.append(SQLCase("enqueue-retention-clear-batch", clear, batch=True))
    for reservation_id in (None, "acceptance-reservation"):
        statements = done_retention_statements(pt, authorization_id="acceptance-auth", intent_kind="settle",
                                              reservation_id=reservation_id, now=NOW.isoformat().replace("+00:00", "Z"))
        cases.append(SQLCase(f"done-retention-{reservation_id}", statements, batch=True))
    cases.append(SQLCase("speculative-done-batch", speculative_done_statements(
        pt, authorization_id="acceptance-auth", intent_kind="settle", reservation_id="acceptance-reservation",
    ), batch=True))
    for hold, actual, reserved, debt in ((100, 70, 100, 0), (100, 70, 99, 0),
                                         (100, 70, 100, 50), (100, 100, 100, 50),
                                         (100, 130, 100, 50)):
        credit = counters.release_credit_no_debt_statement(
            pt, "acceptance-workspace", hold, actual, shard=0,
        )
        seed_credit = (
            "INSERT INTO tr_credit_balance (workspace_id, shard, total_credits, reserved) "
            "VALUES (@ws, 0, 1000, @reserved)",
            {"ws": "acceptance-workspace", "reserved": reserved},
            {"ws": pt.STRING, "reserved": pt.INT64},
        )
        seed_debt = (
            "INSERT INTO tr_trust_event (workspace_id, event_id, kind, provider, "
            "occurred_at, recorded_at, unrecovered_micro) "
            "VALUES (@ws, 'acceptance-debt', 'payment', 'stripe', @now, @now, @debt)",
            {"ws": "acceptance-workspace", "now": NOW, "debt": debt},
            {"ws": pt.STRING, "now": pt.TIMESTAMP, "debt": pt.INT64},
        )
        cases.append(SQLCase(
            f"c1-credit-{hold}-{actual}-{reserved}-{debt}", [credit],
            seed=[seed_credit, seed_debt],
            expected_counts=[int(reserved >= hold and (hold <= actual or debt == 0))],
        ))
        # The folded batch's pair: the lock statement, then the release it
        # locks for. The lock statement matches wherever the release's row
        # predicates do, whatever the workspace's recovery debt; the release
        # after it matches exactly as it does alone.
        lock = counters.lock_credit_release_statement(pt, "acceptance-workspace", hold, shard=0)
        cases.append(SQLCase(
            f"c1-credit-locked-{hold}-{actual}-{reserved}-{debt}", [lock, credit],
            seed=[seed_credit, seed_debt],
            expected_counts=[
                int(reserved >= hold),
                int(reserved >= hold and (hold <= actual or debt == 0)),
            ],
        ))
    for marked in (False, True):
        # A row marked in debt is not the folded batch's to release, and the
        # lock statement does not match it either.
        cases.append(SQLCase(
            f"c1-credit-lock-marked-{marked}",
            [counters.lock_credit_release_statement(pt, "acceptance-workspace", 100, shard=0)],
            seed=[(
                "INSERT INTO tr_credit_balance (workspace_id, shard, total_credits, reserved, in_debt) "
                "VALUES (@ws, 0, 1000, 100, @marked)",
                {"ws": "acceptance-workspace", "marked": marked},
                {"ws": pt.STRING, "marked": pt.BOOL},
            )],
            expected_counts=[int(not marked)],
        ))
    for byok in (False, True):
        capture = Capture()
        counters.release_key(capture, pt, "acceptance-key", 1, 1, book_to_byok=byok,
                             window_floors=window_floors(NOW))
        for index, statement in enumerate(capture.statements):
            cases.append(SQLCase(f"release-key-{byok}-{index}", [statement]))
    # The Pool key hold's point lock: it matches the one row it names, and
    # nothing for a shard the key does not have.
    seed_key_row = (
        "INSERT INTO tr_key_limit (key_hash, shard, usage, byok_usage, reserved, include_byok) "
        "VALUES (@kh, 0, 0, 0, 0, FALSE)",
        {"kh": "acceptance-key"}, {"kh": pt.STRING},
    )
    for shard in (0, 1):
        cases.append(SQLCase(
            f"pool-key-lock-{shard}", [counters.lock_key_row_statement(pt, "acceptance-key", shard)],
            seed=[seed_key_row], expected_counts=[int(shard == 0)],
        ))
    # A Pool refund's limit share: it changes a row that has a share, and
    # matches nothing on a row without one (a strict key's first limit).
    for share in (None, 100):
        cases.append(SQLCase(
            f"pool-key-share-{share}", [counters.pool_key_share_statement(pt, "acceptance-key", 0, 300)],
            seed=[(
                "INSERT INTO tr_key_limit (key_hash, shard, usage, byok_usage, reserved, include_byok, limit_micro) "
                "VALUES (@kh, 0, 0, 0, 0, FALSE, @share)",
                {"kh": "acceptance-key", "share": share}, {"kh": pt.STRING, "share": pt.INT64},
            )],
            expected_counts=[int(share is not None)],
        ))
    for enforce in (False, True):
        capture = Capture()
        reserve_strict_key(capture, pt, "acceptance-key", 1, is_byok=False, enforce_windows=enforce)
        for index, statement in enumerate(capture.statements):
            cases.append(SQLCase(f"strict-key-{enforce}-{index}", [statement]))
    for claim_hold, done_outbox, include_generation, include_activity in product((False, True), repeat=4):
        writes = []
        if claim_hold:
            writes.append(counters.claim_reservation_statement(
                pt, "acceptance-reservation", actual_micro=1, settled_usage_type="credits", terminal_at=NOW,
                defer_retention=True,
            ))
        writes.append(settled)
        if done_outbox:
            writes.extend(speculative_done_statements(
                pt, authorization_id="acceptance-auth", intent_kind="settle", reservation_id="acceptance-reservation",
            ))
        if include_generation:
            writes.append(gen)
        if include_activity:
            writes.append(activity)
        writes.extend([
            counters.lock_credit_release_statement(pt, "acceptance-workspace", 100, shard=0),
            counters.release_credit_no_debt_statement(pt, "acceptance-workspace", 100, 70, shard=0),
            counters.release_key_statement(pt, "acceptance-key", 100, 70, book_to_byok=False,
                                           window_floors=window_floors(NOW), shard=0),
        ])
        cases.append(SQLCase(f"settle-batch-{claim_hold}-{done_outbox}-{include_generation}-{include_activity}", writes, batch=True, seed=[insert_auth, insert_reservation]))
    # The one-commit settle: claim, settled authorization, the intent INSERTed
    # already resolved with the enqueue's retention clears, the done-mark's
    # retention resolution, request records, activity and benchmark intents.
    benchmark = SpannerAnalyticsOutbox(None, pt).enqueue_statement(
        ProviderBenchmarkSample.from_generation(generation)
    )
    for intent_kind, refill in (("settle", False), ("settle", True), ("refund", False)):
        intent = SettleOutboxRow(
            authorization_id="acceptance-auth", intent_kind=intent_kind, settle_origin="typed",
            actual_cost_micro=1, reservation_id="acceptance-reservation",
            selected_endpoint_id="acceptance-endpoint", model_id="acceptance-model",
            selected_usage_type="Credits", settle_body="{}",
            auto_refill_workspace_id="acceptance-ws" if refill else None,
        )
        writes = [
            counters.claim_reservation_statement(
                pt, "acceptance-reservation", actual_micro=1, settled_usage_type="credits",
                terminal_at=NOW, defer_retention=True,
            ),
            settled,
            *resolved_intent_statements(pt, intent, initial_delay_seconds=60),
        ]
        if intent_kind == "settle":
            writes.extend([gen, activity])
        writes.append(benchmark)
        # Counts: claim, settled, INSERT; nothing to clear on fresh rows; then
        # both records arm (no sibling intent); then the request-record INSERTs.
        cases.append(SQLCase(
            f"one-commit-{intent_kind}-{refill}", writes, batch=True,
            seed=[insert_auth, insert_reservation],
            expected_counts=[1, 1, 1, 0, 0, 1, 1, *([1, 1] if intent_kind == "settle" else []), 1],
        ))
    for has_reservation, refill in product((False, True), repeat=2):
        capture = Capture()
        database = SimpleNamespace(run_in_transaction=lambda fn, capture=capture, **_kw: fn(capture))
        row = SettleOutboxRow(
            authorization_id="acceptance-auth", intent_kind="settle", settle_origin="typed",
            actual_cost_micro=1, reservation_id="acceptance-reservation" if has_reservation else None,
            auto_refill_workspace_id="acceptance-ws" if refill else None,
        )
        SpannerSettleOutbox(database, pt).enqueue(row)
        cases.append(SQLCase(f"outbox-enqueue-batch-{has_reservation}-{refill}", capture.statements, batch=True))
        if has_reservation and not refill:
            params = {"aid": "acceptance-auth", "kind": "settle", "lease_owner": None,
                      "status": "done", "now": NOW.isoformat().replace("+00:00", "Z")}
            types = {name: pt.TIMESTAMP if name == "now" else pt.STRING for name in params}
            cases.append(SQLCase("guarded-done-returning", [(_DONE_ROW_SQL, params, types)],
                                 seed=[capture.statements[0]], expected_counts=[1]))
    from time import monotonic
    from unittest.mock import patch

    from trusted_router.async_settle_fence import APPLY_PAYLOAD
    from trusted_router.storage_gcp_async_settle import (
        admit_zero_reap_settle,
        async_zero_reap_admission_statement,
    )
    from trusted_router.storage_gcp_async_settle import enqueue as async_enqueue
    from trusted_router.storage_gcp_settle_outbox import intent_insert_statements

    async_row = SettleOutboxRow(
        authorization_id="acceptance-auth", intent_kind="settle", settle_origin="typed",
        actual_cost_micro=1, reservation_id="acceptance-reservation", selected_usage_type="Credits",
        async_version=1, workspace_id="acceptance-ws", snapshot_hash="a"*64, payload_hash="b"*64,
    )
    stamp = NOW.isoformat().replace("+00:00", "Z")
    cases.append(SQLCase("async-base-builder", intent_insert_statements(
        pt, async_row, now=stamp, next_attempt_at=stamp,
    ), batch=True))
    capture = Capture()
    database = SimpleNamespace(run_in_transaction=lambda fn, **_kw: fn(capture))
    with patch("trusted_router.storage_gcp_async_settle._iso_now", return_value=stamp):
        async_enqueue(SpannerSettleOutbox(database, pt), async_row, monotonic()+.5)
    cases.append(SQLCase("async-enqueue-batch", capture.statements, batch=True,
                         seed=[insert_auth, insert_reservation], expected_counts=[1, 0, 0, 1]))
    zr_capture = Capture()
    zr_database = SimpleNamespace(run_in_transaction=lambda fn, **_kw: fn(zr_capture))
    with (
        patch("trusted_router.storage_gcp_async_settle._iso_now", return_value=stamp),
        admit_zero_reap_settle(True),
    ):
        async_enqueue(SpannerSettleOutbox(zr_database, pt), async_row, monotonic()+.5)
    assert zr_capture.statements[-1] == async_zero_reap_admission_statement(pt, async_row)
    seed_closed_res = (
        "UPDATE tr_reservation SET settled=true, actual_micro=0, settled_usage_type='Credits' "
        "WHERE reservation_id=@rid",
        {"rid": "acceptance-reservation"},
        {"rid": pt.STRING},
    )
    cases.append(SQLCase("async-enqueue-memory-zero-reap-open", zr_capture.statements, batch=True,
                         seed=[insert_auth, insert_reservation], expected_counts=[1, 0, 0, 1]))
    cases.append(SQLCase("async-enqueue-memory-zero-reap-marked", zr_capture.statements, batch=True,
                         seed=[insert_auth, insert_reservation, seed_closed_res, seed_zero_reap_mark],
                         expected_counts=[1, 0, 0, 1]))
    cases.append(SQLCase("async-enqueue-memory-zero-reap-unmarked", [zr_capture.statements[-1]],
                         seed=[insert_auth, insert_reservation, seed_closed_res, settled],
                         expected_counts=[0]))
    cases.append(SQLCase("async-enqueue-memory-zero-reap-already-recorded", [zr_capture.statements[-1]],
                         seed=[insert_auth, insert_reservation, seed_closed_res, seed_zero_reap_mark, zero_reap_update],
                         expected_counts=[0]))
    # Access path: reads tr_settle_outbox by primary key (authorization_id, intent_kind)
    # and left-joins tr_gateway_authorization by primary key (authorization_id).
    zr_get_capture = Capture()
    zr_get_db = SimpleNamespace(snapshot=lambda: nullcontext(zr_get_capture))
    SpannerSettleOutbox(zr_get_db, pt).get_with_zero_reap_state("acceptance-auth", "settle")
    outbox_row_values = [
        "acceptance-auth", "settle", "typed", "acceptance-reservation", 1,
        None, None, "Credits", None, "pending", 0, None, NOW, None, None,
        NOW, NOW, None, 1, "acceptance-ws", "a" * 64, "b" * 64,
    ]
    cases.append(SQLCase(
        "outbox-get-with-zero-reap-marked",
        zr_get_capture.statements,
        seed=[insert_auth, capture.statements[0], seed_zero_reap_mark],
        expected_rows=[[*outbox_row_values, True, NOW, None]],
    ))
    cases.append(SQLCase(
        "outbox-get-with-zero-reap-unmarked",
        zr_get_capture.statements,
        seed=[insert_auth, capture.statements[0], settled],
        expected_rows=[[*outbox_row_values, True, None, None]],
    ))
    cases.append(SQLCase(
        "outbox-get-with-zero-reap-no-auth",
        zr_get_capture.statements,
        seed=[capture.statements[0]],
        expected_rows=[[*outbox_row_values, None, None, None]],
    ))
    for binding, actual, expected_count in [
        (None, 1, 0), (("b"*64, "settle"), 1, 1), (("b"*64, "settle"), 2, 0),
        (("c"*64, "settle"), 1, 0), (("c"*64, "refund"), 0, 1),
    ]:
        token = APPLY_PAYLOAD.set(binding)
        try:
            statement = counters.claim_reservation_statement(
                pt, "acceptance-reservation", actual_micro=actual, settled_usage_type="Credits",
                terminal_at=NOW, defer_retention=True, async_fence=True,
            )
        finally:
            APPLY_PAYLOAD.reset(token)
        cases.append(SQLCase(f"async-claim-fence-{binding}-{actual}", [statement],
                             seed=[insert_auth, insert_reservation, capture.statements[0]],
                             expected_counts=[expected_count]))
    for floors in (None, {0: NOW}, {shard: NOW for shard in range(32)}):
        capture = Capture()
        database = SimpleNamespace(snapshot=lambda capture=capture: nullcontext(capture))
        SpannerOperationalAnalyticsOutbox(database, pt).oldest_enqueued_at(floors=floors)
        cases.append(SQLCase(f"oldest-full-shards-{len(floors or {})}", capture.statements))
    from trusted_router.storage_gcp_shadow_observation import (
        read_shadow_health_statement,
        shadow_health_claim_read,
        shadow_health_previous,
        shadow_health_publish_fence,
    )
    cases.extend([
        SQLCase("shadow_health_claim_read", [shadow_health_claim_read()]),
        SQLCase("shadow_health_publish_fence", [shadow_health_publish_fence()]),
        SQLCase("shadow_health_previous", [shadow_health_previous()]),
        SQLCase("read_shadow_health", [read_shadow_health_statement()]),
    ])
    # The switch fixture's statements as the enabler executes them (its own
    # two writes), and the fixture's whole enable and disable, which Go runs.
    from trusted_router import fastpath_enabler

    for label, operations in (("enabler", fastpath_enabler.enabler_operations()),
                              ("fixture", fastpath_enabler.load_switch_operations())):
        for name, op in sorted(operations.items()):
            statements = fastpath_enabler.switch_statements(op, {"workspace": "ws-synthetic-a"}, pt)
            if statements:
                cases.append(SQLCase(f"fastpath-switch-{label}-{name}", statements))
    return cases
