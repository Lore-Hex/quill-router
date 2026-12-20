"""Unit tests for fixed-terms restricted batch dispatch booking."""

from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from functools import partial
from typing import Any

import pytest

from trusted_router import sealed_budget
from trusted_router.sealed_budget import Budget
from trusted_router.services.batch_booking import Booking, consume_booking
from trusted_router.services.batch_dispatch import DispatchQuery
from trusted_router.services.batch_runs import Binding, Job, RunRefused
from trusted_router.storage_batch_runs import _scope

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MAX_TOTAL = 1 << 53
_MAX_UINT64 = (1 << 64) - 1


class _SubStr(str):
    pass


class _SubInt(int):
    pass


class _SubJob(Job):
    pass


class _SubBudget(Budget):
    pass


class _SubBooking(Booking):
    pass


class _SubQuery(DispatchQuery):
    pass


class _SubDateTime(datetime):
    pass


class _NoneOffsetTz(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return "UTC"


class _NonZeroDstTz(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(hours=1)

    def tzname(self, dt: datetime | None) -> str | None:
        return "UTC"


class _CustomUtcTz(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "UTC"


def _utc(seconds: int, *, microseconds: int = 0) -> datetime:
    return _EPOCH + timedelta(seconds=seconds, microseconds=microseconds)


def _binding(**overrides: Any) -> Binding:
    data: dict[str, Any] = {
        "workspace_id": "ws-synthetic",
        "api_key_lookup_hash": "a" * 64,
        "run": "run-1",
        "generation": 3,
        "work_deadline": 2_000_000_000,
    }
    data.update(overrides)
    return Binding(**data)


def _job(binding: Binding | None = None, **overrides: Any) -> Job:
    data: dict[str, Any] = {
        "binding": _binding() if binding is None else binding,
        "batch_id": "batch_" + "b" * 32,
        "kind": "managed",
        "quantity": 4,
        "body_bytes": 512,
    }
    data.update(overrides)
    return Job(**data)


def _budget(job: Job, **overrides: Any) -> Budget:
    data: dict[str, Any] = {
        "run_id": _scope(job.binding),
        "authority": "c" * 64,
        "owner": job.binding.api_key_lookup_hash,
        "batch": job.batch_id,
        "count": job.quantity,
        "per_item_maximum": 250,
    }
    data.update(overrides)
    return Budget(**data)


def _booking(**overrides: Any) -> Booking:
    job = overrides.pop("job", _job())
    budget = overrides.pop("budget", _budget(job))
    data: dict[str, Any] = {
        "job": job,
        "index": 2,
        "record_digest": "d" * 64,
        "request_sha256": "e" * 64,
        "permit_sha256": "f" * 64,
        "boot_id": "1" * 32,
        "sequence": 7,
        "claim_generation": 5,
        "expires_at": 1_900_000_030,
        "budget": budget,
        "route_sha256": "2" * 64,
        "authorization_id": "auth-1",
        "reservation_id": "res-1",
    }
    data.update(overrides)
    return Booking(**data)


def _query(booking: Booking, **overrides: Any) -> DispatchQuery:
    data: dict[str, Any] = {
        "api_key_lookup_hash": booking.job.binding.api_key_lookup_hash,
        "batch_id": booking.job.batch_id,
        "boot_id": booking.boot_id,
        "claim_generation": booking.claim_generation,
        "expires_at": booking.expires_at,
        "index": booking.index,
        "nonce": "9" * 32,
        "permit_sha256": booking.permit_sha256,
        "record_digest": booking.record_digest,
        "request_sha256": booking.request_sha256,
        "run_generation": booking.job.binding.generation,
        "sequence": booking.sequence,
        "v": 1,
    }
    data.update(overrides)
    return DispatchQuery(**data)


def _patch_covered(
    monkeypatch: pytest.MonkeyPatch,
    *,
    result: Any = True,
    error: Exception | None = None,
) -> list[tuple[Any, Any, Budget, bool]]:
    calls: list[tuple[Any, Any, Budget, bool]] = []

    def fake_covered(tx: Any, pt: Any, budget: Budget, *, active: bool) -> Any:
        calls.append((tx, pt, budget, active))
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(sealed_budget, "covered", fake_covered)
    return calls


def test_booking_frozen_slots_and_no_repr_leak() -> None:
    booking = _booking()
    assert not hasattr(booking, "__dict__")
    with pytest.raises(FrozenInstanceError):
        booking.index = 1  # type: ignore[misc]
    rendered = repr(booking)
    for secret in (
        booking.record_digest,
        booking.request_sha256,
        booking.permit_sha256,
        booking.route_sha256,
        booking.boot_id,
        booking.authorization_id,
        booking.reservation_id,
        booking.job.batch_id,
        booking.budget.authority,
        booking.budget.owner,
    ):
        assert secret not in rendered


def test_consume_booking_signature_has_no_defaults() -> None:
    sig = inspect.signature(consume_booking)
    params = list(sig.parameters.values())
    assert [p.name for p in params] == [
        "tx",
        "query",
        "booking",
        "authority",
        "route_sha256",
        "unit_maximum",
        "pt",
        "start",
    ]
    assert all(p.default is inspect.Parameter.empty for p in params)
    assert params[0].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert params[1].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params[2:])


def test_booking_valid_boundaries() -> None:
    job1 = _job(quantity=1)
    b1 = _booking(
        job=job1,
        index=0,
        budget=_budget(job1, per_item_maximum=_MAX_TOTAL),
        sequence=_MAX_UINT64,
        claim_generation=_MAX_UINT64,
        expires_at=job1.binding.work_deadline,
    )
    assert b1.budget.count * b1.budget.per_item_maximum == _MAX_TOTAL

    job60 = _job(quantity=60)
    b60 = _booking(
        job=job60,
        index=59,
        budget=_budget(job60, per_item_maximum=_MAX_TOTAL // 60),
    )
    assert b60.index == 59


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("index", -1),
        ("index", 4),
        ("index", False),
        ("index", True),
        ("index", _SubInt(1)),
        ("index", 1.0),
        ("record_digest", "0" * 64),
        ("record_digest", "D" * 64),
        ("record_digest", "d" * 63),
        ("record_digest", "d" * 65),
        ("record_digest", _SubStr("d" * 64)),
        ("request_sha256", "0" * 64),
        ("request_sha256", "E" * 64),
        ("request_sha256", "e" * 64 + "\n"),
        ("permit_sha256", "0" * 64),
        ("permit_sha256", "g" * 64),
        ("permit_sha256", b"f" * 64),
        ("route_sha256", "0" * 64),
        ("route_sha256", "2" * 63),
        ("route_sha256", _SubStr("2" * 64)),
        ("boot_id", "1" * 31),
        ("boot_id", "1" * 33),
        ("boot_id", "A" * 32),
        ("boot_id", _SubStr("1" * 32)),
        ("sequence", 0),
        ("sequence", -1),
        ("sequence", _MAX_UINT64 + 1),
        ("sequence", True),
        ("sequence", False),
        ("sequence", _SubInt(7)),
        ("claim_generation", 0),
        ("claim_generation", _MAX_UINT64 + 1),
        ("claim_generation", True),
        ("claim_generation", _SubInt(5)),
        ("expires_at", 0),
        ("expires_at", 2_000_000_001),
        ("expires_at", True),
        ("expires_at", _SubInt(1_900_000_030)),
        ("authorization_id", ""),
        ("authorization_id", " auth-1"),
        ("authorization_id", "auth-1 "),
        ("authorization_id", "auth 1"),
        ("authorization_id", "auth-1\n"),
        ("authorization_id", "-auth"),
        ("authorization_id", "../auth"),
        ("authorization_id", "a" * 129),
        ("authorization_id", _SubStr("auth-1")),
        ("authorization_id", 1),
        ("reservation_id", ""),
        ("reservation_id", "res 1"),
        ("reservation_id", "r" * 129),
        ("reservation_id", _SubStr("res-1")),
        ("reservation_id", True),
    ],
)
def test_booking_rejects_invalid_fields(field: str, value: Any) -> None:
    base = _booking()
    with pytest.raises(RunRefused):
        replace(base, **{field: value})


def test_booking_rejects_invalid_job_and_budget_alignment() -> None:
    pool_job = _job(kind="pool", batch_id="batch_pool_" + "b" * 32)
    with pytest.raises(RunRefused):
        _booking(job=pool_job, budget=_budget(_job()))

    over_count_job = _job(quantity=61)
    with pytest.raises(RunRefused):
        _booking(job=over_count_job, budget=_budget(over_count_job))

    zero_owner_job = _job(binding=_binding(api_key_lookup_hash="0" * 64))
    with pytest.raises(RunRefused):
        _booking(job=zero_owner_job, budget=_budget(zero_owner_job))

    sub_ws_job = _job(binding=_binding(workspace_id=_SubStr("ws-synthetic")))
    with pytest.raises(RunRefused):
        _booking(job=sub_ws_job, budget=_budget(sub_ws_job))

    sub_job = _SubJob(
        binding=_binding(),
        batch_id="batch_" + "b" * 32,
        kind="managed",
        quantity=4,
        body_bytes=512,
    )
    with pytest.raises(RunRefused):
        _booking(job=sub_job, budget=_budget(sub_job))

    job = _job()
    sub_budget = _SubBudget(
        run_id=_scope(job.binding),
        authority="c" * 64,
        owner=job.binding.api_key_lookup_hash,
        batch=job.batch_id,
        count=job.quantity,
        per_item_maximum=250,
    )
    with pytest.raises(RunRefused):
        _booking(job=job, budget=sub_budget)

    for bad_budget in (
        _budget(job, run_id="3" * 64),
        _budget(job, run_id="0" * 64),
        _budget(job, authority="0" * 64),
        _budget(job, authority="C" * 64),
        _budget(job, owner="3" * 64),
        _budget(job, batch="batch_" + "3" * 32),
        _budget(job, count=3),
        _budget(job, count=True),
        _budget(job, per_item_maximum=0),
        _budget(job, per_item_maximum=True),
        _budget(job, per_item_maximum=(_MAX_TOTAL // job.quantity) + 1),
    ):
        with pytest.raises(RunRefused):
            _booking(job=job, budget=bad_budget)

    job1 = _job(quantity=1)
    with pytest.raises(RunRefused):
        _booking(job=job1, index=0, budget=_budget(job1, per_item_maximum=_MAX_TOTAL + 1))


def test_consume_booking_happy_path_order_partial_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    booking = _booking()
    query = _query(booking)
    pt = object()
    tx1 = object()
    tx2 = object()
    events: list[tuple[str, Any]] = []

    def fake_covered(tx: Any, param_types: Any, budget: Budget, *, active: bool) -> bool:
        assert tx in (tx1, tx2)
        assert param_types is pt
        assert budget == booking.budget
        assert active is True
        events.append(("covered", tx))
        return True

    def start(tx: Any, got: Booking) -> datetime:
        assert got is booking
        events.append(("start", tx))
        return _utc(query.expires_at)

    monkeypatch.setattr(sealed_budget, "covered", fake_covered)
    cb = partial(
        consume_booking,
        booking=booking,
        authority=booking.budget.authority,
        route_sha256=booking.route_sha256,
        unit_maximum=booking.budget.per_item_maximum,
        pt=pt,
        start=start,
    )

    assert cb(tx1, query) is True
    assert cb(tx2, replace(query, nonce="8" * 32)) is True
    assert events == [
        ("covered", tx1),
        ("start", tx1),
        ("covered", tx2),
        ("start", tx2),
    ]


def test_consume_booking_allows_shorter_query_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    booking = _booking()
    shorter = _query(booking, expires_at=booking.expires_at - 10)
    covered_calls = _patch_covered(monkeypatch, result=True)
    tx = object()
    pt = object()

    result = consume_booking(
        tx,
        shorter,
        booking=booking,
        authority=booking.budget.authority,
        route_sha256=booking.route_sha256,
        unit_maximum=booking.budget.per_item_maximum,
        pt=pt,
        start=lambda t, b: _utc(shorter.expires_at),
    )

    assert result is True
    assert covered_calls == [(tx, pt, booking.budget, True)]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("api_key_lookup_hash", "9" * 64),
        ("batch_id", "batch_" + "9" * 32),
        ("boot_id", "9" * 32),
        ("claim_generation", 6),
        ("expires_at", 1_900_000_031),
        ("index", 1),
        ("permit_sha256", "9" * 64),
        ("record_digest", "9" * 64),
        ("request_sha256", "9" * 64),
        ("run_generation", 4),
        ("sequence", 8),
    ],
)
def test_consume_booking_rejects_every_altered_query_field(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: Any,
) -> None:
    booking = _booking()
    query = replace(_query(booking), **{field: value})
    covered_calls = _patch_covered(monkeypatch, result=True)
    started = False

    def start(tx: Any, got: Booking) -> datetime:
        nonlocal started
        started = True
        return _utc(booking.expires_at + 10)

    result = consume_booking(
        object(),
        query,
        booking=booking,
        authority=booking.budget.authority,
        route_sha256=booking.route_sha256,
        unit_maximum=booking.budget.per_item_maximum,
        pt=object(),
        start=start,
    )

    assert result is False
    assert covered_calls == []
    assert started is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"authority": "9" * 64},
        {"authority": "0" * 64},
        {"authority": _SubStr("c" * 64)},
        {"route_sha256": "9" * 64},
        {"route_sha256": "0" * 64},
        {"route_sha256": _SubStr("2" * 64)},
        {"unit_maximum": 249},
        {"unit_maximum": 251},
        {"unit_maximum": 0},
        {"unit_maximum": -1},
        {"unit_maximum": _MAX_TOTAL + 1},
        {"unit_maximum": _SubInt(250)},
        {"pt": None},
        {"pt": True},
        {"start": None},
    ],
)
def test_consume_booking_rejects_altered_policy_and_deps(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, Any],
) -> None:
    booking = _booking()
    query = _query(booking)
    covered_calls = _patch_covered(monkeypatch, result=True)
    started = False

    def start(tx: Any, got: Booking) -> datetime:
        nonlocal started
        started = True
        return _utc(query.expires_at)

    kwargs: dict[str, Any] = {
        "booking": booking,
        "authority": booking.budget.authority,
        "route_sha256": booking.route_sha256,
        "unit_maximum": booking.budget.per_item_maximum,
        "pt": object(),
        "start": start,
    }
    kwargs.update(overrides)

    assert consume_booking(object(), query, **kwargs) is False
    assert covered_calls == []
    assert started is False


