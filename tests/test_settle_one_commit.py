"""One-commit settle: the intent, the charge, the done-mark and the benchmark in ONE commit.

The durable settle used to commit three times on the success path (the
settle-outbox enqueue, the finalize with its folded done-mark, and the
post-response benchmark INSERT). The one-commit settle writes the intent row
already resolved inside the finalize commit and batches the benchmark into it.
Any deviation from the happy path rolls that transaction back and runs the
unchanged two-commit flow, so these tests pin four things: the commit count,
state equivalence with the two-commit flow, the fallback, and the
unknown-commit-outcome case.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
import re
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from fastapi import BackgroundTasks
from google.api_core.exceptions import Aborted, AlreadyExists, DeadlineExceeded
from google.api_core.exceptions import DeadlineExceeded as _CommitDeadlineExceeded
from google.cloud.spanner_v1 import param_types
from google.cloud.spanner_v1 import param_types as _sdk_param_types
from google.cloud.spanner_v1.types import (
    ExecuteBatchDmlResponse as _ExecuteBatchDmlResponse,
)
from google.cloud.spanner_v1.types import (
    PartialResultSet as _PartialResultSet,
)
from google.cloud.spanner_v1.types import (
    ResultSet as _ResultSet,
)
from google.cloud.spanner_v1.types import (
    ResultSetStats as _ResultSetStats,
)
from google.rpc.status_pb2 import Status as _RpcStatus
from starlette.requests import Request

from tests.fakes.spanner import (
    FakeSpannerDatabase,
    _FakeBatch,
    _FakeTransaction,
    make_fake_store,
)
from tests.fakes.spanner_order import credit_before_key, record_statements, transaction_statements
from tests.real_time_free import GUARD, FakeClock, freeze_spanner_clock, record_waits
from tests.test_authorize_speculative_batch import configured_sdk  # noqa: F401  (fixture)
from tests.test_settle_speculative_batch import clone, invoke
from tests.test_settle_speculative_batch import state as finalize_state
from tests.test_spanner_batch_dml import NOW, _authorization, _authorize, _database
from tests.test_spanner_batch_dml import NOW as _BATCH_NOW
from tests.test_spanner_batch_dml import _authorization as _batch_authorization
from trusted_router import storage_gcp_authorize, storage_gcp_io
from trusted_router import storage_gcp_authorize as _billing_module
from trusted_router import storage_gcp_io as _io
from trusted_router import storage_gcp_settle_outbox as outbox
from trusted_router.catalog import MODEL_ENDPOINTS, ModelEndpoint
from trusted_router.config import Settings
from trusted_router.post_commit import POST_COMMIT
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest, GatewaySettleRequest
from trusted_router.services import settle_outbox_drain as drain_mod
from trusted_router.services.settle_outbox_apply import ApplyOutcome
from trusted_router.storage import CreditAccount, InMemoryStore, Workspace, configure_store
from trusted_router.storage_gcp_analytics_outbox import SpannerAnalyticsOutbox
from trusted_router.storage_gcp_authorize import OneCommitSettleDeclined, typed_finalize_atomic
from trusted_router.storage_gcp_codec import json_body
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, SpannerSettleOutbox
from trusted_router.storage_models import Generation, ProviderBenchmarkSample, SettleOutboxRow
from trusted_router.types import UsageType

NOW_Z = NOW.isoformat().replace("+00:00", "Z")
MODEL = "anthropic/claude-haiku-4.5"
TOTAL_CREDIT = 50_000_000
KEY_LIMIT = 40_000_000
INTERNAL = Settings(
    environment="test", service_surface="internal", settle_outbox_enabled=True,
    settle_contention_defers_to_drain=True,
)


class _FrozenDateTime(dt.datetime):
    @classmethod
    def now(cls, tz: Any = None) -> dt.datetime:
        return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)


_FROZEN_DT = SimpleNamespace(**{**vars(dt), "datetime": _FrozenDateTime})


def _iso(value: dt.datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@pytest.fixture(autouse=True)
def _freeze_spanner_io(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    return freeze_spanner_clock(monkeypatch, freeze_drain=True)


@pytest.fixture
def frozen_outbox_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbox, "_iso_now", lambda: NOW_Z)


# ── storage level: one commit == the two-commit settle, statement for statement ──


def _one_commit_fixture(
    *, success: bool, refill: bool,
) -> tuple[FakeSpannerDatabase, dict[str, Any], SettleOutboxRow, ProviderBenchmarkSample]:
    db = _database()
    db.now = NOW
    accepted = _authorize(db)
    aid, rid = accepted["authorization_id"], accepted["reservation_id"]
    auth = _authorization(aid, rid)
    generation = None
    if success:
        generation = Generation.from_settle_body(
            authorization=auth, provider_name="provider", model_id="model", usage_type="Credits",
            provider="provider", body={}, input_tokens=5, output_tokens=7,
            actual_cost_microdollars=70,
        )
        generation.id, generation.created_at = "stable-generation", NOW.isoformat()
    auth.record_finalization(
        success=success, actual_microdollars=70 if success else 0,
        selected_usage_type="Credits", generation=generation,
    )
    intent = SettleOutboxRow(
        authorization_id=aid, reservation_id=rid, intent_kind="settle" if success else "refund",
        settle_origin="typed", actual_cost_micro=70 if success else 0,
        selected_endpoint_id="model@provider/prepaid", model_id="model",
        selected_usage_type="Credits", settle_body='{"repair":"frozen inputs"}',
        auto_refill_workspace_id="workspace" if refill else None,
    )
    sample = (
        ProviderBenchmarkSample.from_generation(generation)
        if generation is not None
        else ProviderBenchmarkSample(
            id="bench-refund", model="model", provider="provider", provider_name="provider",
            status="error", usage_type=UsageType.CREDITS, streamed=False,
        )
    )
    options = dict(
        reservation_id=rid, authorization_id=aid, success=success,
        actual_micro=70 if success else 0, settled_usage_type="Credits", now=NOW,
        outbox_available=True, authorization=auth, auth_body_settled=json_body(auth),
        generation=generation, persist_generation_record=True, generation_writes=[],
    )
    return db, options, intent, sample


def _full_state(db: FakeSpannerDatabase) -> Any:
    return finalize_state(db), copy.deepcopy(db.analytics_outbox)


@pytest.mark.usefixtures("frozen_outbox_clock")
@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("sibling", ["absent", "pending", "dead", "done", "release_approved"])
@pytest.mark.parametrize("armed", [False, True])
@pytest.mark.parametrize("refill", [False, True])
def test_one_commit_leaves_exactly_the_two_commit_state(
    success: bool, sibling: str, armed: bool, refill: bool,
) -> None:
    """Every row both flows write is identical: money, claim, authorization,
    intent row (status, attempts, body, due times, refill attachment) and the
    retention clock on all three records, including a deferred clock while a
    sibling intent is outstanding. The two-commit reference is today's code:
    ``enqueue`` then ``typed_finalize_atomic(settle_outbox_done=...)`` then the
    post-response benchmark."""
    initial, options, intent, sample = _one_commit_fixture(success=success, refill=refill)
    aid, rid = options["authorization_id"], options["reservation_id"]
    if armed:
        # Rows only reach here through repair/rolling data; the enqueue's
        # retention clears are what make both flows re-arm from scratch.
        initial.gateway_authorizations[aid]["terminal_at"] = NOW - timedelta(days=1)
        initial.reservations[rid]["terminal_at"] = NOW - timedelta(days=1)
    if sibling != "absent":
        other = "refund" if success else "settle"
        SpannerSettleOutbox(initial, param_types).enqueue(
            SettleOutboxRow(
                authorization_id=aid, reservation_id=rid, intent_kind=other,
                settle_origin="typed", actual_cost_micro=0, settle_body="{}",
            ),
        )
        initial.settle_outbox[(aid, other)]["status"] = sibling
        if armed:
            initial.gateway_authorizations[aid]["terminal_at"] = NOW - timedelta(days=1)
            initial.reservations[rid]["terminal_at"] = NOW - timedelta(days=1)

    two = clone(initial)
    two.analytics_outbox = []
    commits = two.commits
    assert SpannerSettleOutbox(two, param_types).enqueue(intent, initial_delay_seconds=60) == ENQ_INSERTED
    two_result = invoke(two, dict(options, settle_outbox_done=(aid, intent.intent_kind)))
    SpannerAnalyticsOutbox(two, param_types).enqueue(sample)
    assert two.commits - commits == 3

    one = clone(initial)
    one.analytics_outbox = []
    commits = one.commits
    one_result = invoke(one, dict(
        options,
        settle_outbox_intent=intent,
        intent_initial_delay_seconds=60,
        benchmark_statement=SpannerAnalyticsOutbox(one, param_types).enqueue_statement(sample),
    ))
    assert one.commits - commits == 1
    assert one.transaction_tags[-1] == ("tr_settle_one_commit" if success else "tr_refund_one_commit")

    for result in (two_result, one_result):
        result.pop("attempts")
    assert one_result == two_result
    assert one_result["outcome"] == "settled" and one_result["outbox_marked"] is True
    assert _full_state(one) == _full_state(two)
    row = one.settle_outbox[(aid, intent.intent_kind)]
    assert (row["status"], row["attempts"], row["settle_body"], row["next_attempt_at"]) == (
        "done", 1, None, None,
    )
    assert row["terminal_at"] == NOW_Z
    outstanding = sibling in {"pending", "dead"}
    expected_clock = None if outstanding else NOW_Z
    assert one.gateway_authorizations[aid]["terminal_at"] == expected_clock
    assert one.reservations[rid]["terminal_at"] == expected_clock
    assert (row["auto_refill_status"], row["auto_refill_next_attempt_at"]) == (
        ("pending", _iso(NOW + timedelta(seconds=60))) if refill else (None, None)
    )
    assert len(one.analytics_outbox) == 1


@pytest.mark.usefixtures("frozen_outbox_clock")
def test_one_commit_is_one_ordered_dml_transaction_credit_before_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, options, intent, sample = _one_commit_fixture(success=True, refill=True)
    calls = record_statements(monkeypatch)
    batches: list[list[tuple[str, str, dict[str, Any]]]] = []
    original_batch = _FakeTransaction.batch_update

    def batch(tx: Any, statements: Any, **kwargs: Any) -> Any:
        batches.append([
            (sql.split()[0], re.search(r"(?:INTO|UPDATE) (tr_\w+)", sql)[1], dict(params))
            for sql, params, _ in statements
        ])
        return original_batch(tx, statements, **kwargs)

    monkeypatch.setattr(_FakeTransaction, "batch_update", batch)
    invoke(db, dict(
        options, settle_outbox_intent=intent, intent_initial_delay_seconds=60,
        benchmark_statement=SpannerAnalyticsOutbox(db, param_types).enqueue_statement(sample),
    ))
    statements = transaction_statements(calls)
    credit_before_key(statements, key_last=True)
    assert statements[0].startswith("select reservation_id, workspace_id")
    [only] = batches  # one RPC carries every write, the counter releases last
    assert [(verb, table) for verb, table, _ in only] == [
        ("UPDATE", "tr_reservation"),  # first-writer-wins claim
        ("UPDATE", "tr_gateway_authorization"),  # settled=false -> true
        ("INSERT", "tr_settle_outbox"),  # the intent, already resolved
        ("UPDATE", "tr_gateway_authorization"),  # the enqueue's retention clears
        ("UPDATE", "tr_reservation"),
        ("UPDATE", "tr_gateway_authorization"),  # the done-mark's retention arming
        ("UPDATE", "tr_reservation"),
        ("INSERT", "tr_generation"),
        ("INSERT", "tr_operational_analytics_outbox"),
        ("INSERT", "tr_analytics_outbox"),  # PENDING_COMMIT_TIMESTAMP: its only touch
        ("@{LOCK_SCANNED_RANGES=EXCLUSIVE}", "tr_credit_balance"),  # the row's lock, moving nothing
        ("UPDATE", "tr_credit_balance"),  # the hold, with no payment debt to recover
        ("@{LOCK_SCANNED_RANGES=EXCLUSIVE}", "tr_key_limit"),  # current windows
        ("@{LOCK_SCANNED_RANGES=EXCLUSIVE}", "tr_key_limit"),  # a window to roll forward; exactly one matches
    ]
    # The lock statement names the release's row and hold, and nothing else.
    assert only[-4][2] == {name: value for name, value in only[-3][2].items() if name != "actual"}
    assert set(only[-3][2]) == {"hold", "actual", "ws", "shard"}
    inserted = only[2][2]
    assert (inserted["status"], inserted["attempts"], inserted["terminal_at"]) == ("done", 1, NOW_Z)
    assert inserted["settle_body"] is None and inserted["next_attempt_at"] is None


@pytest.mark.parametrize("outbox_available", [False, True])
@pytest.mark.parametrize("defer_retention", [False, True])
def test_only_a_claim_that_arms_retention_pays_for_the_outbox_subquery(
    outbox_available: bool, defer_retention: bool,
) -> None:
    """Before: every finalize claim (all defer retention) evaluated a correlated
    EXISTS over tr_settle_outbox whose result could not change the NULL it
    wrote; in production it was the costliest statement (~6.5 ms CPU, 36% of
    query CPU). After: deferred claims are the plain point UPDATE."""
    from trusted_router.storage_gcp_counter_dml import claim_reservation_statement

    sql, params, _types = claim_reservation_statement(
        param_types, "rid", actual_micro=1, settled_usage_type="Credits", terminal_at=NOW,
        defer_retention=defer_retention, outbox_available=outbox_available,
    )
    assert ("tr_settle_outbox" in sql) == (outbox_available and not defer_retention)
    assert params["terminal_at"] == (None if defer_retention else NOW)
    assert sql.endswith("WHERE reservation_id=@rid AND settled=false")


@pytest.mark.usefixtures("frozen_outbox_clock")
@pytest.mark.parametrize("deviation", ["claimed", "missing", "intent_exists", "typed_absent"])
def test_one_commit_rolls_back_every_deviation_and_commits_nothing(deviation: str) -> None:
    db, options, intent, sample = _one_commit_fixture(success=True, refill=False)
    aid, rid = options["authorization_id"], options["reservation_id"]
    if deviation == "claimed":
        db.reservations[rid]["settled"] = True
    elif deviation == "missing":
        del db.reservations[rid]
    elif deviation == "intent_exists":
        SpannerSettleOutbox(db, param_types).enqueue(intent, initial_delay_seconds=60)
    else:
        del db.gateway_authorizations[aid]
    before, commits = _full_state(db), db.commits
    expected: type[Exception] = AlreadyExists if deviation == "intent_exists" else OneCommitSettleDeclined
    with pytest.raises(expected):
        invoke(db, dict(
            options, settle_outbox_intent=intent,
            benchmark_statement=SpannerAnalyticsOutbox(db, param_types).enqueue_statement(sample),
        ))
    assert _full_state(db) == before
    assert db.commits == commits


@pytest.mark.parametrize(("actual", "reason"), [
    (70, "credit_release_zero"),  # folded into the batch: its guard misses
    (150, "release_row_count"),  # an overrun keeps the release after the batch
])
def test_one_commit_release_row_count_failure_declines_without_writes(
    frozen_outbox_clock: None, actual: int, reason: str,
) -> None:
    db, options, intent, _sample = _one_commit_fixture(success=True, refill=False)
    # A zero-row credit release (the recorded hold no longer covered) must not
    # commit settled=true with nothing booked; it rolls the whole commit back.
    db.typed["tr_credit_balance"][("workspace", 0)]["reserved"] = 0
    before, commits = _full_state(db), db.commits
    with pytest.raises(OneCommitSettleDeclined, match=reason):
        invoke(db, dict(options, settle_outbox_intent=intent, actual_micro=actual))
    assert _full_state(db) == before and db.commits == commits


def _zero_hold_one_commit_fixture(
) -> tuple[FakeSpannerDatabase, dict[str, Any], SettleOutboxRow, ProviderBenchmarkSample]:
    db = _database()
    db.now = NOW
    accepted = storage_gcp_authorize.authorize_atomic(
        db, param_types, workspace_id="workspace", key_hash="key", estimate=0,
        has_credit_candidate=True, reservation_usage_type="Credits",
        idempotency_scope="scope-zero", idempotency_fingerprint="fingerprint-zero",
        expires_at=NOW + timedelta(minutes=5), request_record_write_mode="typed",
        build_authorization=lambda aid, rid: dataclasses.replace(
            _authorization(aid, rid), estimated_microdollars=0,
        ),
    )
    aid, rid = accepted["authorization_id"], accepted["reservation_id"]
    assert db.reservations[rid]["credit_reserved_micro"] == 0
    assert db.reservations[rid]["key_reserved_micro"] == 0
    auth = dataclasses.replace(_authorization(aid, rid), estimated_microdollars=0)
    generation = Generation.from_settle_body(
        authorization=auth, provider_name="provider", model_id="model", usage_type="Credits",
        provider="provider", body={}, input_tokens=5, output_tokens=7,
        actual_cost_microdollars=70,
    )
    generation.id, generation.created_at = "stable-generation-zero", NOW.isoformat()
    auth.record_finalization(
        success=True, actual_microdollars=70,
        selected_usage_type="Credits", generation=generation,
    )
    intent = SettleOutboxRow(
        authorization_id=aid, reservation_id=rid, intent_kind="settle",
        settle_origin="typed", actual_cost_micro=70,
        selected_endpoint_id="model@provider/prepaid", model_id="model",
        selected_usage_type="Credits", settle_body='{"repair":"frozen inputs"}',
    )
    sample = ProviderBenchmarkSample.from_generation(generation)
    options = dict(
        reservation_id=rid, authorization_id=aid, success=True,
        actual_micro=70, settled_usage_type="Credits", now=NOW,
        outbox_available=True, authorization=auth, auth_body_settled=json_body(auth),
        generation=generation, persist_generation_record=True, generation_writes=[],
    )
    return db, options, intent, sample


@pytest.mark.usefixtures("frozen_outbox_clock")
def test_one_commit_zero_credit_hold_books_usage_and_matches_two_commit() -> None:
    initial, options, intent, sample = _zero_hold_one_commit_fixture()
    aid = options["authorization_id"]

    two = clone(initial)
    two.analytics_outbox = []
    commits = two.commits
    assert SpannerSettleOutbox(two, param_types).enqueue(intent, initial_delay_seconds=60) == ENQ_INSERTED
    two_result = invoke(two, dict(options, settle_outbox_done=(aid, "settle")))
    SpannerAnalyticsOutbox(two, param_types).enqueue(sample)
    assert two.commits - commits == 3

    one = clone(initial)
    one.analytics_outbox = []
    commits = one.commits
    one_result = invoke(one, dict(
        options,
        settle_outbox_intent=intent,
        intent_initial_delay_seconds=60,
        benchmark_statement=SpannerAnalyticsOutbox(one, param_types).enqueue_statement(sample),
    ))
    assert one.commits - commits == 1
    assert one.transaction_tags[-1] == "tr_settle_one_commit"
    one_result.pop("attempts")
    two_result.pop("attempts")
    assert one_result == two_result
    assert _full_state(one) == _full_state(two)
    credit = one.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]
    assert (credit["reserved"], credit["total_usage"]) == (0, 70)
    assert one.typed[KEY_LIMIT_TABLE][("key", 0)]["usage"] == 70


@pytest.mark.usefixtures("frozen_outbox_clock")
def test_one_commit_zero_credit_hold_missing_credit_row_declines_without_writes() -> None:
    db, options, intent, _sample = _zero_hold_one_commit_fixture()
    del db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]
    before, commits = _full_state(db), db.commits
    with pytest.raises(OneCommitSettleDeclined, match="release_row_count"):
        invoke(db, dict(options, settle_outbox_intent=intent))
    assert _full_state(db) == before and db.commits == commits


def test_one_commit_rejects_inputs_that_cannot_be_resolved_in_commit() -> None:
    db, options, intent, sample = _one_commit_fixture(success=True, refill=False)
    statement = SpannerAnalyticsOutbox(db, param_types).enqueue_statement(sample)
    with pytest.raises(ValueError, match="one-commit"):
        typed_finalize_atomic(db, param_types, benchmark_statement=statement, **options)
    with pytest.raises(ValueError, match="not both"):
        invoke(db, dict(options, settle_outbox_intent=intent,
                        settle_outbox_done=(intent.authorization_id, "settle")))
    with pytest.raises(ValueError, match="durable activity"):
        # No in-commit activity delivery: a done row would hide pending repair.
        typed_finalize_atomic(db, param_types, settle_outbox_intent=intent, **options)
    for wrong in (
        dict(intent_kind="refund"),
        dict(reservation_id="other"),
        dict(authorization_id="other"),
    ):
        with pytest.raises(ValueError, match="does not describe"):
            invoke(db, dict(options, settle_outbox_intent=dataclasses.replace(intent, **wrong)))


# ── route level: the authorize+settle round trip ──


@pytest.fixture
def fixed_catalog(monkeypatch: pytest.MonkeyPatch) -> str:
    """A fixed prepaid route so hourly catalog changes cannot move the counts."""
    for endpoint_id, endpoint in tuple(MODEL_ENDPOINTS.items()):
        if endpoint.model_id == MODEL:
            monkeypatch.delitem(MODEL_ENDPOINTS, endpoint_id)
    endpoint = ModelEndpoint(
        id=f"{MODEL}@anthropic/prepaid",
        model_id=MODEL,
        provider="anthropic",
        usage_type="Credits",
        upstream_id="claude-haiku-4-5-20251001",
        supported_parameters=("max_tokens",),
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=5_000_000,
    )
    monkeypatch.setitem(MODEL_ENDPOINTS, endpoint.id, endpoint)
    return endpoint.id


@pytest.fixture
def prod_store(fixed_catalog: str) -> Iterator[tuple[Any, FakeSpannerDatabase, Any]]:
    """The production store shape: typed request records, generation records,
    and both analytics outboxes."""
    store, db = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
        analytics_outbox_enabled=True,
    )
    workspace = Workspace(id="ws-one-commit", name="One commit", owner_user_id="user-one-commit")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id, "shard": 0, "total_credits": TOTAL_CREDIT,
        "total_usage": 0, "reserved": 0, "source_updated_at": None, "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id, name="capped", creator_user_id=workspace.owner_user_id,
        limit_microdollars=KEY_LIMIT,
    )
    configure_store(store)
    try:
        yield store, db, key
    finally:
        configure_store(InMemoryStore())


class CommitLog:
    """Every read-write commit the fake applies: transactions and mutation batches."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.commits: list[str | None] = []
        self._tag: list[str | None] = [None]
        original_run = FakeSpannerDatabase.run_in_transaction
        original_commit = FakeSpannerDatabase._try_commit
        original_exit = _FakeBatch.__exit__
        log = self

        def run(db: Any, fn: Any, **kwargs: Any) -> Any:
            log._tag.append(kwargs.get("transaction_tag"))
            try:
                return original_run(db, fn, **kwargs)
            finally:
                log._tag.pop()

        def commit(db: Any, txn: Any) -> bool:
            committed = original_commit(db, txn)
            if committed:
                log.commits.append(log._tag[-1] or "untagged")
            return committed

        def batch_exit(batch: Any, exc_type: Any, *rest: Any) -> None:
            original_exit(batch, exc_type, *rest)
            if exc_type is None and batch.pending_writes:
                log.commits.append("mutation_batch")

        monkeypatch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
        monkeypatch.setattr(FakeSpannerDatabase, "_try_commit", commit)
        monkeypatch.setattr(_FakeBatch, "__exit__", batch_exit)

    def take(self) -> list[str | None]:
        taken, self.commits = self.commits, []
        return taken


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": []})


