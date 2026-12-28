"""A marked row as Spanner itself has it, in each state that a write leaves it in.

The one reader refuses a marked row that is not as it is written
(storage_gcp_request_records._hold_marked_row), and a settle of such a row is
retried for ever: so each statement that writes one is run here, and its row read
back. Spanner writes the payload of a row that ends, and the times of a
heartbeat, in its own words."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import uuid4

import pytest
from google.cloud.spanner_v1 import param_types as pt

from tests.test_fastpath_marks import _authorization
from trusted_router.storage_gcp_request_records import (
    gateway_authorization_insert_statement,
    gateway_authorization_settled_statement,
    gateway_authorization_zero_reap_mark_statement,
    gateway_authorization_zero_reap_settle_statement,
    read_gateway_authorization,
)
from trusted_router.storage_models import GatewayAuthorization, Generation
from trusted_router.types import UsageType

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")

LEASE_ID = "AbCdEfGhIjKlMnOpQrSt0_"


@pytest.fixture(params=["spanner-emulator"])
def database(request: pytest.FixtureRequest, native_emulator_resources: Any) -> Any:
    return native_emulator_resources[0]


def _write(database: Any, statement: tuple[str, dict[str, Any], dict[str, Any]]) -> None:
    sql, params, types = statement
    assert database.run_in_transaction(lambda tx: tx.execute_update(sql, params=params, param_types=types)) == 1


def _read(database: Any, row_id: str) -> GatewayAuthorization:
    with database.snapshot() as reader:
        row = read_gateway_authorization(reader, pt, row_id)
    assert row is not None and (row.lease_mark, row.lease_id) == ("settle", LEASE_ID)
    return row


def _admitted(database: Any, created_at: dt.datetime) -> GatewayAuthorization:
    row = _authorization(
        id=f"gwa-{uuid4().hex}", lease_mark="settle", lease_id=LEASE_ID, fastpath_envelope="sealed", heartbeat_seq=0,
        idempotency_key="caf\u00e9 \u2028 \"quoted\" \\ </x>", idempotency_fingerprint="f" * 64,
        tags={"b": "2", "a": "\u00e9"}, created_at=created_at.isoformat().replace("+00:00", "Z"))
    _write(database, gateway_authorization_insert_statement(pt, row, created_at=created_at, lease_id=LEASE_ID))
    return _read(database, row.id)


def _beat(database: Any, row: GatewayAuthorization, started: dt.datetime, at: dt.datetime) -> None:
    """As record_heartbeat's own update (storage_gcp_stage_d.py)."""
    _write(database, (
        "UPDATE tr_gateway_authorization SET heartbeat_seq=3, heartbeat_at=@at, heartbeat_hash=@hash, "
        "delivered_usage=@usage, started_at=@started, selected_endpoint_id=@endpoint WHERE authorization_id=@id",
        {"id": row.id, "started": started, "at": at, "hash": "a" * 64, "usage": '{"input_tokens":1}', "endpoint": row.endpoint_id},
        {"id": pt.STRING, "started": pt.TIMESTAMP, "at": pt.TIMESTAMP, "hash": pt.STRING, "usage": pt.STRING, "endpoint": pt.STRING}))


def _generation(row: GatewayAuthorization) -> Generation:
    return Generation.from_settle_body(
        authorization=row, provider_name="Fixture \u00e9", model_id=row.model_id, usage_type=UsageType.CREDITS,
        provider=row.provider, body={"elapsed_seconds": 1.0}, input_tokens=9, output_tokens=4,
        actual_cost_microdollars=3)


@pytest.mark.parametrize("created_at", [
    dt.datetime(2026, 12, 19, 10, 0, tzinfo=dt.UTC), dt.datetime(2026, 12, 19, 10, 0, 0, 120_000, tzinfo=dt.UTC),
    dt.datetime(2026, 12, 19, 10, 0, 0, 123_456, tzinfo=dt.UTC), dt.datetime(2026, 12, 19, 10, 0, 0, 1, tzinfo=dt.UTC),
], ids=["no fraction", "hundredths", "microseconds", "one microsecond"])
@pytest.mark.parametrize("beats", [
    None, (dt.timedelta(seconds=1), dt.timedelta(seconds=1, microseconds=10)),
    (dt.timedelta(microseconds=10), dt.timedelta(seconds=1))], ids=["no heartbeat", "begun on a second", "last on a second"])
def test_a_marked_row_reads_in_each_state_that_its_writes_leave_it_in(
    database: Any, created_at: dt.datetime, beats: tuple[dt.timedelta, dt.timedelta] | None,
) -> None:
    settled, reaped = _admitted(database, created_at), _admitted(database, created_at)
    if beats:
        for row in (settled, reaped):
            _beat(database, row, *(created_at.replace(microsecond=0) + after for after in beats))
            assert _read(database, row.id).heartbeat_seq == 3
    for row, success in ((settled, True), (reaped, False)):
        row.record_finalization(
            success=success, actual_microdollars=3, selected_usage_type=UsageType.CREDITS,
            generation=_generation(row) if success else None)
        _write(database, gateway_authorization_settled_statement(pt, row))
        ended = _read(database, row.id)
        assert ended.finalization_outcome == ("settled" if success else "refunded")
        assert (ended.heartbeat_seq, ended.created_at) == (3 if beats else 0, row.created_at)
    _write(database, gateway_authorization_zero_reap_mark_statement(pt, reaped.id))
    ended = _read(database, reaped.id)
    assert ended.zero_reap_at is not None and ended.finalized_generation_id is None
    ended.record_zero_reap_generation(_generation(ended))
    _write(database, gateway_authorization_zero_reap_settle_statement(pt, ended))
    assert _read(database, reaped.id).finalized_generation_id == ended.finalized_generation_id