def test_consume_booking_rejects_bad_tx_and_subclasses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    booking = _booking()
    query = _query(booking)
    covered_calls = _patch_covered(monkeypatch, result=True)
    base_kwargs: dict[str, Any] = {
        "booking": booking,
        "authority": booking.budget.authority,
        "route_sha256": booking.route_sha256,
        "unit_maximum": booking.budget.per_item_maximum,
        "pt": object(),
        "start": lambda tx, b: _utc(query.expires_at),
    }

    assert consume_booking(None, query, **base_kwargs) is False
    assert consume_booking(True, query, **base_kwargs) is False
    assert consume_booking(object(), None, **base_kwargs) is False  # type: ignore[arg-type]

    sub_query = _SubQuery(
        api_key_lookup_hash=query.api_key_lookup_hash,
        batch_id=query.batch_id,
        boot_id=query.boot_id,
        claim_generation=query.claim_generation,
        expires_at=query.expires_at,
        index=query.index,
        nonce=query.nonce,
        permit_sha256=query.permit_sha256,
        record_digest=query.record_digest,
        request_sha256=query.request_sha256,
        run_generation=query.run_generation,
        sequence=query.sequence,
        v=1,
    )
    assert consume_booking(object(), sub_query, **base_kwargs) is False

    sub_booking = object.__new__(_SubBooking)
    for name in Booking.__slots__:
        object.__setattr__(sub_booking, name, getattr(booking, name))
    assert consume_booking(object(), query, **{**base_kwargs, "booking": sub_booking}) is False
    assert covered_calls == []