def _authorize_route(key: Any, idempotency_key: str = "one-commit") -> dict[str, Any]:
    return gateway._authorize_gateway_sync(
        _request(),
        GatewayAuthorizeRequest(
            api_key_hash=key.hash, idempotency_key=idempotency_key, model=MODEL,
            estimated_input_tokens=100, max_output_tokens=100,
        ),
        INTERNAL,
    )["data"]


def _settle_body(authorized: dict[str, Any], *, success: bool = True) -> GatewaySettleRequest:
    return GatewaySettleRequest(
        authorization_id=authorized["authorization_id"], actual_input_tokens=14,
        actual_output_tokens=7, request_id="req-one-commit", finish_reason="stop",
        status="success" if success else "error", streamed=True, elapsed_seconds=2.0,
        selected_model=MODEL, selected_endpoint=authorized["endpoint_id"],
        error_status=None if success else 502,
        error_type=None if success else "provider_error",
    )


def _settle_route(
    authorized: dict[str, Any], *, success: bool = True, settings: Settings = INTERNAL,
) -> tuple[dict[str, Any], BackgroundTasks]:
    tasks = BackgroundTasks()
    body = _settle_body(authorized, success=success)
    if success:
        data = gateway._settle_gateway_with_admission_sync(
            body, settings=settings, background_tasks=tasks,
        )["data"]
    else:
        data = gateway._settle_gateway_authorization(
            body, success=False, settings=settings, background_tasks=tasks,
        )["data"]
    return data, tasks


