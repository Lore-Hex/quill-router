"""Shared replay, instrumentation, signature, and schema helpers for async-v1 corpus tests."""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import functools
import inspect
import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from tests.fakes.spanner import make_fake_store
from tests.terminal_corpus import async_v1, async_v1_fixtures
from trusted_router import billing_snapshot as billing
from trusted_router import catalog, storage_gcp
from trusted_router.async_settle_ticket import verify_lookup_ticket
from trusted_router.config import Settings
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import shape_counts
from trusted_router.services.async_settle_memory import MemoryHandoff
from trusted_router.storage_gcp_counters import (
    CREDIT_BALANCE_COLUMNS,
    CREDIT_BALANCE_TABLE,
    KEY_LIMIT_TABLE,
    credit_balance_seed_rows,
    partition_key_limit,
)
from trusted_router.storage_models import CreditAccount

_swap_store = async_v1_fixtures.swap_store

if TYPE_CHECKING:
    import pytest

_ASYNC_SIG_RE = re.compile(
    r"^wire=async-v1 kind=(?P<kind>settle|refund) mode=(?P<mode>sync|async) "
    r"candidates=(?P<candidates>[1s]) route=(?P<route>\S+) stream=(?P<stream>[tf]) "
    r"raw=(?P<raw>[-ntf01smlp]+) usage=(?P<usage>[-ntf01smlp]+) "
    r"charge=(?P<charge>[01sml]) observed=(?P<observed>[-ntf01smlp]+)$"
)

_PINNED_ERROR_CONTRACT: dict[int, tuple[str, str]] = {
    400: ("bad_request", "Invalid async settlement snapshot"),
    401: ("unauthorized", "Invalid settlement ticket"),
    409: ("conflict", "Async settlement amount mismatch"),
    503: ("service_unavailable", "Persistent storage is temporarily unavailable; retry."),
}

_PINNED_INT64_MAX: int = (1 << 63) - 1
_PINNED_INT64_OVER: int = 1 << 63

_PINNED_EXCLUSION_LOOP_FIELDS: tuple[str, ...] = (
    "app_markup", "custom_markup", "receipt_fee", "request_fee", "custom_model", "user_model",
    "tool_cost", "search_cost", "image_cost", "video_cost", "partner", "liberty",
    "native_batch", "fusion", "polyphemus", "private_tier_basis",
)


@dataclasses.dataclass(frozen=True)
class _CountPointCall:
    signature: str
    kind: str
    synchronous: bool


_NOT_OWN: Any = object()


@contextmanager
def _patch_attr(obj: Any, attr: str, value: Any) -> Iterator[None]:
    """Temporarily replace `obj.<attr>` without requiring pytest.

    Puts back what `obj` itself held. `getattr` unwraps a static or class
    method, so restoring its result would leave a plain function on the class
    for every later test in the process, and an attribute that `obj` only
    inherited would stay behind as its own.
    """
    original = getattr(obj, attr)
    own = getattr(obj, "__dict__", {}).get(attr, _NOT_OWN)
    setattr(obj, attr, value)
    added = own is _NOT_OWN and attr in getattr(obj, "__dict__", {})
    try:
        yield
    finally:
        if own is not _NOT_OWN:
            setattr(obj, attr, own)
        elif not added:
            # A slot or a property: the value lives outside `__dict__`.
            setattr(obj, attr, original)
        elif attr in getattr(obj, "__dict__", {}):
            delattr(obj, attr)


@contextmanager
def observe_count_point() -> Iterator[list[_CountPointCall]]:
    """Wrap public `shape_counts.async_settle` against an isolated `MinuteCounts` instance."""
    real_async_settle = shape_counts.async_settle
    isolated = shape_counts.MinuteCounts(shape_counts.SETTLES.metric, names=shape_counts.settle_names)
    calls: list[_CountPointCall] = []

    def _wrapped(value: Any, *, kind: str, synchronous: bool) -> None:
        before = shape_counts.SETTLES.pending()
        real_async_settle(value, kind=kind, synchronous=synchronous)
        after = shape_counts.SETTLES.pending()
        added = [
            name for name, count in after.items()
            if count - before.get(name, 0) > 0 for _ in range(count - before.get(name, 0))
        ]
        assert len(added) == 1, f"shape_counts.async_settle did not record one signature in SETTLES: added={added!r}"
        calls.append(_CountPointCall(signature=added[0], kind=kind, synchronous=synchronous))

    with _patch_attr(shape_counts, "SETTLES", isolated), _patch_attr(shape_counts, "async_settle", _wrapped):
        yield calls


@dataclasses.dataclass
class _CallRecord:
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    result: Any = None
    returned: bool = False