def test_consume_booking_guards_booleans_vs_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = _job()
    booking = _booking(job=job, budget=_budget(job, per_item_maximum=1))
    query = _query(booking)
    covered_calls = _patch_covered(monkeypatch, result=True)
    started = False

    def start(tx: Any, got: Booking) -> datetime:
        nonlocal started
        started = True
        return _utc(query.expires_at)

    assert (
        consume_booking(
            object(),
            query,
            booking=booking,
            authority=booking.budget.authority,
            route_sha256=booking.route_sha256,
            unit_maximum=True,
            pt=object(),
            start=start,
        )
        is False
    )
    assert covered_calls == []
    assert started is False

    covered_calls = _patch_covered(monkeypatch, result=1)
    assert (
        consume_booking(
            object(),
            query,
            booking=booking,
            authority=booking.budget.authority,
            route_sha256=booking.route_sha256,
            unit_maximum=1,
            pt=object(),
            start=start,
        )
        is False
    )
    assert len(covered_calls) == 1
    assert started is False


def test_consume_booking_refuses_uncovered_and_false_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    booking = _booking()
    query = _query(booking)
    started = False

    def start_ok(tx: Any, got: Booking) -> datetime:
        nonlocal started
        started = True
        return _utc(query.expires_at)

    for covered_result in (False, None):
        _patch_covered(monkeypatch, result=covered_result)
        assert (
            consume_booking(
                object(),
                query,
                booking=booking,
                authority=booking.budget.authority,
                route_sha256=booking.route_sha256,
                unit_maximum=booking.budget.per_item_maximum,
                pt=object(),
                start=start_ok,
            )
            is False
        )
        assert started is False

    covered_calls = _patch_covered(monkeypatch, result=True)
    start_calls: list[tuple[Any, Booking]] = []

    def start_none(tx: Any, got: Booking) -> None:
        start_calls.append((tx, got))
        return None

    tx = object()
    pt = object()
    assert (
        consume_booking(
            tx,
            query,
            booking=booking,
            authority=booking.budget.authority,
            route_sha256=booking.route_sha256,
            unit_maximum=booking.budget.per_item_maximum,
            pt=pt,
            start=start_none,
        )
        is False
    )
    assert covered_calls == [(tx, pt, booking.budget, True)]
    assert start_calls == [(tx, booking)]


