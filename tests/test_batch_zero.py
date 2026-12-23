"""Synthetic checks for a read-only managed position with ordinary zero holds."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.cloud.spanner_v1 import param_types as pt

from tests import test_batch_dispatch as dispatch
from tests import test_storage_batch_runs as storage
from trusted_router.services.batch_dispatch import DispatchQuery
from trusted_router.services.batch_runs import RunRefused
from trusted_router.services.batch_zero import ZeroBooking, check_zero_booking
from trusted_router.storage_gcp_request_records import gateway_authorization_insert_statement
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

_CREATED = datetime(1970, 1, 1, 0, 0, 10, 123456, tzinfo=UTC)
_MODEL = "trustedrouter/stand-in-chat"


def _digest(index: int) -> str:
    marker = f"trload/1 run=example-run phase=warm kind=managed job=s1 item={index} pad="
    wire = {
        "max_tokens": 20,
        "messages": [{"role": "user", "content": marker.ljust(128, "x")}],
        "model": _MODEL,
        "stream": True,
    }
    return hashlib.sha256(json.dumps(wire, separators=(",", ":")).encode("ascii")).hexdigest()


def _booking() -> ZeroBooking:
    return ZeroBooking(
        job=storage._job(), shape=storage._MANAGED, index=10, boot_id=storage._BOOT,
        sequence=1, claim_generation=7, expires_at=16, record_digest=dispatch._DIGEST,
        permit_sha256="4" * 64, request_sha256=_digest(10), authority="5" * 64,
        reference="6" * 64, account="example-account", authorization="example-auth",
        reservation="example-reservation", provider="example-provider", fingerprint="7" * 64,
        idempotency_scope="example-scope",
    )


def _query() -> DispatchQuery:
    return DispatchQuery(
        api_key_lookup_hash=storage._OWNER, batch_id=storage._job().batch_id,
        boot_id=storage._BOOT, claim_generation=7, expires_at=16, index=10, nonce="3" * 32,
        permit_sha256="4" * 64, record_digest=dispatch._DIGEST, request_sha256=_digest(10),
        run_generation=1, sequence=1, v=1,
    )


def _row(**changes: Any) -> list[Any]:
    b = _booking()
    auth = GatewayAuthorization(
        id=b.authorization, workspace_id=b.job.binding.workspace_id, key_hash=b.account,
        credit_reservation_id=b.reservation, model_id=_MODEL, provider=b.provider,
        usage_type=UsageType.CREDITS, estimated_microdollars=0,
        idempotency_fingerprint=b.fingerprint, created_at="1970-01-01T00:00:10.123456Z",
    )
    _, params, _ = gateway_authorization_insert_statement(
        pt, replace(auth, **changes), created_at=_CREATED,
    )
    return [_CREATED, params["payload"], 0, 0, 0]


class _Reader:
    def __init__(self, *rows: Any) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def execute_sql(
        self, sql: str, *, params: dict[str, Any], param_types: dict[str, Any],
    ) -> Any:
        self.calls.append((sql, params, param_types))
        return iter(self.rows)


def test_read_only_with_independent_terms_and_fresh_nonce() -> None:
    reader = _Reader(_row())
    booking = _booking()
    observe: Callable[..., object] = check_zero_booking
    for nonce in ("1" * 32, "2" * 32):
        query = replace(_query(), nonce=nonce)
        assert observe(reader, pt, booking=booking, query=query) is None
    assert len(reader.calls) == 2 and reader.calls[0] == reader.calls[1]
    sql, params, types = reader.calls[0]
    assert sql.startswith("SELECT ") and ";" not in sql
    assert params == {
        "owner": storage._OWNER, "batch": booking.job.batch_id, "idx": 10,
        "quantity": 11, "claim": 7, "reference": booking.reference, "authority": booking.authority,
        "account": booking.account, "workspace": "example",
        "authorization": booking.authorization, "reservation": booking.reservation,
        "scope": booking.idempotency_scope, "fingerprint": booking.fingerprint,
        "model": _MODEL, "provider": booking.provider,
        "expires": datetime.fromtimestamp(16, UTC), "deadline": datetime.fromtimestamp(40, UTC),
    }
    assert types == {
        key: {str: pt.STRING, int: pt.INT64, datetime: pt.TIMESTAMP}[type(value)]
        for key, value in params.items()
    }
    for term in (booking.account, booking.provider, booking.authorization, booking.fingerprint):
        assert term not in sql and term not in repr(booking)
    for condition in (
        "p.owner_lookup_hash = @owner", "p.batch_id = @batch", "p.item_index = @idx",
        "p.restricted = TRUE", "p.position_state = 'booked'", "p.claim_generation = @claim",
        "p.closed_generation IS NULL", "p.ledger_authority = @authority",
        "CURRENT_TIMESTAMP() < @expires", "@expires <= p.request_until",
        "p.request_until <= r.expires_at", "p.assignment_until <= @deadline",
        "a.authorization_id = @authorization", "r.reservation_id = @reservation",
        "a.reservation_id = p.reservation_id", "r.authorization_id = p.authorization_id",
        "r.ws_shard = r.credit_shard", "r.credit_shard >= 0", "r.key_shard >= 0",
        "r.idempotency_scope = @scope", "r.idempotency_fingerprint = @fingerprint",
        "a.idempotency_fingerprint = @fingerprint", "r.hold_usage_type = 'Credits'",
        "a.usage_type = 'Credits'", "r.settled = FALSE", "r.actual_micro IS NULL",
        "r.sealed_commitment IS NULL", "r.sealed_started IS NULL", "r.sealed_cap IS NULL",
        "a.settled = FALSE", "a.started_at IS NULL", "a.lease_id IS NULL",
        "a.lease_mark IS NULL", "a.spend_lease_allocated_micro IS NULL",
        "a.pricing_snapshot IS NULL", "a.zero_reap_at IS NULL", "a.settle_origins IS NULL",
    ):
        assert condition in sql


@pytest.mark.parametrize("change", [
    {"index": 9}, {"claim_generation": 6}, {"sequence": 2}, {"expires_at": 17},
    {"boot_id": "f" * 32}, {"record_digest": "8" * 64}, {"request_sha256": _digest(9)},
    {"permit_sha256": "8" * 64}, {"run_generation": 2}, {"api_key_lookup_hash": "c" * 64},
    {"batch_id": "batch_" + "a" * 32}, {"nonce": "0" * 32},
])
def test_mismatch_before_read(change: dict[str, Any]) -> None:
    reader = _Reader(_row())
    with pytest.raises(RunRefused):
        check_zero_booking(reader, pt, booking=_booking(), query=replace(_query(), **change))
    assert not reader.calls


@pytest.mark.parametrize("change", [
    {"index": 11}, {"claim_generation": 1 << 63}, {"boot_id": "0" * 32},
    {"expires_at": 41}, {"request_sha256": _digest(9)},
])
def test_agreeing_on_invalid_work_is_insufficient(change: dict[str, Any]) -> None:
    reader = _Reader(_row())
    with pytest.raises(RunRefused):
        check_zero_booking(
            reader, pt, booking=replace(_booking(), **change), query=replace(_query(), **change),
        )
    assert not reader.calls


@pytest.mark.parametrize("change", [
    {"reference": "0" * 64}, {"authority": None}, {"account": ""}, {"sequence": True},
    {"index": True}, {"fingerprint": "0" * 64}, {"provider": "other/provider"},
    {"idempotency_scope": ""}, {"idempotency_scope": "TR-SEALED-V1:" + "a" * 64},
    {"reservation": "sbc-" + "b" * 32}, {"reservation": "SBC-" + "c" * 32},
    {"shape": replace(storage._MANAGED, max_tokens=21)}, {"job": object.__new__(storage.Job)},
])
def test_refuse_invalid_booking(change: dict[str, Any]) -> None:
    reader = _Reader(_row())
    with pytest.raises(RunRefused):
        check_zero_booking(reader, pt, booking=replace(_booking(), **change), query=_query())
    assert not reader.calls


@pytest.mark.parametrize("field", [2, 3, 4])
@pytest.mark.parametrize("amount", [1, -1, False, 0.0, None, "0"])
def test_only_exact_integer_zero(field: int, amount: object) -> None:
    row = _row()
    row[field] = amount
    with pytest.raises(RunRefused):
        check_zero_booking(_Reader(row), pt, booking=_booking(), query=_query())


def test_typed_instant_must_match_the_payload_to_the_nanosecond() -> None:
    row = _row()
    row[0] = DatetimeWithNanoseconds(1970, 1, 1, 0, 0, 10, nanosecond=123456000, tzinfo=UTC)
    check_zero_booking(_Reader(row), pt, booking=_booking(), query=_query())
    row[0] = DatetimeWithNanoseconds(1970, 1, 1, 0, 0, 10, nanosecond=123456001, tzinfo=UTC)
    with pytest.raises(RunRefused):
        check_zero_booking(_Reader(row), pt, booking=_booking(), query=_query())


@pytest.mark.parametrize("change", [
    {"estimated_microdollars": 1}, {"key_reserved_microdollars": 1},
    {"idempotency_key": "example-item"},
    {"additional_cost_reservation_microdollars": 1}, {"app_markup_basis_points": 1},
    {"native_batch_eligible": True}, {"settled": True}, {"usage_type": UsageType.BYOK},
    {"provider": "other-provider"}, {"model_id": "other-model"}, {"credit_reservation_id": None},
    {"pricing_snapshot": "{}"}, {"fastpath_envelope": "other"}, {"idempotency_fingerprint": "9" * 64},
])
def test_payload_must_match_even_when_typed_amounts_are_zero(change: dict[str, Any]) -> None:
    reader = _Reader(_row(**change))
    with pytest.raises(RunRefused):
        check_zero_booking(reader, pt, booking=_booking(), query=_query())


def test_bad_result_shapes_duplicate_fields_and_uncertain_reads() -> None:
    row = _row()
    duplicate = row[1].replace('{"', '{"estimated_microdollars":1,"', 1)
    for rows in (
        [], [row, row], [row[:4]], [[*row, None]], [[row[0], duplicate, 0, 0, 0]],
        [[None, *row[1:]]], [[row[0], None, *row[2:]]],
    ):
        with pytest.raises(RunRefused):
            check_zero_booking(_Reader(*rows), pt, booking=_booking(), query=_query())

    class Interrupted:
        def execute_sql(self, *args: Any, **kwargs: Any) -> Any:
            yield row
            raise OSError("inconclusive read")

    with pytest.raises(OSError):
        check_zero_booking(Interrupted(), pt, booking=_booking(), query=_query())


def test_observation_alone_cannot_consume(monkeypatch: pytest.MonkeyPatch) -> None:
    case = dispatch.TestBatchDispatch()
    case.setUp()
    query, booking = _query(), _booking()
    reader = _Reader(_row())

    def read(_tx: Any, sql: str, *, params: dict[str, Any], param_types: dict[str, Any]) -> Any:
        return reader.execute_sql(sql, params=params, param_types=param_types)

    monkeypatch.setattr(storage._Transaction, "execute_sql", read, raising=False)

    def inspect(tx: Any, request: DispatchQuery) -> None:
        check_zero_booking(tx, pt, booking=booking, query=request)

    def consume(tx: Any, request: DispatchQuery) -> bool:
        inspect(tx, request)
        return case.consume(tx, request)

    before = case.fixture.db.rows.copy()
    with pytest.raises(RunRefused):
        case.dispatch(query, consume=inspect)
    assert len(reader.calls) == 1 and case.fixture.db.rows == before
    assert not case.consumed

    case.dispatch(query, consume=consume)
    with pytest.raises(RunRefused):
        case.dispatch(replace(query, nonce="9" * 32), consume=consume)
    assert len(reader.calls) == 2 and case.consumed == [query]