@contextmanager
def _instrument_calls(
    monkeypatch: pytest.MonkeyPatch,
    owner: Any,
    attr: str,
) -> Iterator[list[_CallRecord]]:
    """Wrap a function or classmethod on `owner`, restoring it on context exit."""
    raw = inspect.getattr_static(owner, attr)
    calls: list[_CallRecord] = []
    with monkeypatch.context() as mp:
        if isinstance(raw, classmethod):
            orig_cm = raw.__func__

            def _cm_wrapped(cls: Any, *args: Any, **kwargs: Any) -> Any:
                rec = _CallRecord(args=(cls, *args), kwargs=dict(kwargs))
                calls.append(rec)
                rec.result = orig_cm(cls, *args, **kwargs)
                rec.returned = True
                return rec.result

            mp.setattr(owner, attr, classmethod(_cm_wrapped))
        else:
            orig_fn = getattr(owner, attr)

            def _fn_wrapped(*args: Any, **kwargs: Any) -> Any:
                rec = _CallRecord(args=args, kwargs=dict(kwargs))
                calls.append(rec)
                rec.result = orig_fn(*args, **kwargs)
                rec.returned = True
                return rec.result

            mp.setattr(owner, attr, _fn_wrapped)
        yield calls


@contextmanager
def _fake_typed_store(
    _monkeypatch: pytest.MonkeyPatch | None = None,
    *,
    now: int = async_v1.NOW,
) -> Iterator[tuple[Any, Any]]:
    """Install a fresh fake typed store and pin `time.time` to `now`."""
    store, db = make_fake_store(request_record_write_mode="typed")
    with _swap_store(store), _patch_attr(time, "time", lambda: float(now)):
        yield store, db