@pytest.mark.parametrize(
    ("returned", "expected"),
    [
        (_utc(1_900_000_030), True),
        (_utc(1_900_000_030, microseconds=1), True),
        (_utc(1_900_000_030).replace(tzinfo=_CustomUtcTz()), True),
        (_SubDateTime(2030, 3, 18, 1, 47, 10, tzinfo=UTC), True),
        (_utc(1_900_000_030, microseconds=-1), False),
        (_utc(1_900_000_029), False),
        (_utc(1_900_000_040).replace(tzinfo=None), False),
        (_utc(1_900_000_040).astimezone(timezone(timedelta(hours=1))), False),
        (_utc(1_900_000_040).astimezone(timezone(timedelta(hours=-5))), False),
        (_utc(1_900_000_040).replace(tzinfo=timezone(timedelta(0), "GMT")), False),
        (_utc(1_900_000_040).replace(tzinfo=_NoneOffsetTz()), False),
        (_utc(1_900_000_040).replace(tzinfo=_NonZeroDstTz()), False),
        (date(2099, 1, 1), False),
        (1_900_000_040, False),
        (True, False),
        ("2030-03-18T01:47:10Z", False),
    ],
)
def test_consume_booking_start_return_timezones_and_expiries(
    monkeypatch: pytest.MonkeyPatch,
    returned: Any,
    expected: bool,
) -> None:
    booking = _booking()
    query = _query(booking)
    _patch_covered(monkeypatch, result=True)

    result = consume_booking(
        object(),
        query,
        booking=booking,
        authority=booking.budget.authority,
        route_sha256=booking.route_sha256,
        unit_maximum=booking.budget.per_item_maximum,
        pt=object(),
        start=lambda tx, b: returned,
    )
    assert result is expected