def _run_background(tasks: BackgroundTasks) -> None:
    anyio.run(tasks)
    assert POST_COMMIT.wait_idle(10)


def _money(db: FakeSpannerDatabase, ws: str, key_hash: str) -> tuple[int, int, int, int]:
    credit = db.typed[CREDIT_BALANCE_TABLE][(ws, 0)]
    key = db.typed[KEY_LIMIT_TABLE][(key_hash, 0)]
    return credit["total_usage"], credit["reserved"], key["usage"], key["reserved"]


def test_authorize_settle_round_trip_commits_twice(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One authorize+settle round trip = 2 read-write commits.

    Before the one-commit settle the same round trip committed 4 times:
    ``tr_authorize``; the settle-outbox enqueue; ``tr_finalize`` (the finalize
    with the done-mark folded in by #1027); and the post-response
    ``tr_analytics_outbox`` benchmark INSERT. Commits per request is what
    Spanner CPU scales with, so this halves the settle path's write load.
    """
    store, db, key = prod_store
    log = CommitLog(monkeypatch)

    authorized = _authorize_route(key)
    assert log.take() == ["tr_authorize"]

    data, tasks = _settle_route(authorized)
    assert data["disposition"] == "finalized" and data["settled"] is True
    assert log.take() == ["tr_settle_one_commit"]
    _run_background(tasks)
    assert log.take() == []  # the benchmark rode in the money commit

    cost = data["cost_microdollars"]
    assert cost > 0
    assert _money(db, "ws-one-commit", key.hash) == (cost, 0, cost, 0)
    aid = authorized["authorization_id"]
    rid = authorized["credit_reservation_id"]
    row = db.settle_outbox[(aid, "settle")]
    assert (row["status"], row["attempts"], row["settle_body"], row["next_attempt_at"]) == (
        "done", 1, None, None,
    )
    assert row["terminal_at"] is not None
    assert (row["auto_refill_workspace_id"], row["auto_refill_status"]) == ("ws-one-commit", "pending")
    assert db.gateway_authorizations[aid]["settled"] is True
    assert db.gateway_authorizations[aid]["terminal_at"] is not None
    assert db.reservations[rid]["settled"] is True and db.reservations[rid]["terminal_at"] is not None
    assert len(db.generation_records) == 1
    assert [r["event_kind"] for r in db.operational_analytics_outbox] == ["activity"]
    [benchmark] = db.analytics_outbox
    assert benchmark["event_id"] == ProviderBenchmarkSample.from_generation(
        store.get_generation(data["generation_id"]),
    ).id


def test_refund_round_trip_commits_twice(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refunds take the same path. Before: 4 commits (authorize, enqueue,
    finalize, post-response provider-error benchmark)."""
    _store, db, key = prod_store
    log = CommitLog(monkeypatch)
    authorized = _authorize_route(key, "one-commit-refund")
    assert log.take() == ["tr_authorize"]

    data, tasks = _settle_route(authorized, success=False)
    assert data["disposition"] == "finalized" and data["finalization_outcome"] == "refunded"
    assert log.take() == ["tr_refund_one_commit"]
    _run_background(tasks)
    assert log.take() == []
    assert _money(db, "ws-one-commit", key.hash) == (0, 0, 0, 0)
    row = db.settle_outbox[(authorized["authorization_id"], "refund")]
    assert (row["status"], row["auto_refill_status"]) == ("done", None)
    [benchmark] = db.analytics_outbox
    assert '"status":"error"' in benchmark["payload"]


def _refuse_one_commit(monkeypatch: pytest.MonkeyPatch, db: FakeSpannerDatabase) -> list[int]:
    """Every attempt of the one-commit transaction aborts at commit, so the
    fake's runner exhausts its retries and raises; nothing it staged lands."""
    refused: list[int] = []
    original_run = FakeSpannerDatabase.run_in_transaction
    original_commit = FakeSpannerDatabase._try_commit
    active: list[bool] = [False]

    def run(database: Any, fn: Any, **kwargs: Any) -> Any:
        active.append(kwargs.get("transaction_tag") == "tr_settle_one_commit")
        try:
            return original_run(database, fn, **kwargs)
        finally:
            active.pop()

    def commit(database: Any, txn: Any) -> bool:
        if active[-1]:
            refused.append(1)
            return False
        return original_commit(database, txn)

    monkeypatch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
    monkeypatch.setattr(FakeSpannerDatabase, "_try_commit", commit)
    return refused


def test_aborted_one_commit_falls_back_to_durable_enqueue_then_drain_finalizes_once(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
) -> None:
    store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-aborts")

    def inline_finalize_lost(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("inline finalize lost")

    with pytest.MonkeyPatch.context() as patch:
        refused = _refuse_one_commit(patch, db)
        # The fallback's inline finalize fails too, so only the durable intent
        # remains: exactly the crash window the drain exists for.
        patch.setattr(
            type(store), "typed_finalize_gateway_authorization_result", inline_finalize_lost,
        )
        log = CommitLog(patch)

        data, _tasks = _settle_route(authorized)

        assert refused, "the one-commit transaction never reached its commit"
        assert data["disposition"] == "intent_durable" and data["settled"] is False
        assert data["cost_microdollars"] == 49
        assert data["cost"] == 0.000049
        assert data["model"] == MODEL
        assert data["provider"] == "anthropic"
        assert data["usage_type"] == "Credits"
        # Only the durable enqueue committed; the refused attempt wrote nothing.
        assert log.take() == ["auto:SpannerSettleOutbox.enqueue.insert_txn"]
    aid = authorized["authorization_id"]
    assert db.settle_outbox[(aid, "settle")]["status"] == "pending"
    assert _money(db, "ws-one-commit", key.hash)[0] == 0
    assert db.analytics_outbox == [] and db.generation_records == {}

    db.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"
    first = drain_mod.drain_settle_outbox(10)
    assert first["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    second = drain_mod.drain_settle_outbox(10)
    assert second["claimed"] == 0

    row = db.settle_outbox[(aid, "settle")]
    assert row["status"] == "done"
    cost = row["actual_cost_micro"]
    assert cost == data["cost_microdollars"] == 49
    assert _money(db, "ws-one-commit", key.hash) == (cost, 0, cost, 0)
    assert len(db.generation_records) == 1
    assert len(db.operational_analytics_outbox) == 1


def test_aborted_one_commit_falls_back_to_the_two_commit_settle(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fake's runner gives up with a RuntimeError, not a store error, so
    # this is the non-transient failure: the inline two-commit settle runs.
    # Spanner's own Aborted / DeadlineExceeded defer to the drain instead
    # (test_a_contended_one_commit_defers_to_the_drain_and_charges_once).
    _store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-fallback")
    refused = _refuse_one_commit(monkeypatch, db)
    log = CommitLog(monkeypatch)

    data, tasks = _settle_route(authorized)
    _run_background(tasks)

    assert refused
    assert data["disposition"] == "finalized" and data["settled"] is True
    # Today's flow, unchanged: enqueue, finalize (done-mark folded), benchmark
    # (a mutation batch, which carries no transaction tag).
    assert log.take() == ["auto:SpannerSettleOutbox.enqueue.insert_txn", "tr_finalize", "untagged"]
    cost = data["cost_microdollars"]
    assert _money(db, "ws-one-commit", key.hash) == (cost, 0, cost, 0)
    assert db.settle_outbox[(authorized["authorization_id"], "settle")]["status"] == "done"
    assert len(db.analytics_outbox) == 1


_ONE_COMMIT_MAX_SLEEP = (
    storage_gcp_authorize.ONE_COMMIT_SETTLE_BUDGET_SECONDS
    - storage_gcp_io._MIN_INNER_TIMEOUT_SECONDS
)
_ONE_COMMIT_EXPECTED_SLEEPS = [0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 1.35]


def _contend_one_commit(
    patch: pytest.MonkeyPatch,
    error: Exception,
    *,
    tags: set[str] | None = None,
    patch_io_time: bool = True,
) -> tuple[list[str], FakeClock]:
    clock = FakeClock(1000.375)
    attempts: list[str] = []
    watched = tags or {"tr_settle_one_commit", "tr_refund_one_commit"}
    if patch_io_time:
        patch.setattr(storage_gcp_io, "time", clock)
    patch.setattr(storage_gcp_io, "secrets", SimpleNamespace(randbelow=lambda _n: 0))
    original_run = FakeSpannerDatabase.run_in_transaction

    def run(database: Any, fn: Any, **kwargs: Any) -> Any:
        tag = kwargs.get("transaction_tag")
        if tag in watched:
            attempts.append(tag)
            raise error
        return original_run(database, fn, **kwargs)

    patch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
    return attempts, clock


@pytest.mark.parametrize("error", [Aborted("wounded on the credit row"), DeadlineExceeded("budget spent")])
def test_a_contended_one_commit_defers_to_the_drain_and_charges_once(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    error: Exception,
) -> None:
    """The one-commit attempt loses to the store before committing. The
    settle records its intent and leaves the charge to the drain: no inline
    finalize on the hot counter rows, nothing charged yet, and the drain
    charges exactly once."""
    store, db, key = prod_store
    authorized = _authorize_route(key, f"one-commit-contended-{type(error).__name__}")
    inline_calls: list[str] = []

    def inline_finalize(*_args: Any, **_kwargs: Any) -> Any:
        # The route swallows an inline failure into intent_durable, so count
        # the call rather than raise.
        inline_calls.append("tr_finalize")
        raise RuntimeError("inline finalize")

    with pytest.MonkeyPatch.context() as patch:
        attempts, clock = _contend_one_commit(
            patch, error, tags={"tr_settle_one_commit"}, patch_io_time=False
        )
        patch.setattr(outbox, "_iso_now", lambda: NOW_Z)
        patch.setattr(type(store), "typed_finalize_gateway_authorization_result", inline_finalize)
        log = CommitLog(patch)

        with record_waits(clock=clock) as waits:
            data, _tasks = _settle_route(authorized)

        assert data["disposition"] == "intent_durable" and data["settled"] is False
        assert data["finalization_outcome"] == "pending"
        assert data["cost_microdollars"] == 49
        assert log.take() == ["auto:SpannerSettleOutbox.enqueue.insert_txn"]
    if isinstance(error, Aborted):
        assert len(attempts) == 8
        assert waits.waits == pytest.approx([0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 1.35])
        assert sum(waits.waits) == pytest.approx(4.5)
    else:
        assert len(attempts) == 1
        assert waits.waits == []
        assert sum(waits.waits) == 0
    assert inline_calls == []
    aid = authorized["authorization_id"]
    row = db.settle_outbox[(aid, "settle")]
    assert row["status"] == "pending" and row["auto_refill_status"] == "pending"
    # The charge is due at once; the refill keeps the full 60-second grace to follow it.
    assert row["next_attempt_at"] == NOW_Z
    assert row["auto_refill_next_attempt_at"] == _iso(NOW + timedelta(seconds=60))
    assert _money(db, "ws-one-commit", key.hash)[0] == 0

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(outbox, "_iso_now", lambda: NOW_Z)
        patch.setattr(drain_mod, "dt", _FROZEN_DT)
        first = drain_mod.drain_settle_outbox(10)
        assert first["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
        assert drain_mod.drain_settle_outbox(10)["claimed"] == 0
    row = db.settle_outbox[(aid, "settle")]
    assert row["status"] == "done" and row["actual_cost_micro"] == 49
    assert _money(db, "ws-one-commit", key.hash) == (49, 0, 49, 0)
    assert len(db.generation_records) == 1


def test_with_the_switch_off_a_contended_one_commit_finalizes_inline(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
) -> None:
    _store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-contended-switch-off")
    off = INTERNAL.model_copy(update={"settle_contention_defers_to_drain": False})
    with pytest.MonkeyPatch.context() as patch:
        attempts, clock = _contend_one_commit(patch, Aborted("wounded on the credit row"))
        log = CommitLog(patch)
        data, tasks = _settle_route(authorized, settings=off)
        _run_background(tasks)
        assert data["disposition"] == "finalized" and data["settled"] is True
        assert log.take()[:2] == ["auto:SpannerSettleOutbox.enqueue.insert_txn", "tr_finalize"]
    assert len(attempts) == 8 and clock.sleeps == pytest.approx(_ONE_COMMIT_EXPECTED_SLEEPS)
    assert _money(db, "ws-one-commit", key.hash) == (49, 0, 49, 0)


def test_a_contended_refund_is_due_at_once_and_drains_to_a_full_release(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
) -> None:
    """A refund carries no refill, so its deferred intent is due at once: the
    drain releases the hold without waiting out the inline-race grace."""
    _store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-contended-refund")
    with pytest.MonkeyPatch.context() as patch:
        attempts, clock = _contend_one_commit(
            patch, Aborted("wounded on the credit row"), patch_io_time=False
        )
        patch.setattr(outbox, "_iso_now", lambda: NOW_Z)
        with record_waits(clock=clock) as waits:
            data, _tasks = _settle_route(authorized, success=False)
    assert len(attempts) == 8
    assert waits.waits == pytest.approx([0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 1.35])
    assert sum(waits.waits) == pytest.approx(4.5)
    assert data["disposition"] == "intent_durable"
    aid = authorized["authorization_id"]
    row = db.settle_outbox[(aid, "refund")]
    assert row["auto_refill_status"] is None
    assert row["next_attempt_at"] == NOW_Z
    usage, credit_reserved, key_usage, key_reserved = _money(db, "ws-one-commit", key.hash)
    assert (usage, key_usage) == (0, 0) and credit_reserved > 0 and key_reserved > 0

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(outbox, "_iso_now", lambda: NOW_Z)
        patch.setattr(drain_mod, "dt", _FROZEN_DT)
        drained = drain_mod.drain_settle_outbox(10)
    assert drained["claimed"] == 1
    assert db.settle_outbox[(aid, "refund")]["status"] == "done"
    assert _money(db, "ws-one-commit", key.hash) == (0, 0, 0, 0)


def test_a_redelivery_after_a_deferred_settle_charges_once(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
) -> None:
    """The enclave redelivers before the drain runs. The intent exists, so the
    one commit declines and the enqueue refreshes: the inline finalize
    charges, and the drain and a third delivery find it settled."""
    _store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-contended-redelivery")
    aid = authorized["authorization_id"]
    with pytest.MonkeyPatch.context() as patch:
        attempts, clock = _contend_one_commit(patch, Aborted("wounded on the credit row"))
        first, _tasks = _settle_route(authorized)
    assert len(attempts) == 8 and clock.sleeps == pytest.approx(_ONE_COMMIT_EXPECTED_SLEEPS)
    assert first["disposition"] == "intent_durable"

    second, tasks = _settle_route(authorized)
    _run_background(tasks)
    assert second["settled"] is True
    assert db.settle_outbox[(aid, "settle")]["status"] == "done"
    db.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"
    assert drain_mod.drain_settle_outbox(10)["claimed"] == 0
    with pytest.MonkeyPatch.context() as patch:
        third_attempts, third_clock = _contend_one_commit(
            patch, Aborted("wounded on the credit row")
        )
        third, _tasks = _settle_route(authorized)
    assert third_attempts == [] and third_clock.sleeps == []
    assert third["settled"] is True and third["already_settled"] is True
    assert _money(db, "ws-one-commit", key.hash) == (49, 0, 49, 0)
    assert len(db.generation_records) == 1


def test_a_deferred_then_drained_settle_books_what_the_inline_settle_books(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
) -> None:
    """Differential: the same request settled inline and settled through the
    drain move the credit and key counters by the same amounts and write the
    same generation and activity records."""
    _store, db, key = prod_store

    def records() -> tuple[int, int]:
        return len(db.generation_records), len(db.operational_analytics_outbox)

    inline = _authorize_route(key, "differential-inline")
    before, before_records = _money(db, "ws-one-commit", key.hash), records()
    data, tasks = _settle_route(inline)
    _run_background(tasks)
    assert data["disposition"] == "finalized"
    inline_delta = tuple(a - b for a, b in zip(_money(db, "ws-one-commit", key.hash), before, strict=True))
    inline_records = tuple(a - b for a, b in zip(records(), before_records, strict=True))
    inline_generation = next(iter(db.generation_records.values()))

    deferred = _authorize_route(key, "differential-deferred")
    before, before_records = _money(db, "ws-one-commit", key.hash), records()
    with pytest.MonkeyPatch.context() as patch:
        attempts, clock = _contend_one_commit(patch, Aborted("wounded on the credit row"))
        data, _tasks = _settle_route(deferred)
    assert len(attempts) == 8 and clock.sleeps == pytest.approx(_ONE_COMMIT_EXPECTED_SLEEPS)
    assert data["disposition"] == "intent_durable"
    db.settle_outbox[(deferred["authorization_id"], "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(outbox, "_iso_now", lambda: NOW_Z)
        patch.setattr(drain_mod, "dt", _FROZEN_DT)
        assert drain_mod.drain_settle_outbox(10)["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    deferred_delta = tuple(a - b for a, b in zip(_money(db, "ws-one-commit", key.hash), before, strict=True))
    deferred_records = tuple(a - b for a, b in zip(records(), before_records, strict=True))
    deferred_generation = next(
        g for g in db.generation_records.values() if g is not inline_generation
    )

    # Each settle books 49 and releases its own hold.
    assert deferred_delta == inline_delta
    assert inline_delta[0] == inline_delta[2] == 49
    assert _money(db, "ws-one-commit", key.hash) == (98, 0, 98, 0)
    assert deferred_records == inline_records == (1, 1)
    assert _comparable_generation(deferred_generation) == _comparable_generation(inline_generation)


def _comparable_generation(record: Any) -> dict[str, Any]:
    """A generation record's payload without the two fields every record
    owns: its id and the instant it was written."""
    body = json.loads(record["payload"])
    body.pop("id")
    body.pop("created_at")
    return body


def test_unknown_outcome_one_commit_falls_back_without_double_booking(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit lands but the caller sees a deadline. The fallback must
    resolve as a replay: the enqueue finds the committed done row, the
    finalize claims 0 rows, and nothing books twice, including the drain."""
    _store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-unknown")
    original_run = FakeSpannerDatabase.run_in_transaction

    def run(database: Any, fn: Any, **kwargs: Any) -> Any:
        result = original_run(database, fn, **kwargs)
        if kwargs.get("transaction_tag") == "tr_settle_one_commit":
            raise DeadlineExceeded("commit outcome unknown")
        return result

    monkeypatch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
    log = CommitLog(monkeypatch)

    data, tasks = _settle_route(authorized)
    _run_background(tasks)

    aid = authorized["authorization_id"]
    committed = log.take()
    assert committed[0] == "tr_settle_one_commit"  # it did land
    assert "tr_finalize" in committed  # the fallback finalize ran and claimed nothing
    assert data["already_settled"] is True and data["settled"] is True
    assert data["finalization_outcome"] == "settled"
    cost = data["cost_microdollars"]
    assert cost > 0
    assert _money(db, "ws-one-commit", key.hash) == (cost, 0, cost, 0)
    row = db.settle_outbox[(aid, "settle")]
    assert (row["status"], row["attempts"]) == ("done", 1)
    assert row["auto_refill_status"] == "pending"
    assert len(db.generation_records) == 1
    assert len(db.operational_analytics_outbox) == 1
    assert len(db.analytics_outbox) == 1

    drained = drain_mod.drain_settle_outbox(10)
    assert drained["claimed"] == 0
    assert _money(db, "ws-one-commit", key.hash) == (cost, 0, cost, 0)


def test_intent_created_after_a_committed_one_commit_drains_to_a_replay(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
) -> None:
    """A refund delivered concurrently (its authorization read predates the
    settle commit) records its own intent AFTER the one-commit settle. It must
    drain to a replay of the charged settle, never a refund or a second charge."""
    store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-then-refund")
    stale = copy.deepcopy(store.get_gateway_authorization(authorized["authorization_id"]))
    data, tasks = _settle_route(authorized)
    _run_background(tasks)
    cost = data["cost_microdollars"]

    refund = gateway._settle_gateway_authorization(
        _settle_body(authorized, success=False), success=False, settings=INTERNAL,
        background_tasks=BackgroundTasks(), _authorization=stale,
    )["data"]

    aid = authorized["authorization_id"]
    assert refund["already_settled"] is True and refund["finalization_outcome"] == "settled"
    assert db.settle_outbox[(aid, "refund")]["status"] == "pending"
    db.settle_outbox[(aid, "refund")]["next_attempt_at"] = "2000-01-01T00:00:00Z"
    drained = drain_mod.drain_settle_outbox(10)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    assert db.settle_outbox[(aid, "refund")]["status"] == "done"
    assert _money(db, "ws-one-commit", key.hash) == (cost, 0, cost, 0)


def test_concurrent_duplicate_deliveries_charge_exactly_once(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two deliveries of one settle both pass the settled check and both stage a
    one-commit claim; the loser's commit conflicts, its retry finds the claim
    taken, and it resolves through the two-commit flow as a replay."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-duplicate")
    barrier = threading.Barrier(2)
    original_run = FakeSpannerDatabase.run_in_transaction

    def run(database: Any, fn: Any, **kwargs: Any) -> Any:
        if kwargs.get("transaction_tag") != "tr_settle_one_commit":
            return original_run(database, fn, **kwargs)
        first = [True]

        def staged_then_meet(txn: Any) -> Any:
            result = fn(txn)
            if first[0]:
                first[0] = False
                barrier.wait(timeout=GUARD)  # both claims staged before either commits
            return result

        return original_run(database, staged_then_meet, **kwargs)

    monkeypatch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
    body = _settle_body(authorized)

    def deliver() -> dict[str, Any]:
        try:
            return gateway._settle_gateway_authorization(
                body, success=True, settings=INTERNAL, background_tasks=BackgroundTasks(),
            )["data"]
        except BaseException:
            barrier.abort()
            raise

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _i: deliver(), range(2)))

    dispositions = sorted(result["disposition"] for result in results)
    assert dispositions == ["already_finalized", "finalized"]
    assert all(result["settled"] is True for result in results)
    cost = next(r for r in results if r["disposition"] == "finalized")["cost_microdollars"]
    assert _money(db, "ws-one-commit", key.hash) == (cost, 0, cost, 0)
    row = db.settle_outbox[(authorized["authorization_id"], "settle")]
    assert (row["status"], row["attempts"]) == ("done", 1)
    assert len(db.generation_records) == len(db.operational_analytics_outbox) == 1
    assert len(db.analytics_outbox) == 1


def test_refund_that_wins_before_the_one_commit_declines_it_and_books_nothing(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One-commit counterpart of test_request_snapshot_loses_to_refund_after_s1:
    a refund commits after this request read its authorization and before its
    one commit. The claim finds settled=true, the attempt rolls back, and the
    two-commit fallback records the settle intent for the drain to classify."""
    store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-refund-race")
    aid = authorized["authorization_id"]
    original = type(store).typed_settle_one_commit_result

    def refund_first(self: Any, authorization_id: str, **kwargs: Any) -> Any:
        assert kwargs["authorization_snapshot"].settled is False
        assert self.typed_finalize_gateway_authorization_result(
            authorization_id, success=False, actual_microdollars=0,
            selected_usage_type="Credits",
        ).finalized
        return original(self, authorization_id, **kwargs)

    monkeypatch.setattr(type(store), "typed_settle_one_commit_result", refund_first)
    log = CommitLog(monkeypatch)

    data, _tasks = _settle_route(authorized)

    committed = log.take()
    assert committed[0] == "tr_refund_finalize"  # the injected refund won
    assert "tr_settle_one_commit" not in committed
    assert data["already_settled"] is True and data["finalization_outcome"] == "refunded"
    assert _money(db, "ws-one-commit", key.hash) == (0, 0, 0, 0)
    assert db.reservations[authorized["credit_reservation_id"]]["actual_micro"] == 0
    assert db.gateway_authorizations[aid]["finalization_outcome"] == "refunded"
    # Left pending on purpose: only the drain can tell a lost charge from a replay.
    assert db.settle_outbox[(aid, "settle")]["status"] == "pending"
    assert db.generation_records == {} and db.analytics_outbox == []


def test_a_pending_intent_from_an_earlier_delivery_uses_the_two_commit_flow(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier delivery durably enqueued and then lost its inline finalize.
    The retry's one-commit INSERT meets ALREADY_EXISTS, so the existing pending
    intent is refreshed and resolved by the two-commit flow, exactly once."""
    _store, db, key = prod_store
    authorized = _authorize_route(key, "one-commit-retry")
    body = _settle_body(authorized)
    SpannerSettleOutbox(db, param_types).enqueue(
        SettleOutboxRow(
            authorization_id=authorized["authorization_id"], intent_kind="settle",
            settle_origin="typed", actual_cost_micro=1,
            reservation_id=authorized["credit_reservation_id"],
            selected_endpoint_id=authorized["endpoint_id"], model_id=MODEL,
            selected_usage_type="Credits", settle_body=body.model_dump_json(),
        ),
        initial_delay_seconds=60,
    )
    log = CommitLog(monkeypatch)
    data, tasks = _settle_route(authorized)
    _run_background(tasks)
    assert data["disposition"] == "finalized"
    committed = log.take()
    assert "tr_settle_one_commit" not in committed and "tr_finalize" in committed
    cost = data["cost_microdollars"]
    assert _money(db, "ws-one-commit", key.hash) == (cost, 0, cost, 0)
    row = db.settle_outbox[(authorized["authorization_id"], "settle")]
    assert row["status"] == "done" and row["actual_cost_micro"] == cost


def test_one_commit_attempt_is_budgeted_and_leaves_the_fallback_its_budget(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store, _db, key = prod_store
    authorized = _authorize_route(key, "one-commit-budget")
    clock = FakeClock(1000.375)
    monkeypatch.setattr(storage_gcp_io, "time", clock)
    remaining: dict[str, float] = {}
    original_run = FakeSpannerDatabase.run_in_transaction

    def run(database: Any, fn: Any, **kwargs: Any) -> Any:
        deadline = storage_gcp_io._SPANNER_RPC_DEADLINE.get()
        assert deadline is not None
        tag = kwargs.get("transaction_tag")
        key_name = "enqueue" if tag == "auto:SpannerSettleOutbox.enqueue.insert_txn" else tag
        remaining.setdefault(key_name, deadline - clock.monotonic())
        if kwargs.get("transaction_tag") == "tr_settle_one_commit":
            raise DeadlineExceeded("one-commit attempt used its budget")
        return original_run(database, fn, **kwargs)

    monkeypatch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
    # The route's own timed waits spend the same virtual clock the budgets
    # are read on, so time the route spends before a commit shows here.
    with record_waits(clock=clock) as waits:
        data, _tasks = _settle_route(authorized)
    assert waits.waits == []

    # A deadline on the attempt is the store's answer, so the settle defers
    # to the drain rather than finalizing inline on the same rows.
    assert data["disposition"] == "intent_durable"
    assert "tr_finalize" not in remaining
    assert remaining["tr_settle_one_commit"] == 5.0
    assert remaining["enqueue"] == 20.0


@pytest.mark.usefixtures("fixed_catalog")
def test_shapes_without_in_commit_durability_never_attempt_one_commit() -> None:
    """Rolling legacy request records and a store without in-commit activity
    delivery keep today's two-commit flow without spending an attempt."""
    for options in (
        dict(request_record_write_mode="legacy", operational_analytics_outbox_enabled=True),
        dict(request_record_write_mode="typed", operational_analytics_outbox_enabled=False),
    ):
        store, db = make_fake_store(generation_records_enabled=True, **options)
        workspace = Workspace(id="ws-shape", name="Shape", owner_user_id="user-shape")
        store._write_entity("workspace", workspace.id, workspace)
        store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
        db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
            "workspace_id": workspace.id, "shard": 0, "total_credits": TOTAL_CREDIT,
            "total_usage": 0, "reserved": 0, "source_updated_at": None, "updated_at": None,
        }
        _raw, key = store.api_keys.create(
            workspace_id=workspace.id, name="k", creator_user_id=workspace.owner_user_id,
        )
        configure_store(store)
        try:
            authorized = _authorize_route(key, f"shape-{options['request_record_write_mode']}")
            data, _tasks = _settle_route(authorized)
        finally:
            configure_store(InMemoryStore())
        assert data["disposition"] == "finalized"
        assert "tr_settle_one_commit" not in db.transaction_tags
        assert db.settle_outbox[(authorized["authorization_id"], "settle")]["status"] == "done"


# Review finding (PR #1465 round 1): a commit that fails or times out leaves the
# speculative transaction open, because the runner rolls back only failures
# inside the callback. Its locks would then block the durable fallback's writes
# to the same rows. Real-SDK reproduction: the one-commit attempt must send
# exactly one Rollback and leave the fallback its full remaining budget.
@pytest.mark.parametrize('phase', ['during_dml', 'before_commit', 'during_commit'])
def test_one_commit_commit_boundary_timeout_rolls_back_before_fallback(
    configured_sdk: Any,  # noqa: F811 - fixture imported above
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    sdk = configured_sdk
    store, _ = make_fake_store(request_record_write_mode='typed')
    store._database = sdk.db
    store._param_types = _sdk_param_types
    monkeypatch.setattr(_billing_module, '_outbox_table_available', lambda *_: True)
    auth = _batch_authorization('a', 'r')
    fields = [
        ('reservation_id', _sdk_param_types.STRING, 'r'), ('workspace_id', _sdk_param_types.STRING, 'w'),
        ('key_hash', _sdk_param_types.STRING, 'k'), ('ws_shard', _sdk_param_types.INT64, '0'),
        ('credit_shard', _sdk_param_types.INT64, '0'), ('key_shard', _sdk_param_types.INT64, '0'),
        ('credit_reserved_micro', _sdk_param_types.INT64, '0'), ('key_reserved_micro', _sdk_param_types.INT64, '10'),
        ('hold_usage_type', _sdk_param_types.STRING, 'Credits'), ('settled_usage_type', _sdk_param_types.STRING, 'Credits'),
        ('actual_micro', _sdk_param_types.INT64, '0'), ('authorization_id', _sdk_param_types.STRING, 'a'),
        ('settled', _sdk_param_types.BOOL, False), ('expires_at', _sdk_param_types.TIMESTAMP, _BATCH_NOW.isoformat()),
    ]
    def read(**kw: Any) -> Any:
        assert 'FROM tr_reservation WHERE reservation_id=@rid' in kw['request'].sql
        response = _PartialResultSet(metadata={
            'transaction': {'id': b'tx-1'},
            'row_type': {'fields': [{'name': name, 'type_': typ} for name, typ, _ in fields]},
        })
        for _, _, value in fields:
            if isinstance(value, bool):
                response._pb.values.add(bool_value=value)
            else:
                response._pb.values.add(string_value=value)
        return iter([response])
    def batch(**kw: Any) -> Any:
        return _ExecuteBatchDmlResponse(status=_RpcStatus(), result_sets=[
            _ResultSet(stats=_ResultSetStats(row_count_exact=1)) for _ in kw['request'].statements
        ])
    def last_update(**kw: Any) -> Any:
        assert kw['request'].sql.startswith('@{LOCK_SCANNED_RANGES=EXCLUSIVE} UPDATE tr_key_limit')
        # Model the final successful DML returning at the five-second boundary,
        # or just before an in-flight Commit times out.
        sdk.clock[0] = 104.0 if phase == 'during_commit' else 105.001
        if phase == 'during_dml':
            raise _CommitDeadlineExceeded('DML deadline')
        return _ResultSet(stats=_ResultSetStats(row_count_exact=1))
    def timed_out_commit(**kw: Any) -> Any:
        sdk.clock[0] = 105.001
        raise _CommitDeadlineExceeded('commit outcome unknown')
    sdk.rpcs.execute_streaming_sql.side_effect = read
    sdk.rpcs.execute_batch_dml.side_effect = batch
    sdk.rpcs.execute_sql.side_effect = last_update
    if phase == 'during_commit':
        sdk.rpcs.commit.side_effect = timed_out_commit
    remaining = []
    @_io.spanner_rpc_budget(20)
    def call() -> None:
        with pytest.raises(_CommitDeadlineExceeded):
            store.typed_settle_one_commit_result(
                'a', settle_intent=SettleOutboxRow(
                    authorization_id='a', reservation_id='r', intent_kind='refund',
                    settle_origin='typed', actual_cost_micro=0, settle_body='{}',
                ), success=False, actual_microdollars=0, selected_usage_type='Credits',
                authorization_snapshot=auth,
            )
        remaining.append(_io.remaining_rpc_budget(20))
    call()
    assert sdk.rpcs.execute_batch_dml.call_count == 1
    assert sdk.rpcs.execute_sql.call_count == 1
    assert sdk.rpcs.commit.call_count == int(phase == 'during_commit')
    assert remaining[0] == pytest.approx(14.999)
    sdk.rpcs.rollback.assert_called_once()


class _Txn:
    def __init__(self) -> None:
        self.committed: Any = None
        self.rolled_back = False
        self.rollbacks = 0

    def rollback(self) -> None:
        self.rollbacks += 1
        self.rolled_back = True


def test_one_commit_cleanup_rolls_back_only_the_last_attempt() -> None:
    # Review round 2: aborted attempts keep committed=None and rolled_back=False
    # in the client, but Spanner already killed them. Rolling each one back
    # with its own deadline floor stretched a 5 s attempt to 23 s after eight
    # aborts and a commit timeout. Only the last attempt can still be open.
    attempts = [_Txn() for _ in range(9)]
    storage_gcp_authorize._dispose_open_transaction(attempts)
    assert [txn.rollbacks for txn in attempts] == [0] * 8 + [1]


def test_one_commit_cleanup_skips_a_committed_or_rolled_back_last_attempt() -> None:
    committed, rolled_back = _Txn(), _Txn()
    committed.committed = object()
    rolled_back.rolled_back = True
    storage_gcp_authorize._dispose_open_transaction([committed])
    storage_gcp_authorize._dispose_open_transaction([rolled_back])
    storage_gcp_authorize._dispose_open_transaction([])
    assert committed.rollbacks == 0 and rolled_back.rollbacks == 0


@pytest.mark.parametrize("state,expected", [("fresh", 49), ("refreshed", 49), ("leased", 123), ("terminal", 123), ("lookup-failed", None)])
def test_durable_cost_comes_from_the_intent_that_enqueue_preserved(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    expected: int | None,
) -> None:
    # The outbox's clock stands still, so the claim's lease is never past.
    now = outbox._iso_now()
    monkeypatch.setattr(outbox, "_iso_now", lambda: now)
    store, db, key = prod_store
    authorized = _authorize_route(key, "durable-cost-report")
    aid = authorized["authorization_id"]
    settle_outbox = SpannerSettleOutbox(db, store._param_types)
    if state != "fresh":
        intent = SettleOutboxRow(
            authorization_id=aid, intent_kind="settle", settle_origin="typed",
            actual_cost_micro=123, selected_endpoint_id=authorized["endpoint_id"],
            model_id=MODEL, selected_usage_type="Credits",
            settle_body=_settle_body(authorized).model_dump_json(),
        )
        assert settle_outbox.enqueue(intent) == ENQ_INSERTED
        if state in {"leased", "lookup-failed"}:
            assert len(settle_outbox.claim(lease_seconds=300)) == 1
        elif state == "terminal":
            db.settle_outbox[(aid, "settle")]["status"] = "done"

    if state == "lookup-failed":
        original_get = SpannerSettleOutbox.get
        reads = 0

        def fail_lookup(self: Any, *args: Any) -> Any:
            nonlocal reads
            reads += 1
            if reads == 2:  # enqueue's existing classifier succeeds first
                raise RuntimeError("fixture reporting read failure")
            return original_get(self, *args)

        monkeypatch.setattr(SpannerSettleOutbox, "get", fail_lookup)
    # Exercise only reporting; preserve the existing money/outbox decisions.
    monkeypatch.setattr(type(store), "typed_settle_one_commit_result", lambda *_a, **_kw: None)
    finalized: list[bool] = []

    def fail_finalize(*_args: Any, **_kwargs: Any) -> None:
        finalized.append(True)
        raise RuntimeError("fixture finalization failure")

    monkeypatch.setattr(type(store), "typed_finalize_gateway_authorization_result", fail_finalize)
    data, _tasks = _settle_route(authorized)
    assert data["disposition"] == "intent_durable"
    assert data["finalization_outcome"] == "pending"
    assert data["settled"] is False
    assert data["already_settled"] is False
    assert finalized == [True]
    assert data.get("cost_microdollars") == expected
    if expected is None:
        assert "cost_microdollars" not in data
        assert "cost" not in data
    else:
        assert data["model"] == MODEL
        assert data["provider"] == "anthropic"
        assert data["usage_type"] == "Credits"
    row = db.settle_outbox[(aid, "settle")]
    assert row["actual_cost_micro"] == (123 if expected is None else expected)
    assert row["auto_refill_workspace_id"] == "ws-one-commit"
    assert _money(db, "ws-one-commit", key.hash)[0] == 0