def seed_open_reservation_for_case(
    case: async_v1.AsyncV1Case,
    *,
    runtime: Any,
    settings: Settings,
    fastpath_envelope: str | None = None,
    fastpath_end_of_life: str | None = None,
    stage_d_boot_kid: str | None = None,
    pricing_snapshot: str | None = None,
    stage_d_reason: str | None = None,
    stage_d_prompt_tokens: int | None = None,
    stage_d_max_output_tokens: int | None = None,
    credit_shard_count: int = 1,
    initial_credits: int = 10**16,
    key_shard_count: int = 1,
    credit_shard_order: tuple[int, ...] | None = None,
    key_shard_order: tuple[int, ...] | None = None,
    credit_reservation: int | None = None,
    estimate_override: int | None = None,
    allow_zero_estimate: bool = False,
    include_byok_in_limit: bool = True,
    key_limit_microdollars: int | None = 10**16,
    skip_key_limit: bool = False,
    expires_at: str = "2099-01-01T00:00:00Z",
    gateway_request_id: str | None = None,
    before_authorize: Callable[[Any, Any, str], None] | None = None,
) -> tuple[Any, Any, Any]:
    """Seed an isolated fake typed store with an open reservation matching `case`."""
    store, db = make_fake_store(
        request_record_write_mode="typed", operational_analytics_outbox_enabled=True,
        generation_records_enabled=True, analytics_outbox_enabled=True,
    )
    store.trust_settings = settings
    parsed = handler.parse(case.wire_bytes())
    assert runtime.signer is not None
    claims = verify_lookup_ticket(parsed.ticket, [runtime.signer.trusted], async_v1.NOW)
    ws = claims.workspace_id
    store._write_entity("credit", ws, CreditAccount(workspace_id=ws, shard_count=credit_shard_count))
    if credit_shard_count > 1:
        with db.batch() as batch:
            batch.insert_or_update(
                table=CREDIT_BALANCE_TABLE,
                columns=CREDIT_BALANCE_COLUMNS,
                values=credit_balance_seed_rows(ws, initial_credits, None, shard_count=credit_shard_count),
            )
    else:
        db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(ws, 0)] = {
            "workspace_id": ws, "shard": 0, "total_credits": initial_credits, "total_usage": 0,
            "reserved": 0, "source_updated_at": None, "updated_at": None,
        }
    _raw, created_key = store.api_keys.create(
        workspace_id=ws, name="corpus", creator_user_id=None, limit_microdollars=key_limit_microdollars,
        include_byok_in_limit=include_byok_in_limit,
    )
    key_updates: dict[str, Any] = {"hash": claims.key_id}
    if key_shard_count > 1:
        key_updates["usage_shard_count"] = key_shard_count
    store._write_entity("api_key", claims.key_id, dataclasses.replace(created_key, **key_updates))
    base_key_row = {**db.typed[KEY_LIMIT_TABLE][(created_key.hash, 0)], "key_hash": claims.key_id}
    if key_shard_count > 1:
        part_limits = partition_key_limit(
            base_key_row["limit_micro"],
            usage_parts=(0,) * key_shard_count,
            byok_usage_parts=(0,) * key_shard_count,
            reserved_parts=(0,) * key_shard_count,
            include_byok=bool(base_key_row["include_byok"]),
        )
        for shard in range(key_shard_count):
            db.typed[KEY_LIMIT_TABLE][(claims.key_id, shard)] = {
                **base_key_row, "shard": shard, "limit_micro": part_limits[shard],
            }
    else:
        db.typed[KEY_LIMIT_TABLE][(claims.key_id, 0)] = base_key_row
    first = parsed.snapshot.candidates[0]
    try:
        evaluated_estimate = billing.evaluate(
            parsed.snapshot, parsed.terminal.selected_endpoint, parsed.raw, parsed.observed
        ).charge_micro
    except (ValueError, OverflowError):
        evaluated_estimate = parsed.terminal.charge_micro
    req = case.authorization_requirement
    hold_rel = req.hold_relation
    desired_hold = (
        estimate_override if estimate_override is not None
        else evaluated_estimate + 1 if hold_rel == "under"
        else evaluated_estimate - 1 if hold_rel == "over" else evaluated_estimate
    )
    resolved_credit_order = credit_shard_order if credit_shard_order is not None else tuple(range(credit_shard_count))
    shard_ctx: Any = (
        _patch_attr(type(store), "_credit_shard_candidates", lambda _self, _ws: resolved_credit_order)
        if credit_shard_count > 1 or credit_shard_order is not None
        else nullcontext()
    )
    orig_rand_shards = storage_gcp.randomized_credit_shards
    key_shard_ctx: Any = nullcontext()
    if key_shard_order is not None:
        resolved_key_order = key_shard_order
        key_shard_ctx = _patch_attr(
            storage_gcp,
            "randomized_credit_shards",
            lambda count: resolved_key_order if count == key_shard_count else orig_rand_shards(count),
        )
    if before_authorize is not None:
        before_authorize(store, db, ws)
    if allow_zero_estimate:
        assert estimate_override == 0, ("allow_zero_estimate requires estimate_override=0", estimate_override)
    min_estimate = 0 if allow_zero_estimate else 1
    with shard_ctx, key_shard_ctx:
        outcome, auth = store.authorize_gateway_typed(
            workspace_id=ws, key_hash=claims.key_id, authorization_id=claims.authorization_id,
            estimate=min(max(desired_hold, min_estimate), 10**15), reservation=credit_reservation,
            has_credit_candidate=True, key_usage_shards=key_shard_count, skip_key_limit=skip_key_limit,
            reservation_usage_type="Credits", model_id=first.model_id, provider=first.provider,
            requested_model_id=first.model_id, candidate_model_ids=[c.model_id for c in parsed.snapshot.candidates],
            region=claims.journal_region, endpoint_id=first.endpoint_id,
            candidate_endpoint_ids=[c.endpoint_id for c in parsed.snapshot.candidates],
            idempotency_key=None, idempotency_fingerprint=None,
            app_id=req.app_id, tags=dict(req.tags) if req.tags else None,
            expires_at=expires_at, invocation_nonce=claims.invocation_nonce,
            gateway_request_id=gateway_request_id,
            pricing_snapshot=pricing_snapshot, stage_d_reason=stage_d_reason,
            stage_d_prompt_tokens=stage_d_prompt_tokens, stage_d_max_output_tokens=stage_d_max_output_tokens,
            stage_d_boot_kid=stage_d_boot_kid,
            created_at=dt.datetime.fromtimestamp(async_v1.NOW - req.created_at_offset_seconds, dt.UTC),
            fastpath_envelope=fastpath_envelope, fastpath_end_of_life=fastpath_end_of_life,
        )
    assert outcome == "accepted" and auth is not None and auth.credit_reservation_id is not None
    res_row = db.reservations.pop(auth.credit_reservation_id)
    res_row["reservation_id"] = claims.reservation_id
    db.reservations[claims.reservation_id] = res_row
    if auth.id in db.gateway_authorizations:
        auth_row = db.gateway_authorizations[auth.id]
        auth_row["reservation_id"] = claims.reservation_id
        auth_row["payload"] = json.dumps({**json.loads(auth_row["payload"]), "credit_reservation_id": claims.reservation_id})
    elif ("gateway_authorization", auth.id) in db.rows:
        ent = db.rows[("gateway_authorization", auth.id)]
        ent.body = json.dumps({**json.loads(ent.body), "credit_reservation_id": claims.reservation_id})
    else:
        raise AssertionError(f"seeded authorization missing: {auth.id}")
    return store, db, claims


def verify_seeded_hold_for_case(case: async_v1.AsyncV1Case, db: Any, claims: Any) -> int:
    """Independently verify that the seeded reservation and ledger holds match `hold_relation`."""
    req = case.authorization_requirement
    parsed = handler.parse(case.wire_bytes())
    charge = billing.evaluate(parsed.snapshot, parsed.terminal.selected_endpoint, parsed.raw, parsed.observed).charge_micro
    expected_hold = charge + 1 if req.hold_relation == "under" else charge - 1 if req.hold_relation == "over" else charge
    res_row = db.reservations[claims.reservation_id]
    auth_row = db.gateway_authorizations[claims.authorization_id]
    assert res_row["credit_reserved_micro"] == expected_hold == res_row["key_reserved_micro"], (case.tag, res_row, expected_hold)
    assert auth_row["estimated_microdollars"] == expected_hold, (case.tag, auth_row, expected_hold)
    assert db.typed[CREDIT_BALANCE_TABLE][(claims.workspace_id, 0)]["reserved"] == expected_hold, (case.tag, expected_hold)
    assert db.typed[KEY_LIMIT_TABLE][(claims.key_id, 0)]["reserved"] == expected_hold, (case.tag, expected_hold)
    return expected_hold