def test_consume_booking_propagates_database_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    booking = _booking()
    query = _query(booking)
    started = False

    def start_fail(tx: Any, got: Booking) -> datetime:
        nonlocal started
        started = True
        raise RuntimeError("db start error")

    _patch_covered(monkeypatch, error=RuntimeError("db covered error"))
    with pytest.raises(RuntimeError, match="db covered error"):
        consume_booking(
            object(),
            query,
            booking=booking,
            authority=booking.budget.authority,
            route_sha256=booking.route_sha256,
            unit_maximum=booking.budget.per_item_maximum,
            pt=object(),
            start=start_fail,
        )
    assert started is False

    _patch_covered(monkeypatch, result=True)
    with pytest.raises(RuntimeError, match="db start error"):
        consume_booking(
            object(),
            query,
            booking=booking,
            authority=booking.budget.authority,
            route_sha256=booking.route_sha256,
            unit_maximum=booking.budget.per_item_maximum,
            pt=object(),
            start=start_fail,
        )
    assert started is True


def test_held_booking_matches_accounting_before_start(monkeypatch):
    from tests.test_sealed_start import _FakeParamTypes, _FakeTx
    from trusted_router.sealed_start import Hold
    from trusted_router.services.batch_booking import consume_held, route_digest

    calls = _patch_covered(monkeypatch)
    route = route_digest("fixture", "example", "edition-1", 250)
    booking = _booking(reservation_id="sbc-" + "1" * 32, route_sha256=route)
    query = _query(booking)
    hold = Hold(
        booking.reservation_id, booking.authorization_id, booking.job.binding.workspace_id,
        "account", booking.budget.run_id, "3" * 64, "4" * 64, "5" * 64,
        "example", "fixture", 250,
    )
    until = _utc(query.expires_at)

    class PositionTx(_FakeTx):
        matched = False
        lookups = 0

        def execute_sql(self, sql, *, params, param_types):
            self.lookups += 1
            assert not self.calls
            assert "tr_sealed_position" in sql
            assert params.keys() == param_types.keys()
            assert until in params.values()
            assert booking.index in params.values()
            assert booking.claim_generation in params.values()
            return [[True]] if self.matched else []

    tx = PositionTx()

    def attempt(saved=hold, end=until, *, revision="edition-1"):
        return consume_held(
            tx, query, booking=booking, authority=booking.budget.authority,
            provider="fixture", model="example", revision=revision, unit_maximum=250,
            pt=_FakeParamTypes, resolve=lambda current, b: (saved, end) if current is tx and b is booking else None,
        )

    assert not attempt(revision="edition-2")
    assert not calls
    for field, other in (
        ("reservation", "sbc-" + "2" * 32), ("authorization", "other"), ("workspace", "other"),
        ("run_id", "6" * 64), ("model_id", "other"), ("provider", "other"), ("maximum", 251),
    ):
        assert not attempt(replace(hold, **{field: other}))
    assert not attempt(end=_utc(query.expires_at - 1))
    assert not tx.calls
    assert tx.lookups == 0
    assert not attempt()
    assert tx.lookups == 1
    assert not tx.calls
    tx.matched = True
    assert attempt()
    assert tx.lookups == 2
    assert len(tx.calls) == 1
    assert tx.calls[0][1]["commitment"] == hold.commitment != query.permit_sha256
    assert all(call == (tx, _FakeParamTypes, booking.budget, True) for call in calls)
    for invalid in ("", " ", "x\n", "x" * 257):
        with pytest.raises(RunRefused):
            route_digest("fixture", "example", invalid, 250)
    with pytest.raises(RunRefused):
        route_digest("fixture", "example", "edition-1", True)