def snapshot_memory_queue(
    memory: MemoryHandoff | None,
) -> list[tuple[tuple[str, str], dict[str, Any], float, float, int]]:
    """Snapshot pre-existing pending MemoryHandoff identities, frozen rows, timestamps, and attempts."""
    if memory is None:
        return []
    return [
        (key, copy.deepcopy(dataclasses.asdict(p.row)), p.accepted_at, p.next_at, p.attempts)
        for key, p in memory.index.items()
    ]


def assert_memory_queue_preserved(
    before: list[tuple[tuple[str, str], dict[str, Any], float, float, int]],
    memory: MemoryHandoff | None,
    *,
    case_id: str,
    expected_new_key: tuple[str, str] | None = None,
    expected_clock: float | None = None,
    expected_clock_end: float | None = None,
) -> None:
    """Assert complete post-call MemoryHandoff identity set, pre-existing entries, and new entry scheduling."""
    if memory is None:
        assert not before and expected_new_key is None, (case_id, "MemoryHandoff disappeared with pending entries")
        return
    post_keys = list(memory.index.keys())
    before_keys = [key for key, _row, _acc, _nxt, _att in before]
    assert post_keys[: len(before_keys)] == before_keys, (
        case_id, "pre-existing MemoryHandoff entries altered or dropped", len(before_keys), len(post_keys),
    )
    expected_keys = [*before_keys, expected_new_key] if expected_new_key is not None else before_keys
    assert post_keys == expected_keys, (
        case_id, "MemoryHandoff post-call identity set mismatch",
        len(expected_keys), len(post_keys), expected_new_key,
    )
    for key, orig_row, orig_accepted, orig_next, orig_attempts in before:
        pending = memory.index[key]
        diffs = _strict_json_diffs(orig_row, dataclasses.asdict(pending.row))
        assert not diffs, (case_id, key, diffs)
        assert pending.accepted_at == orig_accepted and pending.next_at == orig_next, (case_id, key)
        assert type(pending.attempts) is int and pending.attempts == orig_attempts, (case_id, key, pending.attempts)
    if expected_new_key is not None:
        clock_val = memory.clock() if expected_clock is None else expected_clock
        clock_end = clock_val if expected_clock_end is None else expected_clock_end
        pending = memory.index[expected_new_key]
        assert type(pending.accepted_at) is float and clock_val <= pending.accepted_at <= clock_end, (
            case_id, expected_new_key, "accepted_at mismatch", pending.accepted_at, clock_val, clock_end,
        )
        assert type(pending.next_at) is float and pending.next_at == pending.accepted_at, (
            case_id, expected_new_key, "new memory entry not immediately due", pending.accepted_at, pending.next_at,
        )
        assert type(pending.attempts) is int and pending.attempts == 0, (
            case_id, expected_new_key, "new memory entry attempts must be zero", pending.attempts,
        )


@contextmanager
def install_catalog_lifecycle_for_case(
    case: async_v1.AsyncV1Case,
) -> Iterator[dict[str, Any] | None]:
    """Install and independently verify retired or repriced live catalog state for `case`."""
    req = case.authorization_requirement
    if req.endpoint_lifecycle == "unchanged":
        yield None
        return
    parsed = handler.parse(case.wire_bytes())
    endpoint_id = parsed.terminal.selected_endpoint
    cand = next(c for c in parsed.snapshot.candidates if c.endpoint_id == endpoint_id)
    had_entry = endpoint_id in catalog.MODEL_ENDPOINTS
    previous_entry = catalog.MODEL_ENDPOINTS.get(endpoint_id)
    try:
        if req.endpoint_lifecycle == "retired":
            catalog.MODEL_ENDPOINTS.pop(endpoint_id, None)
            assert catalog.endpoint_for_id(endpoint_id) is None, (case.tag, endpoint_id)
            yield {"live_endpoint_present": False}
        elif req.endpoint_lifecycle == "repriced":
            assert req.repriced_prompt_price is not None and req.repriced_completion_price is not None
            repriced_ep = async_v1.make_endpoint(
                prompt_convention=cand.prompt_convention,
                prompt_price=req.repriced_prompt_price,
                completion_price=req.repriced_completion_price,
                endpoint_id=cand.endpoint_id,
                model_id=cand.model_id,
            )
            catalog.MODEL_ENDPOINTS[endpoint_id] = repriced_ep
            live = catalog.endpoint_for_id(endpoint_id)
            assert live is not None, (case.tag, endpoint_id)
            assert live.prompt_price_microdollars_per_million_tokens != cand.rates.input_micro_per_million
            assert live.completion_price_microdollars_per_million_tokens != cand.rates.output_micro_per_million
            live_snapshot = billing.build_snapshot((live,), parsed.observed)
            live_charge = billing.evaluate(
                live_snapshot, endpoint_id, parsed.raw, parsed.observed
            ).charge_micro
            assert live_charge != parsed.terminal.charge_micro, (
                case.tag, live_charge, parsed.terminal.charge_micro,
            )
            yield {
                "live_endpoint_present": True,
                "live_prompt_price": live.prompt_price_microdollars_per_million_tokens,
                "live_completion_price": live.completion_price_microdollars_per_million_tokens,
                "live_evaluated_charge_micro": live_charge,
            }
        else:
            raise AssertionError(f"unsupported endpoint_lifecycle: {req.endpoint_lifecycle!r}")
    finally:
        if had_entry and previous_entry is not None:
            catalog.MODEL_ENDPOINTS[endpoint_id] = previous_entry
        else:
            catalog.MODEL_ENDPOINTS.pop(endpoint_id, None)


def invoke_handler(
    raw: bytes,
    *,
    runtime: Any,
    settings: Settings,
    kind: str = "settle",
    synchronous: bool = False,
    now: int = async_v1.NOW,
    started: float | None = None,
) -> tuple[Any | None, HTTPException | None, list[_CountPointCall]]:
    """Run real `handler.handle` with pinned `time.time` and isolated count observation."""
    with _patch_attr(time, "time", lambda: float(now)), observe_count_point() as count_calls:
        try:
            resp = handler.handle(
                raw, kind=kind, runtime=runtime, settings=settings,
                started=handler.time.monotonic() if started is None else started,
                synchronous=synchronous,
            )
        except HTTPException as exc:
            return None, exc, list(count_calls)
        return resp, None, list(count_calls)


def invoke_case(
    case: Any,
    *,
    runtime: Any = ...,
    settings: Settings | None = None,
    synchronous: bool | None = None,
    now: int = async_v1.NOW,
) -> tuple[Any | None, HTTPException | None, list[_CountPointCall]]:
    """Run real `handler.handle` for an `AsyncV1Case` or `RefusedCase`."""
    return invoke_handler(
        case.wire_bytes(),
        kind=case.kind,
        runtime=case.handler_runtime() if runtime is ... else runtime,
        settings=case.handler_settings() if settings is None else settings,
        synchronous=case.synchronous if synchronous is None else synchronous,
        now=now,
    )


def setup_invoke(
    raw: bytes,
    *,
    runtime: Any,
    settings: Settings,
    kind: str = "settle",
    synchronous: bool = False,
    now: int = async_v1.NOW,
) -> tuple[Any | None, HTTPException | None]:
    """Run one setup call for a replay state scenario and require exactly one count call."""
    resp, exc, counts = invoke_handler(
        raw, kind=kind, runtime=runtime, settings=settings, synchronous=synchronous, now=now
    )
    assert len(counts) == 1, counts
    return resp, exc


def prepare_store_for_counted_case(
    case: async_v1.AsyncV1Case,
    *,
    runtime: Any,
    settings: Settings,
    synchronous: bool,
    seed_reservation: bool | None = None,
    shared_store: tuple[Any, Any] | None = None,
) -> tuple[Any, Any, Any, bool]:
    """Return `(store, db, claims, seeded)` for replaying one counted case."""
    has_req = case.authorization_requirement != async_v1_fixtures.DEFAULT_AUTHORIZATION_REQUIREMENT
    should_seed = (
        (
            (case.accepted and (synchronous or case.fixture.name == "outbox" or has_req))
            or (synchronous and case.expected.status_code == 503)
        )
        if seed_reservation is None
        else seed_reservation
    )
    if should_seed:
        store, db, claims = seed_open_reservation_for_case(case, runtime=runtime, settings=settings)
        if case.authorization_requirement.hold_relation != "default":
            verify_seeded_hold_for_case(case, db, claims)
        return store, db, claims, True
    if shared_store is not None:
        return shared_store[0], shared_store[1], None, False
    store, db = make_fake_store(request_record_write_mode="typed")
    return store, db, None, False


def _call_real_handle(
    _monkeypatch: pytest.MonkeyPatch | None,
    raw: bytes,
    *,
    kind: str = "settle",
    fixture: async_v1.HandlerFixture | None = None,
    synchronous: bool = False,
    now: int = async_v1.NOW,
) -> tuple[Any | None, HTTPException | None, list[_CountPointCall]]:
    """Run one request through real `handler.handle` with count observation and isolated fake store."""
    fx = async_v1.CORPUS_FIXTURE if fixture is None else fixture
    with _fake_typed_store(now=now):
        return invoke_handler(
            raw, kind=kind, runtime=fx.build_optional_runtime(),
            settings=fx.build_settings(), synchronous=synchronous, now=now,
        )


@dataclasses.dataclass(frozen=True)
class _CaseReplayResult:
    status_code: int | None
    payload: dict[str, Any] | None
    exc: HTTPException | None
    count_calls: tuple[_CountPointCall, ...]
    tally_delta: dict[str, int]
    outbox_count: int
    memory_count: int
    reservation: dict[str, Any] | None


def _replay_counted_case(
    case: async_v1.AsyncV1Case,
    _monkeypatch: pytest.MonkeyPatch | None = None,
    *,
    seed_reservation: bool | None = None,
    synchronous_override: bool | None = None,
    shared_store: tuple[Any, Any] | None = None,
    now: int = async_v1.NOW,
) -> _CaseReplayResult:
    """Replay one counted case for any handoff fixture inside the count observer."""
    rt, stg = case.handler_runtime(), case.handler_settings()
    synchronous = case.synchronous if synchronous_override is None else synchronous_override
    store, db, claims, _seeded = prepare_store_for_counted_case(
        case, runtime=rt, settings=stg, synchronous=synchronous,
        seed_reservation=seed_reservation, shared_store=shared_store,
    )
    with _swap_store(store), install_catalog_lifecycle_for_case(case):
        resp, caught, count_calls = invoke_handler(
            case.wire_bytes(), kind=case.kind, runtime=rt, settings=stg,
            synchronous=synchronous, now=now,
        )
    tally: dict[str, int] = {}
    for call in count_calls:
        tally[call.signature] = tally.get(call.signature, 0) + 1
    return _CaseReplayResult(
        status_code=resp.status_code if resp is not None else None,
        payload=json.loads(bytes(resp.body)) if resp is not None else None,
        exc=caught,
        count_calls=tuple(count_calls),
        tally_delta=tally,
        outbox_count=len(db.settle_outbox),
        memory_count=len(rt.memory.index) if isinstance(rt.memory, MemoryHandoff) else 0,
        reservation=dict(db.reservations[claims.reservation_id]) if claims is not None else None,
    )


@dataclasses.dataclass(frozen=True)
class _SeededRunResult:
    status_code: int
    payload: dict[str, Any]
    outbox_count: int
    memory_count: int
    reservation: dict[str, Any]
    count_calls: tuple[_CountPointCall, ...] = ()
    tally_delta: dict[str, int] = dataclasses.field(default_factory=dict)


def _run_case_with_seeded_reservation(
    case: async_v1.AsyncV1Case,
    monkeypatch: pytest.MonkeyPatch,
    *,
    synchronous_override: bool | None = None,
) -> _SeededRunResult:
    """Seed an open reservation matching `case` and run real `handler.handle` with count observation."""
    replay = _replay_counted_case(case, monkeypatch, seed_reservation=True, synchronous_override=synchronous_override)
    if replay.exc is not None:
        raise replay.exc
    assert replay.status_code is not None and replay.payload is not None and replay.reservation is not None
    return _SeededRunResult(
        replay.status_code, replay.payload, replay.outbox_count, replay.memory_count,
        replay.reservation, replay.count_calls, replay.tally_delta,
    )


def _replace_json_location_bytes(
    body: dict[str, Any],
    path: tuple[str | int, ...],
    raw_json_token: str,
) -> bytes:
    """Independently serialize `body` replacing the single JSON token at `path`."""
    sentinel = "__TEST_INDEPENDENT_JSON_TOKEN_SENTINEL__"
    clone = json.loads(json.dumps(body))
    cur: Any = clone
    for key in path[:-1]:
        cur = cur[key]
    cur[path[-1]] = sentinel
    encoded = json.dumps(clone, separators=(",", ":"))
    sentinel_json = json.dumps(sentinel)
    assert encoded.count(sentinel_json) == 1
    return encoded.replace(sentinel_json, raw_json_token, 1).encode("utf-8")


def _selected_candidate(wire_obj: dict[str, Any]) -> dict[str, Any]:
    selected = wire_obj["terminal"]["selected_endpoint"]
    for cand in wire_obj["billing_snapshot"]["candidates"]:
        if cand["endpoint_id"] == selected:
            result: dict[str, Any] = cand
            return result
    raise AssertionError(f"selected endpoint {selected!r} missing from snapshot")


def _selected_candidate_rates(wire_obj: dict[str, Any]) -> dict[str, int]:
    """Independently select the applicable rates for the chosen candidate, including price tiers."""
    cand = _selected_candidate(wire_obj)
    tiers = cand.get("tiers") or []
    if not tiers:
        rates: dict[str, int] = cand["rates"]
        return rates
    total_prompt = int(wire_obj["terminal"]["usage"]["total_prompt_tokens"])
    selected_rates: dict[str, int] = tiers[-1]["rates"]
    for tier in tiers:
        bound = tier["max_prompt_tokens"]
        if bound is None or total_prompt <= int(bound):
            selected_rates = tier["rates"]
            break
    return selected_rates


def _unrounded_charge_numerator(wire_obj: dict[str, Any]) -> int:
    u = wire_obj["terminal"]["usage"]
    r = _selected_candidate_rates(wire_obj)
    return int(
        u["uncached_input_tokens"] * r["input_micro_per_million"]
        + u["cache_read_tokens"] * r["cached_input_micro_per_million"]
        + u["cache_creation_tokens"] * r["cache_creation_micro_per_million"]
        + u["output_tokens"] * r["output_micro_per_million"]
    )


def _independent_exclusion_reason(obs: billing.Eligibility) -> str | None:
    """Compute the expected billing exclusion reason from literal test rules."""
    if not obs.typed:
        return "untyped"
    if obs.usage_type != "Credits":
        return "non_credits"
    if obs.authority != "local":
        return "settlement_authority"
    if obs.route_type not in ("chat.completions", "responses", "messages") and not (
        obs.route_type == "decide" and not obs.streamed
    ):
        return "unsupported_route"
    if obs.service_tier not in (None, "default"):
        return "service_tier"
    for field_name in _PINNED_EXCLUSION_LOOP_FIELDS:
        if getattr(obs, field_name):
            return field_name
    return None


def _sig_parts(signature: str) -> dict[str, str]:
    match = _ASYNC_SIG_RE.fullmatch(signature)
    assert match is not None, signature
    return match.groupdict()


def _make_async_signature(
    *,
    kind: str = "settle",
    mode: str = "async",
    candidates: str = "1",
    route: str = "chat.completions",
    stream: str = "f",
    raw: str = "11---",
    usage: str = "111000",
    charge: str = "1",
    observed: str | None = None,
    observed_overrides: dict[str, str] | None = None,
) -> str:
    if observed is None:
        obs_chars = ["-"] * len(billing.Eligibility.model_fields)
    else:
        obs_chars = list(observed)
    obs_names = list(billing.Eligibility.model_fields)
    for field_name, cls in (observed_overrides or {}).items():
        obs_chars[obs_names.index(field_name)] = cls
    return (
        f"wire=async-v1 kind={kind} mode={mode} candidates={candidates} "
        f"route={route} stream={stream} raw={raw} usage={usage} "
        f"charge={charge} observed={''.join(obs_chars)}"
    )


def _schema_declared_classes(model: type[Any]) -> dict[str, tuple[str, ...]]:
    counted = tuple(model.model_fields)
    pattern = shape_counts.fields_pattern(model)
    groups = re.findall(r"\[([^\[\]]+)\]", pattern)
    assert "".join(f"[{group}]" for group in groups) == pattern
    assert len(groups) == len(counted)
    return {name: tuple(group) for name, group in zip(counted, groups, strict=True)}


def _drain_real_lines(
    metric: str,
    counts: dict[str, int],
    names: Callable[[str], bool] | None,
) -> list[str]:
    """Drain counts into real `shape_counts.line()` lines under `LINE_BYTES`."""
    remaining = dict(counts)
    written: list[str] = []
    while remaining:
        packed = shape_counts.line(metric, remaining, names)
        assert packed is not None
        text, taken = packed
        assert taken
        assert len(text.encode("ascii", "backslashreplace")) < shape_counts.LINE_BYTES
        written.append(text)
        for key in taken:
            del remaining[key]
    return written


def _strict_json_diffs(
    base_obj: Any,
    mutated_obj: Any,
    path: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], Any, Any]]:
    """Return every JSON path where `base_obj` and `mutated_obj` differ in exact Python type or value."""
    if type(base_obj) is not type(mutated_obj):
        return [(path, base_obj, mutated_obj)]
    if isinstance(base_obj, dict):
        diffs: list[tuple[tuple[str, ...], Any, Any]] = []
        for k in sorted(set(base_obj) | set(mutated_obj)):
            if k not in base_obj:
                diffs.append(((*path, k), "<missing>", mutated_obj[k]))
            elif k not in mutated_obj:
                diffs.append(((*path, k), base_obj[k], "<missing>"))
            else:
                diffs.extend(_strict_json_diffs(base_obj[k], mutated_obj[k], (*path, k)))
        return diffs
    if isinstance(base_obj, list):
        if len(base_obj) != len(mutated_obj):
            return [(path, base_obj, mutated_obj)]
        diffs = []
        for idx, (left, right) in enumerate(zip(base_obj, mutated_obj, strict=True)):
            diffs.extend(_strict_json_diffs(left, right, (*path, str(idx))))
        return diffs
    return [] if base_obj == mutated_obj else [(path, base_obj, mutated_obj)]


@functools.lru_cache(maxsize=1)
def _cached_corpus() -> tuple[tuple[async_v1.AsyncV1Case, ...], tuple[str, ...]]:
    """Shared deterministic corpus and signatures cached once per process as immutable tuples."""
    cases = tuple(async_v1.generate_cases())
    sigs = tuple(async_v1.signature_of(c) for c in cases)
    return cases, sigs


@dataclasses.dataclass(frozen=True)
class _CoercionProbe:
    path: tuple[str, ...]
    raw_token: str
    cause: str


@dataclasses.dataclass(frozen=True)
class _VersionTypeProbe:
    path: tuple[str | int, ...]
    raw_token: str
    cause: str = "unknown price version"


@dataclasses.dataclass(frozen=True)
class _PreCountExpectation:
    stage: str
    status: int
    error_type: str
    error_message: str
    cause: str

    def as_tuple(self) -> tuple[str, int, str, str, str]:
        return (self.stage, self.status, self.error_type, self.error_message, self.cause)


def _parse_bad_request(cause: str) -> _PreCountExpectation:
    err_type, err_msg = _PINNED_ERROR_CONTRACT[400]
    return _PreCountExpectation("parse", 400, err_type, err_msg, cause)


_PINNED_COERCION_PROBES: dict[str, _CoercionProbe] = {
    "refused:coercion:raw_int_str": _CoercionProbe(("raw_usage", "input_tokens"), '"100"', "int_type:input_tokens"),
    "refused:coercion:raw_int_float": _CoercionProbe(("raw_usage", "input_tokens"), "100.0", "int_type:input_tokens"),
    "refused:coercion:raw_int_sci": _CoercionProbe(("raw_usage", "input_tokens"), "1e2", "int_type:input_tokens"),
    "refused:coercion:raw_int_bool_true": _CoercionProbe(("raw_usage", "input_tokens"), "true", "int_type:input_tokens"),
    "refused:coercion:raw_int_bool_false": _CoercionProbe(("raw_usage", "input_tokens"), "false", "int_type:input_tokens"),
    "refused:coercion:charge_str": _CoercionProbe(("terminal", "charge_micro"), '"75"', "int_type:charge_micro"),
    "refused:coercion:charge_float": _CoercionProbe(("terminal", "charge_micro"), "75.0", "int_type:charge_micro"),
    "refused:coercion:charge_sci": _CoercionProbe(("terminal", "charge_micro"), "7.5e1", "int_type:charge_micro"),
    "refused:coercion:charge_bool": _CoercionProbe(("terminal", "charge_micro"), "true", "int_type:charge_micro"),
    "refused:coercion:obs_int_str": _CoercionProbe(("observed", "app_markup"), '"0"', "int_type:app_markup"),
    "refused:coercion:obs_int_float": _CoercionProbe(("observed", "app_markup"), "0.0", "int_type:app_markup"),
    "refused:coercion:obs_int_sci": _CoercionProbe(("observed", "app_markup"), "0e0", "int_type:app_markup"),
    "refused:coercion:obs_int_bool": _CoercionProbe(("observed", "app_markup"), "false", "int_type:app_markup"),
    "refused:coercion:obs_bool_0": _CoercionProbe(("observed", "streamed"), "0", "bool_type:streamed"),
    "refused:coercion:obs_bool_0_0": _CoercionProbe(("observed", "streamed"), "0.0", "bool_type:streamed"),
    "refused:coercion:obs_bool_str_false": _CoercionProbe(("observed", "streamed"), '"false"', "bool_type:streamed"),
    "refused:coercion:obs_bool_str_0": _CoercionProbe(("observed", "streamed"), '"0"', "bool_type:streamed"),
    "refused:coercion:obs_bool_str_no": _CoercionProbe(("observed", "streamed"), '"no"', "bool_type:streamed"),
    "refused:coercion:obs_bool_str_f": _CoercionProbe(("observed", "streamed"), '"f"', "bool_type:streamed"),
    "refused:coercion:terminal_bool_0": _CoercionProbe(("terminal", "streamed"), "0", "bool_type:streamed"),
    "refused:coercion:terminal_bool_0_0": _CoercionProbe(("terminal", "streamed"), "0.0", "bool_type:streamed"),
    "refused:coercion:terminal_bool_str_false": _CoercionProbe(("terminal", "streamed"), '"false"', "bool_type:streamed"),
    "refused:coercion:terminal_bool_str_0": _CoercionProbe(("terminal", "streamed"), '"0"', "bool_type:streamed"),
    "refused:coercion:terminal_bool_str_no": _CoercionProbe(("terminal", "streamed"), '"no"', "bool_type:streamed"),
    "refused:coercion:terminal_bool_str_f": _CoercionProbe(("terminal", "streamed"), '"f"', "bool_type:streamed"),
    "refused:coercion:padded_route_type": _CoercionProbe(("terminal", "route_type"), '" chat.completions "', "literal_error:route_type"),
}

_PINNED_VERSION_TYPE_PROBES: dict[str, _VersionTypeProbe] = {
    "refused:version_type:snapshot_v_bool": _VersionTypeProbe(("billing_snapshot", "v"), "true"),
    "refused:version_type:snapshot_v_float": _VersionTypeProbe(("billing_snapshot", "v"), "1.0"),
    "refused:version_type:terminal_v_bool": _VersionTypeProbe(("terminal", "v"), "true"),
    "refused:version_type:terminal_snapshot_version_float": _VersionTypeProbe(
        ("terminal", "snapshot_version"), "1.0"
    ),
    "refused:version_type:candidate_price_history_version_bool": _VersionTypeProbe(
        ("billing_snapshot", "candidates", 0, "price_history_version"), "true"
    ),
}
